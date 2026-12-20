"""Independent hosted worker and operator-only database maintenance."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time

from .analysis import SyntheticProvider, execute
from .crypto import generate_key
from .observability import AlertDispatcher, evaluate_alerts, log_event
from .market import market_for
from .provider import OpenAIProvider
from .jobs import FINISH_GRACE_SECONDS, Queue
from .settings import Settings
from .store import Store


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db")
    sub.add_parser("cleanup")
    sub.add_parser("encryption-status")
    sub.add_parser("reencrypt")
    rollback = sub.add_parser("decrypt-all")
    rollback.add_argument("--confirm-plaintext-rollback",
                          action="store_true")
    sub.add_parser("generate-encryption-key")
    run = sub.add_parser("run")
    run.add_argument("--once", action="store_true")
    run_job = sub.add_parser("execute")
    run_job.add_argument("job")
    run_job.add_argument("lease")
    reconcile = sub.add_parser("reconcile-confirmed-charge")
    reconcile.add_argument("job")
    reconcile.add_argument("extra_micro_usd", type=int)
    args = parser.parse_args()
    if args.command == "generate-encryption-key":
        # Prints one fresh key for the operator to place in
        # platform secrets; nothing is stored anywhere.
        print(generate_key())
        return
    config = Settings.from_env()
    store = Store(config)
    queue = Queue(store)
    if args.command == "init-db":
        store.initialize()
        return
    store.ready()
    if args.command == "encryption-status":
        with store.transaction(read_only=True) as db:
            print(store.encryption_inventory(db))
    elif args.command == "reencrypt":
        with store.transaction() as db:
            print({"reencrypted": store.reencrypt_all(db)})
    elif args.command == "decrypt-all":
        if not args.confirm_plaintext_rollback:
            raise SystemExit(
                "refusing: pass --confirm-plaintext-rollback "
                "(content returns to plaintext, BYOK and data keys deleted)")
        with store.transaction() as db:
            print(store.decrypt_all(db))
    elif args.command == "cleanup":
        # Heartbeat first: alert evaluation must not report this
        # very process as stale/never-seen.
        with store.transaction() as db:
            store.worker_heartbeat(db)
        queue.cleanup()
        _dispatch_alerts(config, store)
    elif args.command == "reconcile-confirmed-charge":
        queue.reconcile_unknown(args.job, args.extra_micro_usd)
    elif args.command == "execute":
        market = market_for(config, store)
        if config.provider == "mock":
            execute(queue, args.job, args.lease, market=market)
        elif config.provider == "openai" and (
                config.provider_configured or config.byok_enabled):
            # Deep jobs reach the real adapter only through the
            # queue's stage 3 gates (operator deep gate +
            # per-account permission + AI switch). BYOK jobs use
            # the owner's decrypted key for this process only; a
            # missing key fails in funding_key, never falls back.
            def factory(mode, funding, byok_key):
                if funding == "byok":
                    return OpenAIProvider(config, api_key=byok_key)
                return OpenAIProvider(config)
            factory.accepts_funding = True
            execute(queue, args.job, args.lease,
                    provider_factory=factory, market=market)
    else:
        last_cleanup = 0
        # Heartbeat before anything else (including the first
        # cleanup/alert cycle) so a just-started worker never
        # alerts as never-seen or stale about itself.
        with store.transaction() as db:
            store.worker_heartbeat(db)
        last_heartbeat = time.monotonic()
        while True:
            if time.monotonic() - last_heartbeat > 30:
                with store.transaction() as db:
                    store.worker_heartbeat(db)
                last_heartbeat = time.monotonic()
            if time.monotonic() - last_cleanup > 300:
                queue.cleanup()
                _dispatch_alerts(config, store)
                last_cleanup = time.monotonic()
            claim = queue.claim()
            if claim:
                job_id, lease, seconds = claim
                # A deep job may run up to lease+grace (210s),
                # longer than the 180s stale threshold: keep the
                # heartbeat fresh from a side thread while the
                # subprocess runs, or every long job false-alerts.
                stop = threading.Event()
                beater = threading.Thread(
                    target=_heartbeat_loop, args=(store, stop),
                    daemon=True)
                beater.start()
                try:
                    # Lease seconds bound model authorization; the
                    # grace only lets an already-built partial
                    # packet be saved (jobs.FINISH_GRACE_SECONDS).
                    result = subprocess.run([sys.executable, "-m", "hosted.worker", "execute", job_id, lease],
                                            check=False, timeout=seconds + FINISH_GRACE_SECONDS, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if result.returncode:
                        queue.finish(job_id, lease, "failed", reason="worker_interrupted")
                except subprocess.TimeoutExpired:
                    queue.finish(job_id, lease, "failed", reason="deadline")
                finally:
                    stop.set()
                    beater.join(timeout=5)
                    with store.transaction() as db:
                        store.worker_heartbeat(db)
                    last_heartbeat = time.monotonic()
            elif args.once:
                return
            else:
                time.sleep(1)
            if args.once:
                return




def _heartbeat_loop(store, stop):
    """Refresh the worker heartbeat while a job subprocess runs."""
    while True:
        try:
            with store.transaction() as db:
                store.worker_heartbeat(db)
        except Exception:
            pass  # a missed beat retries in 20s; never kill the job
        if stop.wait(20):
            return


_ALERT_DISPATCHER = None


def _dispatch_alerts(config, store):
    """Evaluate alert thresholds; send only if a webhook is set.

    Default (no webhook): alerts are structured-log lines only and
    nothing leaves the process. Failures here never stop the worker.
    """
    try:
        from sqlalchemy import func, select
        from .jobs import periods, usage_in
        from .store import CONTROL, JOBS, USAGE, epoch
        with store.transaction(read_only=True) as db:
            now = epoch()
            day, month = periods(now)
            control = db.execute(select(CONTROL).where(
                CONTROL.c.id == 1)).mappings().one()
            caps = {}
            for scope, period, column, override, default in (
                    ("day", day, USAGE.c.day,
                     control["global_day_micro_usd"],
                     config.global_daily_micro_usd),
                    ("month", month, USAGE.c.month,
                     control["global_month_micro_usd"],
                     config.global_monthly_micro_usd)):
                _, used = usage_in(db, column, period)
                cap = default if override is None else override
                # Zero cap = full stop (level 100); the alert
                # layer suppresses it until usage exists.
                ratio = 1.0 if not cap else used / cap
                level = 0
                for threshold in (100, 80, 50):
                    if ratio * 100 >= threshold:
                        level = threshold
                        break
                caps[scope] = {"level": level, "ratio": ratio,
                               "used_micro_usd": int(used),
                               "cap_micro_usd": cap}
            uncertain_by_funding = {
                funding: {"count": 0, "held_micro_usd": 0}
                for funding in ("operator", "byok")}
            for funding, count, held in db.execute(select(
                    USAGE.c.funding, func.count(),
                    func.coalesce(func.sum(USAGE.c.held), 0))
                    .where(USAGE.c.uncertain)
                    .group_by(USAGE.c.funding)).all():
                bucket = uncertain_by_funding.get(
                    funding or "operator",
                    uncertain_by_funding["operator"])
                bucket["count"] += count
                bucket["held_micro_usd"] += int(held)
            finished = dict(db.execute(select(
                JOBS.c.status, func.count()).where(
                JOBS.c.finished_at >= now - 86400,
                JOBS.c.status.in_(("completed", "partial", "failed",
                                   "cancelled")))
                .group_by(JOBS.c.status)).all())
            total = sum(finished.get(name, 0) for name in
                        ("completed", "partial", "failed"))
            failures = finished.get("failed", 0)
            seen = control["worker_last_seen_at"]
            metrics = {
                "global_caps": caps,
                "uncertain": {
                    "count": sum(b["count"] for b in
                                 uncertain_by_funding.values()),
                    "held_micro_usd": sum(
                        b["held_micro_usd"] for b in
                        uncertain_by_funding.values()),
                    "by_funding": uncertain_by_funding},
                "jobs_24h": {"finished": total, "failures": failures,
                             "partial": finished.get("partial", 0),
                             "cancelled": finished.get("cancelled", 0),
                             "by_status": finished,
                             "failure_rate": (None if not total
                                              else failures / total)},
                "worker": {"age_seconds": (
                    None if seen is None else max(0, now - seen)),
                    "never_seen": seen is None},
                "queue_depth": db.scalar(select(func.count())
                                         .select_from(JOBS).where(
                                             JOBS.c.status == "queued"))
                or 0,
                "encryption": {
                    "configured": config.encryption_configured,
                    "inventory": store.encryption_inventory(db)},
            }
        # One dispatcher per process so the 1h cooldown survives
        # across cleanup cycles instead of resetting every 5min.
        global _ALERT_DISPATCHER
        if _ALERT_DISPATCHER is None or \
                _ALERT_DISPATCHER.webhook_url != config.alert_webhook_url:
            _ALERT_DISPATCHER = AlertDispatcher(config.alert_webhook_url)
        dispatcher = _ALERT_DISPATCHER
        result = dispatcher.dispatch(evaluate_alerts(metrics))
        if result["failed"]:
            log_event("alert_dispatch_failed", "warning",
                      count=result["failed"])
    except Exception:
        log_event("alert_evaluation_failed", "warning")


if __name__ == "__main__":
    main()
