"""Job leases, admission limits and cost accounting without automatic paid replay."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, func, insert, select, update

from .settings import DEEP_SYMBOLS, POLICIES
from .store import (ACCOUNTS, CONTROL, DATA_PROVIDERS, INVITES, JOBS,
                    REPORTS, SESSIONS, USAGE, Rejected, Store, epoch,
                    new_id)

ACTIVE = ("queued", "running")
MAX_QUEUE_AGE = 3600
# After a BYOK budget breach the owner's BYOK lane cools down
# before a new BYOK job may queue (see enqueue).
BYOK_BREACH_COOLDOWN = 3600
# After lease_until no new model call may start (begin_call still
# enforces the original lease), but a partial packet already built
# may still be saved for this long so slow collection does not
# discard the collected sources and partial reasons. This is not
# an extension of the cost/call/time authorization: completed
# results after the lease still fail as deadline, and the worker
# subprocess is killed after lease+grace.
FINISH_GRACE_SECONDS = 30


class StopWork(Exception):
    """The queue can no longer authorize another model call.

    ``code`` mirrors the stable machine reason (``deadline_partial``,
    ``call_limit``, ...) so generic stage handlers that cannot import
    this class can still preserve the exact refusal cause in the
    saved partial reasons instead of the bare type name.
    """

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def periods(at):
    day = datetime.fromtimestamp(at, timezone.utc).date().isoformat()
    return day, day[:7]


def usage_in(connection, column, period, owner_id=None,
             funding="operator"):
    # Operator ledger by default: BYOK spend is the owner's own
    # money and must never consume operator quotas/caps (or hide
    # inside them). Pass funding=None only for explicit totals.
    query = select(func.count(), func.coalesce(func.sum(USAGE.c.held + USAGE.c.spent), 0)).where(column == period)
    if funding is not None:
        query = query.where(USAGE.c.funding == funding)
    if owner_id is not None:
        query = query.where(USAGE.c.owner_id == owner_id)
    return connection.execute(query).one()


def tokens_in(connection, column, period, owner_id):
    """Actual + still-reserved tokens for one account and period."""
    return connection.scalar(
        select(func.coalesce(func.sum(
            JOBS.c.input_tokens + JOBS.c.output_tokens + USAGE.c.held_tokens), 0))
        .join(USAGE, USAGE.c.job_id == JOBS.c.id)
        .where(column == period, USAGE.c.owner_id == owner_id)) or 0


def show_job(job):
    return {key: job[key] for key in (
        "id", "report_id", "kind", "status", "reason", "cancel_requested",
        "created_at", "finished_at", "calls", "input_tokens", "output_tokens",
        "funding",
    )}


class Queue:
    def __init__(self, store: Store, settings=None):
        self.store = store
        # One Settings object governs a process: the app passes its
        # config explicitly so enqueue gates cannot diverge from
        # the profile/admin view of the same gates. A queue built
        # over a store with different settings is refused for the
        # same reason create_app refuses a mismatched pair.
        if settings is not None and settings != store.settings:
            raise ValueError("queue settings do not match store settings")
        self.settings = settings if settings is not None \
            else store.settings

    def _ai_enabled(self, connection, funding="operator"):
        # AI double gate: a configured provider (approved model +
        # operator key in platform secrets, or the synthetic mock)
        # AND the owner's switch. Either half alone keeps AI off.
        # BYOK swaps the first half for the BYOK gate (the user's
        # own key is checked per job); the owner switch remains a
        # kill switch for every funding source.
        if not connection.scalar(select(CONTROL.c.ai_enabled)):
            return False
        if funding == "byok":
            return self.settings.byok_configured
        return self.settings.provider_configured

    def can_dispatch(self, connection, job, now):
        if job["cancel_requested"] or not self._ai_enabled(
                connection, job.get("funding") or "operator"):
            return False
        if (job.get("funding") or "operator") == "byok" \
                and self.store.byok_status(
                    connection, job["owner_id"]) is None:
            # Key deleted after enqueue (or a legacy queued row):
            # never dispatch, never fall back to the operator key.
            return False
        account = connection.execute(select(ACCOUNTS.c.deep_allowed).join(
            SESSIONS, SESSIONS.c.owner_id == ACCOUNTS.c.id
        ).where(ACCOUNTS.c.id == job["owner_id"], ACCOUNTS.c.active,
                ~ACCOUNTS.c.blocked,
                SESSIONS.c.digest == job["session_digest"], ~SESSIONS.c.revoked,
                SESSIONS.c.expires_at > now)).first()
        # Stage 3 deep gate: on the real provider a deep job
        # dispatches only when the operator explicitly enabled
        # deep (settings) -- a job queued before that flip, or
        # after it is turned back off, must not dispatch. The
        # per-account deep_allowed check below and the owner AI
        # switch remain separate, selective-opening gates.
        if (job["kind"] == "deep"
                and self.settings.provider == "openai"
                and not self.settings.deep_provider_enabled):
            return False
        return account is not None and job["report_id"] is not None and (job["kind"] != "deep" or account[0])

    @staticmethod
    def _has_uncertain(connection, owner_id, exclude_job_id=None,
                       funding="operator"):
        """Unsettled uncertain charge on the account, per funding.

        An uncertain BYOK charge blocks new BYOK jobs (the user's
        own money) but not operator-funded work, and vice versa.
        """
        query = select(USAGE.c.job_id).where(
            USAGE.c.owner_id == owner_id, USAGE.c.uncertain,
            USAGE.c.funding == funding)
        if exclude_job_id is not None:
            query = query.where(USAGE.c.job_id != exclude_job_id)
        return connection.execute(query.limit(1)).first() is not None

    def enqueue(self, connection, owner, session, report, kind, intent, funding="operator"):
        """Queue one job; the funding contract, in order:

        1. Intent idempotency: the same intent with different
           report/kind/funding is 409 intent_conflict; the same
           intent on a live or finished job returns that job. A
           *cancelled* job is never returned as if queued: its
           intent is retired and a fresh job is created below
           (still subject to every gate), so a retry after
           cancellation actually runs.
        2. Active duplicate on the other funding lane: the same
           report/kind already queued or running there is 409
           funding_conflict. This is checked before either lane's
           open/closed gates, so the conflict answer does not
           depend on whether a lane happens to be open -- and no
           path here can silently bill the other lane's key.
        3. Lane gates (key presence, AI switch, deep permission,
           uncertain ledger, already-saved, BYOK cooldown) apply
           next; an active duplicate on the same lane is returned
           only after them, exactly as before, and quota/queue
           checks apply only to genuinely new work.
        """
        if funding not in ("operator", "byok"):
            raise Rejected(422, "invalid_input")
        existing = connection.execute(select(JOBS).where(
            JOBS.c.owner_id == owner["id"], JOBS.c.intent == intent
        )).mappings().one_or_none()
        if existing is not None:
            if (existing["report_id"] != report["id"]
                    or existing["kind"] != kind
                    or (existing.get("funding") or "operator") != funding):
                raise Rejected(409, "intent_conflict")
            if existing["status"] != "cancelled":
                return show_job(existing)
            # Retire the cancelled row's intent (history row and
            # any usage stay; only the idempotency key moves) so
            # the fresh job below can take the intent. If a later
            # gate refuses, the caller's transaction rolls this
            # back with everything else.
            connection.execute(update(JOBS).where(
                JOBS.c.id == existing["id"]).values(intent=new_id()))
        active = connection.execute(select(JOBS).where(
            JOBS.c.owner_id == owner["id"], JOBS.c.status.in_(ACTIVE)
        )).mappings().all()
        active_same = None
        for job in active:
            if job["report_id"] == report["id"] and job["kind"] == kind:
                if (job.get("funding") or "operator") != funding:
                    # Same report/kind already running on the other
                    # funding source: returning it would silently
                    # bill the wrong key. Refuse; the caller can
                    # wait for or cancel the active job.
                    raise Rejected(409, "funding_conflict")
                active_same = job
        if funding == "byok" and self.store.byok_status(
                connection, owner["id"]) is None:
            # No silent fallback to the operator key, ever.
            raise Rejected(403, "byok_key_required")
        if (not self._ai_enabled(connection, funding)
                or kind == "deep" and (
                    not owner["deep_allowed"]
                    or self.settings.provider == "openai"
                    and not self.settings.deep_provider_enabled)):
            # Selective opening: deep needs the account permission
            # and, on the real provider, the operator deep gate.
            raise Rejected(403, "analysis_unavailable")
        if kind == "deep" and len(report["snapshot"]["positions"]) > DEEP_SYMBOLS:
            raise Rejected(422, "deep_symbol_limit")
        if self._has_uncertain(connection, owner["id"], funding=funding):
            # Account-wide, not per report/kind: an unsettled
            # uncertain charge blocks every new AI job until the
            # operator settles it manually, so creating a fresh
            # report cannot bypass the hold. The settlement path
            # (reconcile_unknown) is unaffected.
            raise Rejected(409, "billing_unknown")
        if report[kind] and report[kind].get("status") == "completed":
            raise Rejected(409, "analysis_already_saved")
        if funding == "byok":
            # A budget breach on the user's own key stops the lane
            # for a cooldown instead of allowing an immediate
            # re-queue loop against a mispriced/misconfigured key.
            # The operator lane is unaffected (and vice versa: an
            # operator breach disables the AI switch instead).
            breached_at = connection.scalar(select(
                func.max(JOBS.c.finished_at)).where(
                JOBS.c.owner_id == owner["id"],
                JOBS.c.funding == "byok",
                JOBS.c.reason == "provider_budget_breach"))
            if breached_at is not None \
                    and epoch() - breached_at < BYOK_BREACH_COOLDOWN:
                raise Rejected(
                    429, "provider_budget_breach",
                    retry_after=BYOK_BREACH_COOLDOWN
                    - (epoch() - breached_at))
            if any(job["funding"] == "byok"
                   and job["reason"] == "provider_budget_breach"
                   for job in active):
                # Breach confirmed on a still-running job whose
                # worker crashed before finish(): the marker
                # record_call left on the row holds the cooldown
                # even though finished_at is not set yet. The
                # reap preserves the reason, so the finished_at
                # window above takes over from there.
                raise Rejected(429, "provider_budget_breach",
                               retry_after=BYOK_BREACH_COOLDOWN)
        if active_same is not None:
            return show_job(active_same)
        if len(active) >= 3 or connection.scalar(select(func.count()).select_from(JOBS).where(
            JOBS.c.status.in_(ACTIVE))) >= 50:
            raise Rejected(429, "queue_full")
        # Per-account quota / global cap reached: refuse new AI work
        # at enqueue, not only at claim, so the stop is immediate and
        # visible. Queued jobs have no usage row yet (that lands at
        # claim), so their ceilings are reserved here explicitly:
        # without this, a burst of queued jobs could each pass the
        # enqueue check against the same unspent allowance and only
        # fail later at claim. Running jobs already hold usage, so
        # allowance() counts them. The claim path still re-checks
        # under the same gate (caps may shrink after enqueue).
        limits = POLICIES[kind]
        allowance = self.allowance(connection, owner["id"], funding)
        queued = connection.execute(select(
            JOBS.c.owner_id, JOBS.c.kind, JOBS.c.funding).where(
            JOBS.c.status == "queued")).mappings().all()
        own = [row for row in queued if row["owner_id"] == owner["id"]]
        own_funded = [row for row in own
                      if (row["funding"] or "operator") == funding]
        own_cost = sum(POLICIES[row["kind"]].maximum_micro_usd
                       for row in own_funded)
        own_tokens = sum(POLICIES[row["kind"]].input_tokens
                         + POLICIES[row["kind"]].output_tokens for row in own)
        global_cost = sum(POLICIES[row["kind"]].maximum_micro_usd
                          for row in queued
                          if (row["funding"] or "operator") == "operator")
        ceiling = limits.input_tokens + limits.output_tokens
        room = min(allowance["day_micro_usd"] - own_cost,
                   allowance["month_micro_usd"] - own_cost,
                   allowance["global_day_micro_usd"] - global_cost,
                   allowance["global_month_micro_usd"] - global_cost)
        if (allowance["day_jobs"] - len(own) < 1
                or allowance["month_jobs"] - len(own) < 1
                or room < limits.maximum_micro_usd
                or allowance["day_tokens"] - own_tokens < ceiling
                or allowance["month_tokens"] - own_tokens < ceiling):
            raise Rejected(429, "quota_exhausted")
        job = dict(id=new_id(), owner_id=owner["id"], report_id=report["id"], session_digest=session,
                   intent=intent, kind=kind, status="queued", cancel_requested=False, created_at=epoch(),
                   calls=0, in_flight=False, input_tokens=0, output_tokens=0,
                   funding=funding)
        connection.execute(insert(JOBS).values(**job))
        return show_job({**job, "reason": None, "finished_at": None})

    def effective_limits(self, connection, owner_id):
        """Settings defaults merged with stage 1.5 overrides.

        A NULL override means the settings default; 0 is a real
        override (no allowance / global stop), never "unset".
        Token quotas have no settings default: NULL means unlimited.
        """
        settings = self.settings
        control = connection.execute(select(
            CONTROL.c.global_day_micro_usd, CONTROL.c.global_month_micro_usd)
            .where(CONTROL.c.id == 1)).mappings().one()
        account = None
        if owner_id is not None:
            account = connection.execute(select(ACCOUNTS).where(
                ACCOUNTS.c.id == owner_id)).mappings().one_or_none()

        def pick(field, default):
            value = account[field] if account is not None else None
            return default if value is None else value

        return {
            "day_jobs": pick("quota_day_jobs", settings.account_daily_jobs),
            "month_jobs": pick("quota_month_jobs", settings.account_monthly_jobs),
            "day_tokens": pick("quota_day_tokens", None),
            "month_tokens": pick("quota_month_tokens", None),
            "day_micro_usd": pick("quota_day_micro_usd",
                                  settings.account_daily_micro_usd),
            "month_micro_usd": pick("quota_month_micro_usd",
                                    settings.account_monthly_micro_usd),
            "global_day_micro_usd": (
                settings.global_daily_micro_usd
                if control["global_day_micro_usd"] is None
                else control["global_day_micro_usd"]),
            "global_month_micro_usd": (
                settings.global_monthly_micro_usd
                if control["global_month_micro_usd"] is None
                else control["global_month_micro_usd"]),
        }

    def allowance(self, connection, owner_id, funding="operator"):
        day, month = periods(epoch())
        # Job-count quotas are shared across funding (queue
        # fairness); money quotas/caps are operator-ledger only.
        # A BYOK job therefore still needs job/token room but no
        # operator money room, and its spend lands in its own
        # ledger bucket.
        dc, du = usage_in(connection, USAGE.c.day, day, owner_id,
                          funding=None)
        mc, mu = usage_in(connection, USAGE.c.month, month, owner_id,
                          funding=None)
        _, du = usage_in(connection, USAGE.c.day, day, owner_id)
        _, mu = usage_in(connection, USAGE.c.month, month, owner_id)
        _, gd = usage_in(connection, USAGE.c.day, day)
        _, gm = usage_in(connection, USAGE.c.month, month)
        byok = funding == "byok"
        if byok:
            du = mu = gd = gm = 0
        limits = self.effective_limits(connection, owner_id)
        if owner_id is None:
            day_tokens = month_tokens = 0
        else:
            day_tokens = tokens_in(connection, USAGE.c.day, day, owner_id)
            month_tokens = tokens_in(connection, USAGE.c.month, month, owner_id)

        def token_room(cap, used):
            return float("inf") if cap is None else max(0, cap - used)

        return {"day_jobs": max(0, limits["day_jobs"] - dc),
                "month_jobs": max(0, limits["month_jobs"] - mc),
                "day_tokens": token_room(limits["day_tokens"], day_tokens),
                "month_tokens": token_room(limits["month_tokens"], month_tokens),
                # BYOK money room is the user's own budget at the
                # provider; operator caps (even 0) do not bind it.
                "day_micro_usd": float("inf") if byok else max(
                    0, limits["day_micro_usd"] - du),
                "month_micro_usd": float("inf") if byok else max(
                    0, limits["month_micro_usd"] - mu),
                "global_day_micro_usd": float("inf") if byok else max(
                    0, limits["global_day_micro_usd"] - gd),
                "global_month_micro_usd": float("inf") if byok else max(
                    0, limits["global_month_micro_usd"] - gm),
                "room": float("inf") if byok else max(0, min(
                    limits["day_micro_usd"] - du,
                                   limits["month_micro_usd"] - mu,
                                   limits["global_day_micro_usd"] - gd,
                                   limits["global_month_micro_usd"] - gm)),
                "limits": limits,
                "enabled": self._ai_enabled(connection, funding)}

    @staticmethod
    def _terminal(connection, job, status, reason, now):
        connection.execute(update(JOBS).where(JOBS.c.id == job["id"]).values(
            status=status, reason=reason, finished_at=now, lease=None, lease_until=None, in_flight=False))
        if job["calls"] == 0:
            connection.execute(delete(USAGE).where(USAGE.c.job_id == job["id"]))
        elif job["in_flight"]:
            connection.execute(update(USAGE).where(USAGE.c.job_id == job["id"]).values(uncertain=True))
        else:
            connection.execute(update(USAGE).where(USAGE.c.job_id == job["id"])
                               .values(held=0, held_tokens=0))

    def _reap(self, connection, now):
        expired = connection.execute(select(JOBS).where(JOBS.c.status == "running",
                                                         JOBS.c.lease_until <= now)).mappings().all()
        for job in expired:
            if (job["kind"] == "deep"
                    and job["lease_until"] + FINISH_GRACE_SECONDS > now):
                continue  # partial-save grace; no new call may start
            if job["calls"] == 0 and now - job["created_at"] < MAX_QUEUE_AGE and self.can_dispatch(connection, job, now):
                connection.execute(delete(USAGE).where(USAGE.c.job_id == job["id"]))
                connection.execute(update(JOBS).where(JOBS.c.id == job["id"]).values(
                    status="queued", lease=None, lease_until=None))
            else:
                # A reason already on the row (the budget-breach
                # marker record_call leaves) survives the reap:
                # overwriting it with worker_interrupted would
                # erase the BYOK cooldown after a worker crash.
                reason = "billing_unknown" if job["in_flight"] else job["reason"] or "worker_interrupted"
                status = ("cancelled" if job["cancel_requested"]
                          and reason != "provider_budget_breach"
                          else "failed")
                self._terminal(connection, job, status, reason, now)
        connection.execute(update(JOBS).where(JOBS.c.status == "queued", JOBS.c.created_at < now - MAX_QUEUE_AGE)
                           .values(status="cancelled", reason="queue_expired", finished_at=now))

    def claim(self):
        with self.store.transaction() as connection:
            now = epoch()
            self._reap(connection, now)
            running = connection.scalar(select(func.count()).select_from(JOBS).where(JOBS.c.status == "running"))
            if running >= self.settings.concurrency:
                return None
            pending = connection.execute(select(JOBS).where(JOBS.c.status == "queued").order_by(
                JOBS.c.created_at, JOBS.c.id)).mappings().all()
            for job in pending:
                if self._has_uncertain(connection, job["owner_id"],
                                       funding=job.get("funding")
                                       or "operator"):
                    # Queued before the uncertain charge landed:
                    # hold (do not cancel) until manual settlement;
                    # the queue-age reaper still bounds the wait.
                    continue
                if not self.can_dispatch(connection, job, now):
                    self._terminal(connection, job, "cancelled", "analysis_unavailable", now)
                    continue
                limits = POLICIES[job["kind"]]
                allowance = self.allowance(
                    connection, job["owner_id"],
                    job.get("funding") or "operator")
                token_ceiling = limits.input_tokens + limits.output_tokens
                if (not allowance["day_jobs"] or not allowance["month_jobs"]
                        or allowance["room"] < limits.maximum_micro_usd
                        or allowance["day_tokens"] < token_ceiling
                        or allowance["month_tokens"] < token_ceiling):
                    self._terminal(connection, job, "failed", "quota_exhausted", now)
                    continue
                day, month = periods(now)
                connection.execute(insert(USAGE).values(
                    job_id=job["id"], owner_id=job["owner_id"], kind=job["kind"],
                    day=day, month=month, held=limits.maximum_micro_usd,
                    spent=0, uncertain=False, held_tokens=token_ceiling,
                    funding=job.get("funding") or "operator"))
                lease = new_id()
                connection.execute(update(JOBS).where(JOBS.c.id == job["id"]).values(
                    status="running", lease=lease, lease_until=now + limits.seconds))
                return job["id"], lease, limits.seconds
        return None

    @staticmethod
    def _leased(connection, job_id, lease):
        job = connection.execute(select(JOBS).where(JOBS.c.id == job_id, JOBS.c.status == "running",
                                                   JOBS.c.lease == lease)).mappings().one_or_none()
        if job is None:
            raise StopWork("lease_lost")
        return job

    def payload(self, job_id, lease):
        with self.store.transaction() as connection:
            job = self._leased(connection, job_id, lease)
            now = epoch()
            if job["lease_until"] <= now or not self.can_dispatch(connection, job, now):
                raise StopWork("analysis_unavailable")
            report = self.store.owned(connection, REPORTS, job["owner_id"], job["report_id"])
            try:
                decoded = self.store.decode_report(report)
            except Rejected:
                # Lost encryption key: fail the job with the real
                # cause, never analyse garbage or partial data.
                raise StopWork("data_unavailable") from None
            return job["kind"], decoded["snapshot"], decoded["basic"]

    def funding_key(self, job_id, lease):
        """(funding, plaintext BYOK key or None) for the worker.

        The key is decrypted only here, only for a BYOK-funded job
        holding a live lease, and only into worker memory. A
        deleted key fails the job; it never falls back to the
        operator key.
        """
        with self.store.transaction(read_only=True) as connection:
            job = self._leased(connection, job_id, lease)
            funding = job.get("funding") or "operator"
            if funding != "byok":
                return funding, None
            try:
                key = self.store.byok_key(connection, job["owner_id"])
            except Rejected:
                raise StopWork("data_unavailable") from None
            if key is None:
                raise StopWork("byok_key_required")
            return funding, key

    def data_keys(self, job_id, lease):
        """({provider: plaintext key}, failed_providers) for a job.

        Data BYOK keys are decrypted only here, only for the job
        owner's deep collection holding a live lease, and only
        into worker memory. With data BYOK disabled nothing is
        decrypted or used, however many keys are stored. A key
        that cannot be decrypted is reported by provider name so
        collection can name the gap and fall back to the operator
        path; the key material itself never enters a reason.
        """
        if not self.settings.data_byok_enabled:
            return {}, ()
        keys, failed = {}, []
        with self.store.transaction(read_only=True) as connection:
            job = self._leased(connection, job_id, lease)
            for provider in DATA_PROVIDERS:
                try:
                    key = self.store.data_key(
                        connection, job["owner_id"], provider)
                except Rejected:
                    failed.append(provider)
                    continue
                if key:
                    keys[provider] = key
        return keys, tuple(failed)

    def lease_until(self, job_id, lease):
        with self.store.transaction(read_only=True) as connection:
            return self._leased(connection, job_id, lease)["lease_until"]

    def begin_call(self, job_id, lease, input_ceiling, output_ceiling, maximum_micro_usd):
        with self.store.transaction() as connection:
            job = self._leased(connection, job_id, lease)
            limits = POLICIES[job["kind"]]
            now = epoch()
            remaining = connection.scalar(select(USAGE.c.held).where(USAGE.c.job_id == job_id))
            if self._has_uncertain(connection, job["owner_id"],
                                   exclude_job_id=job_id,
                                   funding=job.get("funding")
                                   or "operator"):
                # A parallel job on this account went uncertain
                # after this one started: no new paid call until
                # manual settlement. Calls already settled on
                # this job stay settled.
                raise StopWork("billing_unknown")
            if (job["lease_until"] <= now or not self.can_dispatch(connection, job, now)
                    or remaining is None or maximum_micro_usd > remaining
                    or job["in_flight"] or job["calls"] >= limits.calls
                    or job["input_tokens"] + input_ceiling > limits.input_tokens
                    or job["output_tokens"] + output_ceiling > limits.output_tokens):
                raise StopWork("call_limit")
            connection.execute(update(JOBS).where(JOBS.c.id == job_id).values(
                in_flight=True, calls=JOBS.c.calls + 1))

    def record_call(self, job_id, lease, input_tokens, output_tokens, actual_micro_usd):
        breached = False
        with self.store.transaction() as connection:
            job = self._leased(connection, job_id, lease)
            usage = (input_tokens, output_tokens, actual_micro_usd)
            if not job["in_flight"] or not all(type(value) is int and value >= 0 for value in usage):
                raise StopWork("usage_unconfirmed")
            charge = connection.execute(select(USAGE).where(USAGE.c.job_id == job_id)).mappings().one()
            limits = POLICIES[job["kind"]]
            input_total, output_total = job["input_tokens"] + input_tokens, job["output_tokens"] + output_tokens
            breached = (actual_micro_usd > charge["held"] or input_total > limits.input_tokens
                        or output_total > limits.output_tokens)
            connection.execute(update(USAGE).where(USAGE.c.job_id == job_id).values(
                spent=charge["spent"] + actual_micro_usd,
                held=max(0, charge["held"] - actual_micro_usd),
                held_tokens=max(0, charge["held_tokens"]
                                - input_tokens - output_tokens)))
            connection.execute(update(JOBS).where(JOBS.c.id == job_id).values(
                in_flight=False, input_tokens=input_total, output_tokens=output_total))
            if breached:
                # Marker on the breached job itself, in the same
                # transaction that confirms the breach: if the
                # worker crashes before finish(), the reap keeps
                # this reason (instead of worker_interrupted) and
                # the BYOK cooldown survives. cancel_requested
                # also stops any further call on this job.
                connection.execute(update(JOBS).where(
                    JOBS.c.id == job_id).values(
                    reason="provider_budget_breach",
                    cancel_requested=True))
                if (job.get("funding") or "operator") == "byok":
                    # The user's own budget breached: stop their
                    # other BYOK jobs, leave operator AI untouched.
                    self.store.cancel_jobs(
                        connection,
                        (JOBS.c.owner_id == job["owner_id"])
                        & (JOBS.c.funding == "byok")
                        & (JOBS.c.id != job_id),
                        "provider_budget_breach")
                else:
                    connection.execute(update(CONTROL).values(ai_enabled=False))
                    self.store.cancel_jobs(connection, JOBS.c.id != job_id, "provider_budget_breach")
        if breached:
            raise StopWork("provider_budget_breach")

    def finish(self, job_id, lease, status, payload=None, reason=None):
        with self.store.transaction() as connection:
            try:
                job = self._leased(connection, job_id, lease)
            except StopWork:
                return
            now = epoch()
            if job["in_flight"]:
                status, payload, reason = "failed", None, "billing_unknown"
            if not self.can_dispatch(connection, job, now):
                payload = None
                if reason not in ("billing_unknown", "provider_budget_breach"):
                    # A budget breach disables AI itself; the job
                    # that breached is a failure, not a cancellation.
                    status = "cancelled"
                    reason = reason or job["reason"] or "analysis_unavailable"
            if now >= job["lease_until"] and status == "completed":
                status, payload, reason = "failed", None, "deadline"
            elif (now >= job["lease_until"] + FINISH_GRACE_SECONDS
                    and status == "partial"):
                status, payload, reason = "failed", None, "deadline"
            if payload is not None and status in {"completed", "partial"}:
                connection.execute(update(REPORTS).where(REPORTS.c.id == job["report_id"],
                    REPORTS.c.owner_id == job["owner_id"]).values(
                    {job["kind"]: self.store.encode_field(
                        job["owner_id"], job["kind"],
                        {"status": status, **payload},
                        row_id=job["report_id"])}))
            self._terminal(connection, job, status, reason, now)

    def reconcile_unknown(self, job_id, extra_micro_usd):
        if type(extra_micro_usd) is not int or extra_micro_usd < 0:
            raise ValueError("a confirmed non-negative amount is required")
        with self.store.transaction() as connection:
            charge = connection.execute(select(USAGE).where(
                USAGE.c.job_id == job_id, USAGE.c.uncertain)).mappings().one_or_none()
            if charge is None:
                raise Rejected(404, "not_found")
            connection.execute(update(USAGE).where(USAGE.c.job_id == job_id).values(
                held=0, held_tokens=0, uncertain=False,
                spent=charge["spent"] + extra_micro_usd))
            if extra_micro_usd > charge["held"]:
                if (charge.get("funding") or "operator") == "operator":
                    connection.execute(update(CONTROL).values(ai_enabled=False))
                    self.store.cancel_jobs(connection, JOBS.c.id.is_not(None), "provider_budget_breach")
                else:
                    # BYOK breach confirmed at settlement: same
                    # marker + lane stop as record_call, so the
                    # cooldown runs from settlement and other
                    # BYOK jobs do not keep spending on the key.
                    connection.execute(update(JOBS).where(
                        JOBS.c.id == job_id).values(
                        reason="provider_budget_breach",
                        finished_at=epoch()))
                    self.store.cancel_jobs(
                        connection,
                        (JOBS.c.owner_id == charge["owner_id"])
                        & (JOBS.c.funding == "byok")
                        & (JOBS.c.id != job_id),
                        "provider_budget_breach")

    def cleanup(self):
        # Expired shared public-cache rows and stale daily counters
        # (stage 3); neither carries account data.
        from .public_data import SharedPublicCache
        SharedPublicCache(self.store).cleanup()
        with self.store.transaction() as connection:
            now = epoch()
            self._reap(connection, now)
            connection.execute(delete(SESSIONS).where(SESSIONS.c.expires_at <= now))
            connection.execute(delete(INVITES).where(INVITES.c.expires_at < now - 7 * 86400,
                                                     INVITES.c.accepted_by.is_(None)))
            # A job with an uncertain usage charge is never deleted
            # by cleanup: reconcile_unknown needs the job row, and
            # the uncertain ledger row itself is kept below.
            connection.execute(delete(JOBS).where(
                JOBS.c.finished_at < now - 90 * 86400,
                ~JOBS.c.id.in_(select(USAGE.c.job_id).where(
                    USAGE.c.uncertain))))
            cutoff, _ = periods(now - 400 * 86400)
            connection.execute(delete(USAGE).where(USAGE.c.day < cutoff, ~USAGE.c.uncertain))
