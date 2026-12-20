"""Independent hosted worker and operator-only database maintenance."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

from .analysis import SyntheticProvider, execute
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
    run = sub.add_parser("run")
    run.add_argument("--once", action="store_true")
    run_job = sub.add_parser("execute")
    run_job.add_argument("job")
    run_job.add_argument("lease")
    reconcile = sub.add_parser("reconcile-confirmed-charge")
    reconcile.add_argument("job")
    reconcile.add_argument("extra_micro_usd", type=int)
    args = parser.parse_args()
    config = Settings.from_env()
    store = Store(config)
    queue = Queue(store)
    if args.command == "init-db":
        store.initialize()
        return
    store.ready()
    if args.command == "cleanup":
        queue.cleanup()
    elif args.command == "reconcile-confirmed-charge":
        queue.reconcile_unknown(args.job, args.extra_micro_usd)
    elif args.command == "execute":
        market = market_for(config, store)
        if config.provider == "mock":
            execute(queue, args.job, args.lease, market=market)
        elif config.provider == "openai" and config.provider_configured:
            # Deep jobs reach the real adapter only through the
            # queue's stage 3 gates (operator deep gate +
            # per-account permission + AI switch).
            execute(queue, args.job, args.lease,
                    provider_factory=lambda mode: OpenAIProvider(config),
                    market=market)
    else:
        last_cleanup = 0
        while True:
            if time.monotonic() - last_cleanup > 300:
                queue.cleanup()
                last_cleanup = time.monotonic()
            claim = queue.claim()
            if claim:
                job_id, lease, seconds = claim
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
            elif args.once:
                return
            else:
                time.sleep(1)
            if args.once:
                return


if __name__ == "__main__":
    main()
