"""Durable account and report records.

Write transactions share a single-row write gate: quota, session and
policy invariants are checked-and-set inside it, so writes serialize
by design (the known bottleneck; no network/model work runs inside).
Read-only transactions bypass that application gate. On PostgreSQL
they run as repeatable-read snapshots alongside writers; on SQLite
they only skip the gate — the database file lock (rollback journal,
no WAL) still makes a reader and a writer wait for each other, up to
the busy timeout.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import secrets
import threading
import time
from uuid import uuid4

from sqlalchemy import (
    JSON, BigInteger, Boolean, Column, ForeignKey, Index, Integer, LargeBinary,
    MetaData, String, Table, UniqueConstraint, create_engine, delete, event,
    func, insert, inspect, select, text, update,
)

from .identity import Identity, digest
from .settings import INVITE_TTL, SESSION_TTL, Settings
from .terms import TERMS_VERSION

metadata = MetaData()
CONTROL = Table("service_control", metadata,
    Column("id", Integer, primary_key=True), Column("revision", Integer, nullable=False),
    Column("ai_enabled", Boolean, nullable=False),
    # Stage 1.5 global cost caps: NULL means the settings default, so
    # an operator override (including 0 = stop new AI work) is a row
    # update, never a redeploy.
    Column("global_day_micro_usd", BigInteger),
    Column("global_month_micro_usd", BigInteger))
PUBLIC_RATE = Table("public_rate", metadata,
    Column("provider", String(24), primary_key=True), Column("next_ms", BigInteger, nullable=False))
# Stage 3 shared public-data cache. Rows hold only the public
# original payload, when it was collected, and its (credential-free)
# source: there is deliberately no owner/account column, so one
# user's deep result can never be served to another from here --
# only the underlying public filing/price payload is shared, and
# every account's analysis is generated and stored separately.
PUBLIC_CACHE = Table("public_cache", metadata,
    Column("cache_key", String(64), primary_key=True),
    Column("provider", String(24), nullable=False, index=True),
    Column("source", String(1024), nullable=False),
    Column("fetched_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger, nullable=False, index=True),
    Column("payload", LargeBinary, nullable=False))
# Per-provider daily live-request counter (DART operator-key daily
# limit). Cache hits never increment it; only requests that leave
# the service count, matching how the provider counts.
PUBLIC_USAGE = Table("public_usage", metadata,
    Column("provider", String(24), primary_key=True),
    Column("day", String(10), primary_key=True),
    Column("requests", Integer, nullable=False))
ACCOUNTS = Table("accounts", metadata,
    Column("id", String(36), primary_key=True), Column("subject", String(180), unique=True, nullable=False),
    Column("email", String(254), unique=True, nullable=False), Column("role", String(12), nullable=False),
    Column("active", Boolean, nullable=False), Column("deep_allowed", Boolean, nullable=False),
    # Stage 1.5 remote user management. created_at/last_login_at are
    # NULL for rows that predate the columns (unknown, not epoch 0).
    # trusted is the protected "지인" list excluded from bulk actions;
    # blocked is separate from a forced logout: a blocked account
    # cannot sign in again until an admin unblocks it. Per-account
    # quota overrides are NULL = settings default, 0 = no allowance.
    Column("created_at", BigInteger), Column("last_login_at", BigInteger),
    Column("trusted", Boolean, nullable=False, server_default="false"),
    Column("blocked", Boolean, nullable=False, server_default="false"),
    Column("quota_day_jobs", Integer), Column("quota_month_jobs", Integer),
    Column("quota_day_tokens", BigInteger), Column("quota_month_tokens", BigInteger),
    Column("quota_day_micro_usd", BigInteger), Column("quota_month_micro_usd", BigInteger))
INVITES = Table("invites", metadata,
    Column("id", String(36), primary_key=True), Column("token_digest", String(64), unique=True, nullable=False),
    Column("email", String(254), nullable=False, index=True), Column("expires_at", BigInteger, nullable=False),
    Column("revoked", Boolean, nullable=False), Column("accepted_by", String(36)),
    # Invite lineage: who issued the code, when, and when it was
    # accepted. The code itself stays digest-only. NULL on rows that
    # predate the columns (issued_at is backfilled from expiry).
    Column("issued_by", String(36)), Column("issued_at", BigInteger),
    Column("accepted_at", BigInteger))
SESSIONS = Table("sessions", metadata,
    Column("digest", String(64), primary_key=True),
    Column("owner_id", ForeignKey("accounts.id", ondelete="CASCADE"), index=True, nullable=False),
    Column("expires_at", BigInteger, nullable=False, index=True), Column("revoked", Boolean, nullable=False),
    # Monotonic creation order (assigned under the write gate): two
    # sign-ins in the same second share expires_at, so expiry alone
    # cannot say which session is oldest when the cap revokes.
    Column("created_seq", BigInteger, nullable=False, server_default="0"))
PORTFOLIOS = Table("portfolios", metadata,
    Column("owner_id", ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True),
    Column("revision", String(36), nullable=False), Column("data", JSON(none_as_null=True), nullable=False))
REPORTS = Table("reports", metadata,
    Column("id", String(36), primary_key=True),
    Column("owner_id", ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("revision", String(36), nullable=False), Column("created_at", BigInteger, nullable=False),
    Column("snapshot", JSON(none_as_null=True), nullable=False), Column("basic", JSON(none_as_null=True), nullable=False),
    Column("summary", JSON(none_as_null=True)), Column("deep", JSON(none_as_null=True)))
JOBS = Table("jobs", metadata,
    Column("id", String(36), primary_key=True),
    Column("owner_id", ForeignKey("accounts.id", ondelete="SET NULL"), index=True),
    Column("report_id", ForeignKey("reports.id", ondelete="SET NULL"), index=True),
    Column("session_digest", String(64), nullable=False), Column("intent", String(36), nullable=False),
    Column("kind", String(8), nullable=False), Column("status", String(12), nullable=False, index=True),
    Column("reason", String(80)), Column("cancel_requested", Boolean, nullable=False),
    Column("created_at", BigInteger, nullable=False), Column("finished_at", BigInteger),
    Column("lease", String(36)), Column("lease_until", BigInteger),
    Column("calls", Integer, nullable=False), Column("in_flight", Boolean, nullable=False),
    Column("input_tokens", Integer, nullable=False), Column("output_tokens", Integer, nullable=False),
    UniqueConstraint("owner_id", "intent"))
USAGE = Table("usage", metadata,
    Column("job_id", String(36), primary_key=True),
    Column("owner_id", ForeignKey("accounts.id", ondelete="SET NULL"), index=True),
    Column("kind", String(8), nullable=False), Column("day", String(10), nullable=False, index=True),
    Column("month", String(7), nullable=False, index=True), Column("held", BigInteger, nullable=False),
    Column("spent", BigInteger, nullable=False), Column("uncertain", Boolean, nullable=False),
    # Token reservation mirroring held/spent: the job's token ceiling
    # is held at claim time and released as actuals land, so a
    # per-account token quota cannot be raced by parallel claims.
    Column("held_tokens", BigInteger, nullable=False, server_default="0"))
Index("ix_reports_owner_created", REPORTS.c.owner_id, REPORTS.c.created_at)
CONSENTS = Table("consents", metadata,
    Column("account_id", ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True),
    Column("terms_version", String(40), primary_key=True),
    Column("accepted_at", BigInteger, nullable=False))
# Audit rows carry ids and an event name only: never portfolio, symbol,
# email or token material. No FK, so an account_deleted row survives the
# account it describes (as a bare id).
AUDIT_LOG = Table("audit_log", metadata,
    Column("id", String(36), primary_key=True),
    Column("created_at", BigInteger, nullable=False, index=True),
    Column("actor_id", String(36), index=True),
    Column("target_id", String(36), index=True),
    Column("event", String(40), nullable=False, index=True),
    Column("detail", String(40)))
SCHEMA_MIGRATIONS = Table("schema_migrations", metadata,
    Column("version", Integer, primary_key=True),
    Column("applied_at", BigInteger, nullable=False))
AUDIT_EVENTS = frozenset({
    "invite_issued", "invite_revoked", "member_revoked", "ai_switch",
    "account_deleted", "account_export", "report_export", "consent_recorded",
    # Stage 1.5 admin actions.
    "member_trusted", "member_force_logout", "member_blocked",
    "member_unblocked", "member_quota_changed", "global_cap_changed",
    "member_deep_changed", "bulk_action",
})
# Admin action reasons are allowlisted codes, never free text, so a
# reason can never smuggle portfolio/symbol/token material into the
# audit log. The API accepts only these codes as well.
REASON_CODES = frozenset({
    "unspecified", "suspected_sharing", "cost_control", "security",
    "policy_violation", "owner_request",
})
# detail is allowlisted per event, never free text: a symbol-shaped
# token ("FAMALPHA", "005930") or any other caller-supplied string is
# rejected at the store layer, so nothing private can ride along even
# if a future call site passes user input by mistake. Events not
# listed here must carry no detail at all.
def _reasoned(*prefixes):
    # "<state>:<reason_code>" combos, e.g. "blocked:cost_control".
    return frozenset({None} | {f"{prefix}:{reason}" for prefix in prefixes
                               for reason in REASON_CODES})


_AUDIT_DETAILS = {
    "report_export": frozenset({"md", "json"}),
    "ai_switch": frozenset({"enabled", "disabled"}),
    "consent_recorded": frozenset({TERMS_VERSION}),
    "invite_revoked": _reasoned("revoked"),
    "member_revoked": _reasoned("revoked"),
    "member_trusted": _reasoned("trusted", "untrusted"),
    "member_force_logout": _reasoned("logout", "bulk_logout", "lineage_logout"),
    "member_blocked": _reasoned("blocked", "bulk_blocked", "lineage_blocked"),
    "member_unblocked": _reasoned("unblocked"),
    "member_quota_changed": _reasoned("set", "reset"),
    "global_cap_changed": _reasoned("set", "reset"),
    "member_deep_changed": _reasoned("enabled", "disabled"),
    "bulk_action": _reasoned("force_logout", "block"),
}
# actor/target are internal row ids only (accounts, invites, reports):
# canonical UUID shape or None, never an email, symbol or free text.
_AUDIT_ID = __import__("re").compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class Rejected(Exception):
    def __init__(self, status: int, code: str, retry_after: float | None = None):
        super().__init__(code)
        self.status, self.code = status, code
        # Seconds until the caller may retry, when actually known
        # (rate limiter); surfaced as the Retry-After header.
        self.retry_after = retry_after


def new_id() -> str:
    return str(uuid4())


def epoch() -> int:
    return int(time.time())


class AttemptLimiter:
    """Progressive delay for invite/session attempts, never a lockout.

    Consecutive failures for one (kind, email) key grow the required
    wait before the next attempt (0.5s, 1s, 2s, ... capped). The wait
    is slept through, not rejected: a legitimate user with the right
    code is delayed by at most the cap, so an attacker cannot lock a
    victim out by failing on purpose — they only slow themselves.
    A success resets the key. State is per-process and bounded.

    Attempts reserve a slot atomically before waiting: concurrent
    attempts for one key queue at least ``spacing`` apart instead of
    all reading the same remaining delay and bursting through
    together (the parallel bypass). A single attempt's wait is still
    capped, and the queue horizon is clamped to one cap ahead, so a
    flood cannot push the key's schedule far into the future — once
    it stops, the next legitimate attempt waits at most the cap.
    Waiting is async in the API (``await_turn``), so delayed attempts
    hold a coroutine, not a thread-pool thread.
    """

    MAX_KEYS = 4096
    # Beyond this many concurrent waiters for one key (or in total),
    # extra attempts still wait the capped delay but no longer extend
    # the reserved queue: waiter state stays bounded under a flood.
    MAX_WAITERS_PER_KEY = 128
    MAX_WAITERS = 1024

    def __init__(self, cap_seconds=8.0, *, clock=time.monotonic, sleep=time.sleep):
        self.cap = float(cap_seconds)
        self._clock, self._sleep = clock, sleep
        self._custom_sleep = sleep is not time.sleep
        self._lock = threading.Lock()
        # key -> [failures, last_failure, next_slot, waiters]
        self._state = {}
        self._waiters = 0

    @property
    def spacing(self):
        return min(0.5, self.cap) if self.cap > 0 else 0.0

    def delay_for(self, failures):
        if failures <= 0:
            return 0.0
        return min(self.cap, 0.5 * 2 ** (failures - 1))

    def _entry(self, key):
        entry = self._state.get(key)
        if entry is None:
            if len(self._state) >= self.MAX_KEYS:
                oldest = min(self._state, key=lambda k: self._state[k][1])
                del self._state[oldest]
            entry = self._state[key] = [0, 0.0, 0.0, 0]
        return entry

    def reserve(self, key):
        """Atomically reserve the next attempt slot; return its wait."""
        with self._lock:
            entry = self._entry(key)
            now = self._clock()
            earliest = entry[1] + self.delay_for(entry[0]) if entry[0] else now
            slot = max(now, earliest, entry[2])
            if (entry[3] < self.MAX_WAITERS_PER_KEY
                    and self._waiters < self.MAX_WAITERS):
                # Clamp the queue horizon: reservations never schedule
                # beyond one cap (+ one spacing) from now, however
                # many attempts pile up.
                entry[2] = min(slot + self.spacing, now + self.cap + self.spacing)
            entry[3] += 1
            self._waiters += 1
            return min(max(0.0, slot - now), self.cap)

    def _release(self, key):
        with self._lock:
            self._waiters = max(0, self._waiters - 1)
            entry = self._state.get(key)
            if entry is not None:
                entry[3] = max(0, entry[3] - 1)

    def wait(self, key):
        """Sleep out the reserved slot's delay (synchronous callers)."""
        delay = self.reserve(key)
        try:
            if delay > 0:
                self._sleep(delay)
            return delay
        finally:
            self._release(key)

    async def await_turn(self, key):
        """Async wait: a delayed attempt holds no thread-pool thread.

        A custom (test) sleep callable is invoked synchronously as a
        recorder; production waits on the event loop timer.
        """
        delay = self.reserve(key)
        try:
            if delay > 0:
                if self._custom_sleep:
                    self._sleep(delay)
                else:
                    await asyncio.sleep(delay)
            return delay
        finally:
            self._release(key)

    def wait_many(self, keys):
        """Reserve slots for several keys; sleep only the longest wait."""
        delays = [self.reserve(key) for key in keys]
        delay = max(delays, default=0.0)
        try:
            if delay > 0:
                self._sleep(delay)
            return delay
        finally:
            for key in keys:
                self._release(key)

    async def await_many(self, keys):
        delays = [self.reserve(key) for key in keys]
        delay = max(delays, default=0.0)
        try:
            if delay > 0:
                if self._custom_sleep:
                    self._sleep(delay)
                else:
                    await asyncio.sleep(delay)
            return delay
        finally:
            for key in keys:
                self._release(key)

    def record_failure(self, key):
        with self._lock:
            entry = self._entry(key)
            entry[0] += 1
            entry[1] = self._clock()
            return self.delay_for(entry[0])

    def record_success(self, key):
        with self._lock:
            # Waiters already holding a reserved delay keep it (and
            # still release the total count when they wake); only the
            # failure progression and queue reset.
            self._state.pop(key, None)

class SlidingWindowLimiter:
    """Per-key request caps for export / basic-report creation.

    In-memory and per-process (single API instance assumption; see the
    runbook). A rejected request is not recorded, so hitting the cap
    does not extend the wait. Keys are (kind, account-or-ip-hash); raw
    IPs are never stored.
    """

    MAX_KEYS = 8192

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._hits = {}

    def check(self, limits):
        """limits: [(key, max_hits, window_seconds)] checked atomically.

        Returns 0 when allowed (and records the hit under every key),
        else the seconds until the oldest blocking hit expires.
        """
        now = self._clock()
        with self._lock:
            retry = 0.0
            pruned = {}
            for key, maximum, window in limits:
                hits = [at for at in self._hits.get(key, []) if now - at < window]
                pruned[key] = hits
                if len(hits) >= maximum:
                    retry = max(retry, window - (now - hits[0]))
            if retry > 0:
                self._hits.update(pruned)
                return retry
            if len(self._hits) >= self.MAX_KEYS:
                oldest = min(self._hits, key=lambda k: self._hits[k][-1] if self._hits[k] else 0)
                del self._hits[oldest]
            for key, _, _ in limits:
                pruned[key].append(now)
            self._hits.update(pruned)
            return 0.0


class Store:
    def __init__(self, settings: Settings):
        self.settings = settings
        sqlite = settings.database_url.startswith("sqlite")
        memory = sqlite and ":memory:" in settings.database_url
        pool = {} if memory else {
            "pool_size": settings.db_pool_size,
            "max_overflow": settings.db_pool_size,
            "pool_timeout": settings.db_pool_timeout_seconds,
            "pool_recycle": 1800,
        }
        if sqlite:
            connect_args = {"timeout": 20}
        else:
            # Bounded connect + per-statement ceiling: a wedged query
            # must not hold the write gate (or a pool slot) forever.
            connect_args = {
                "connect_timeout": settings.db_pool_timeout_seconds,
                "options": f"-c statement_timeout={settings.db_statement_timeout_ms}",
            }
        self.engine = create_engine(settings.database_url, pool_pre_ping=True,
                                    hide_parameters=True, connect_args=connect_args,
                                    **pool)
        if sqlite:
            @event.listens_for(self.engine, "connect")
            def setup(connection, _):
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA busy_timeout=20000")

    # Sequential schema migrations. Each step is idempotent DDL so a
    # pre-migration deployment (tables exist, no version rows) upgrades
    # in place; applied versions are recorded in schema_migrations.
    MIGRATIONS = (1, 2, 3, 4)
    BASELINE_TABLES = (CONTROL, PUBLIC_RATE, ACCOUNTS, INVITES, SESSIONS,
                       PORTFOLIOS, REPORTS, JOBS, USAGE)

    def _migrate_1(self, connection):
        for table in self.BASELINE_TABLES:
            table.create(connection, checkfirst=True)
        existing = {column["name"] for column in
                    inspect(connection).get_columns("sessions")}
        if "created_seq" not in existing:
            # Pre-existing deployment: add the creation-order field
            # and backfill in expiry order (the best order the old
            # rows carry; same-second ties were already arbitrary).
            connection.execute(text(
                "ALTER TABLE sessions ADD COLUMN created_seq "
                "BIGINT NOT NULL DEFAULT 0"))
            rows = connection.execute(select(SESSIONS.c.digest).order_by(
                SESSIONS.c.expires_at, SESSIONS.c.digest)).scalars().all()
            for sequence, session_digest in enumerate(rows, 1):
                connection.execute(update(SESSIONS).where(
                    SESSIONS.c.digest == session_digest)
                    .values(created_seq=sequence))
        connection.execute(text(
            "INSERT INTO service_control (id, revision, ai_enabled) VALUES (1, 1, false) "
            "ON CONFLICT (id) DO NOTHING"
        ))

    def _migrate_2(self, connection):
        # Stage 1: consent records and the audit log.
        CONSENTS.create(connection, checkfirst=True)
        AUDIT_LOG.create(connection, checkfirst=True)

    # Stage 1.5 columns, added idempotently so a pre-1.5 deployment
    # (and a fresh one, whose baseline tables already carry them)
    # both converge. Types are plain SQL understood by SQLite and
    # PostgreSQL alike.
    _STAGE15_COLUMNS = {
        "service_control": (("global_day_micro_usd", "BIGINT"),
                            ("global_month_micro_usd", "BIGINT")),
        "accounts": (("created_at", "BIGINT"), ("last_login_at", "BIGINT"),
                     ("trusted", "BOOLEAN NOT NULL DEFAULT FALSE"),
                     ("blocked", "BOOLEAN NOT NULL DEFAULT FALSE"),
                     ("quota_day_jobs", "INTEGER"),
                     ("quota_month_jobs", "INTEGER"),
                     ("quota_day_tokens", "BIGINT"),
                     ("quota_month_tokens", "BIGINT"),
                     ("quota_day_micro_usd", "BIGINT"),
                     ("quota_month_micro_usd", "BIGINT")),
        "invites": (("issued_by", "VARCHAR(36)"), ("issued_at", "BIGINT"),
                    ("accepted_at", "BIGINT")),
        "usage": (("held_tokens", "BIGINT NOT NULL DEFAULT 0"),),
    }

    def _migrate_3(self, connection):
        # Stage 1.5: remote user management fields.
        for table, columns in self._STAGE15_COLUMNS.items():
            existing = {column["name"] for column in
                        inspect(connection).get_columns(table)}
            for name, ddl in columns:
                if name not in existing:
                    connection.execute(text(
                        f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
        # A pre-1.5 revoked member (active=false) is a blocked
        # account in the new vocabulary; unblocking restores it.
        connection.execute(update(ACCOUNTS).where(~ACCOUNTS.c.active)
                           .values(blocked=True))
        # Best available join time for existing accounts is their
        # earliest consent; accounts without one stay NULL (unknown).
        consents = connection.execute(
            select(CONSENTS.c.account_id, func.min(CONSENTS.c.accepted_at))
            .group_by(CONSENTS.c.account_id)).all()
        for account_id, accepted_at in consents:
            connection.execute(update(ACCOUNTS).where(
                ACCOUNTS.c.id == account_id, ACCOUNTS.c.created_at.is_(None))
                .values(created_at=accepted_at))
        # Invite issue time is recoverable from the fixed TTL.
        connection.execute(update(INVITES).where(
            INVITES.c.issued_at.is_(None))
            .values(issued_at=INVITES.c.expires_at - INVITE_TTL))

    def _migrate_4(self, connection):
        # Stage 3: shared public-data cache and daily provider
        # request counters. Neither table carries an account id.
        PUBLIC_CACHE.create(connection, checkfirst=True)
        PUBLIC_USAGE.create(connection, checkfirst=True)

    def initialize(self):
        """Initialize/migrate the schema as a deployment step, outside API requests."""
        with self.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text("SELECT pg_advisory_xact_lock(570811604)"))
            SCHEMA_MIGRATIONS.create(connection, checkfirst=True)
            applied = set(connection.execute(
                select(SCHEMA_MIGRATIONS.c.version)).scalars())
            if applied - set(self.MIGRATIONS):
                # A database migrated by newer code: refuse before
                # writing anything, instead of running old code
                # against a schema it does not understand.
                raise RuntimeError("hosted schema is newer than this code")
            for version in self.MIGRATIONS:
                if version in applied:
                    continue
                getattr(self, f"_migrate_{version}")(connection)
                connection.execute(insert(SCHEMA_MIGRATIONS).values(
                    version=version, applied_at=epoch()))
        self.ready()

    def ready(self):
        with self.engine.connect() as connection:
            if connection.scalar(select(CONTROL.c.revision).where(CONTROL.c.id == 1)) != 1:
                raise RuntimeError("unsupported hosted schema version")
            applied = set(connection.execute(
                select(SCHEMA_MIGRATIONS.c.version)).scalars())
            if applied - set(self.MIGRATIONS):
                raise RuntimeError("hosted schema is newer than this code")
            if not set(self.MIGRATIONS) <= applied:
                raise RuntimeError("hosted schema migrations are not applied")

    @contextmanager
    def transaction(self, *, read_only=False):
        if read_only:
            # Reads skip the application write gate. PostgreSQL gets
            # a repeatable-read snapshot so multi-query reads (export,
            # admin) stay consistent and run alongside writers.
            # SQLite has no such snapshot here (rollback journal, no
            # WAL): its file lock still serializes a reader against a
            # writer — the busy timeout absorbs that wait, and the
            # held SHARED lock is what keeps a multi-query read
            # consistent, at the cost of delaying the writer.
            options = ({} if self.engine.dialect.name == "sqlite"
                       else {"isolation_level": "REPEATABLE READ"})
            with self.engine.connect().execution_options(**options) as connection:
                with connection.begin():
                    yield connection
            return
        # A single row lock serializes policy, quota and session changes.
        # No network/model requests run inside this transaction.
        with self.engine.begin() as connection:
            gate = connection.execute(
                update(CONTROL).where(CONTROL.c.id == 1, CONTROL.c.revision == 1)
                .values(revision=CONTROL.c.revision)
            )
            if gate.rowcount != 1:
                raise RuntimeError("hosted schema is not ready")
            yield connection

    @staticmethod
    def audit(connection, actor_id, target_id, event, detail=None):
        if (event not in AUDIT_EVENTS
                or detail not in _AUDIT_DETAILS.get(event, {None})
                or any(value is not None and not (isinstance(value, str)
                                                  and _AUDIT_ID.fullmatch(value))
                       for value in (actor_id, target_id))):
            raise ValueError("invalid audit entry")
        connection.execute(insert(AUDIT_LOG).values(
            id=new_id(), created_at=epoch(), actor_id=actor_id,
            target_id=target_id, event=event, detail=detail))

    @staticmethod
    def consented(connection, account_id):
        return connection.scalar(select(CONSENTS.c.accepted_at).where(
            CONSENTS.c.account_id == account_id,
            CONSENTS.c.terms_version == TERMS_VERSION)) is not None

    def record_consent(self, connection, account_id):
        if self.consented(connection, account_id):
            return False
        connection.execute(insert(CONSENTS).values(
            account_id=account_id, terms_version=TERMS_VERSION,
            accepted_at=epoch()))
        self.audit(connection, account_id, account_id,
                   "consent_recorded", TERMS_VERSION)
        return True

    def account(self, connection, identity: Identity):
        return connection.execute(select(ACCOUNTS).where(
            ACCOUNTS.c.subject == identity.subject, ACCOUNTS.c.email == identity.email,
        )).mappings().one_or_none()

    def require(self, connection, identity: Identity, sid: str | None, *, admin: bool = False,
                consent_exempt: bool = False, data_rights: bool = False):
        # data_rights is the narrowest exemption: it additionally
        # tolerates a blocked/inactive account, but only the routes
        # that pass it (profile, logout, account export/delete) ever
        # answer. Consent recording and every general/admin route
        # still require an active, unblocked account, so a blocked
        # data-rights session cannot consent its way back in, run
        # jobs, or reach any general feature.
        if not sid or len(sid) != 43:
            raise Rejected(401, "session_required")
        query = select(ACCOUNTS).join(
            SESSIONS, SESSIONS.c.owner_id == ACCOUNTS.c.id).where(
                ACCOUNTS.c.subject == identity.subject, ACCOUNTS.c.email == identity.email,
                SESSIONS.c.digest == digest(sid), ~SESSIONS.c.revoked,
                SESSIONS.c.expires_at > epoch())
        if not data_rights:
            query = query.where(ACCOUNTS.c.active, ~ACCOUNTS.c.blocked)
        owner = connection.execute(query).mappings().one_or_none()
        if owner is None:
            raise Rejected(401, "session_required")
        if admin and owner["role"] != "admin":
            raise Rejected(403, "permission_required")
        if (not consent_exempt and not data_rights
                and not self.consented(connection, owner["id"])):
            raise Rejected(403, "consent_required")
        return owner

    def start_session(self, connection, identity: Identity, code: str | None,
                      consent_version: str | None = None,
                      data_rights: bool = False) -> str:
        account = self.account(connection, identity)
        if data_rights and (code is not None or account is None):
            # Data-rights entry (export/delete without re-consenting)
            # is only for an existing account whose session expired.
            # It never creates an account and never consumes an
            # invite: joining still requires consent.
            raise Rejected(403, "consent_required")
        if code is not None or account is None and identity.email not in self.settings.admin_emails:
            invite = connection.execute(select(INVITES).where(
                INVITES.c.token_digest == digest(code or ""), INVITES.c.email == identity.email,
                INVITES.c.expires_at > epoch(), ~INVITES.c.revoked, INVITES.c.accepted_by.is_(None),
            )).mappings().one_or_none()
            if invite is None:
                raise Rejected(403, "invitation_invalid")
        else:
            invite = None
        if account is None:
            taken = connection.execute(select(ACCOUNTS.c.id).where(
                (ACCOUNTS.c.subject == identity.subject) | (ACCOUNTS.c.email == identity.email)
            )).first()
            if taken:
                raise Rejected(403, "permission_required")
            account = dict(id=new_id(), subject=identity.subject, email=identity.email,
                           role="admin" if identity.email in self.settings.admin_emails else "member",
                           active=True, deep_allowed=False, created_at=epoch(),
                           last_login_at=None, trusted=False, blocked=False)
            connection.execute(insert(ACCOUNTS).values(**account))
        if (not account["active"] or account["blocked"]) and not data_rights:
            # Blocked (or legacy-revoked): no general session, and an
            # invite code presented here is not consumed, so
            # unblocking later is not defeated by a burnt code. The
            # one exception is a data-rights-only session (export /
            # delete / logout): blocking must not lock the owner out
            # of their own data, and require(data_rights=True) keeps
            # that session off every other route.
            raise Rejected(403, "permission_required")
        # Consent gates account creation / invite acceptance / a terms
        # version bump. Rejecting here leaves the invite unconsumed.
        # A data-rights session skips recording consent and stays
        # limited by require(): only profile, logout and account
        # export/delete answer (for a blocked account, not even
        # consent recording); every general route still refuses.
        if not data_rights and not self.consented(connection, account["id"]):
            if consent_version != TERMS_VERSION:
                raise Rejected(403, "consent_required")
            self.record_consent(connection, account["id"])
        if invite:
            connection.execute(update(INVITES).where(INVITES.c.id == invite["id"])
                               .values(accepted_by=account["id"], accepted_at=epoch()))
        if account["active"] and not account["blocked"]:
            # A blocked data-rights entry is not a login; do not
            # refresh the admin screen's last-login stamp for it.
            connection.execute(update(ACCOUNTS).where(ACCOUNTS.c.id == account["id"])
                               .values(last_login_at=epoch()))
        # Session cap + hygiene: expired/revoked rows are pruned, and
        # beyond the per-account cap the oldest live sessions are
        # revoked (newest sign-in wins) instead of accumulating.
        connection.execute(delete(SESSIONS).where(
            SESSIONS.c.owner_id == account["id"],
            (SESSIONS.c.expires_at <= epoch()) | SESSIONS.c.revoked))
        # Newest first by creation sequence: same-second sign-ins
        # share expires_at, so expiry order alone could revoke the
        # newest session instead of the oldest.
        live = connection.execute(select(SESSIONS.c.digest).where(
            SESSIONS.c.owner_id == account["id"], ~SESSIONS.c.revoked,
            SESSIONS.c.expires_at > epoch()).order_by(
            SESSIONS.c.created_seq.desc(), SESSIONS.c.expires_at.desc(),
            SESSIONS.c.digest)).scalars().all()
        excess = live[self.settings.max_sessions_per_account - 1:]
        if excess:
            connection.execute(update(SESSIONS).where(
                SESSIONS.c.digest.in_(excess)).values(revoked=True))
        sid = secrets.token_urlsafe(32)
        # Assigned inside the serialized write gate, so sequences are
        # strictly increasing in sign-in order.
        sequence = (connection.scalar(select(func.max(SESSIONS.c.created_seq))) or 0) + 1
        connection.execute(insert(SESSIONS).values(
            digest=digest(sid), owner_id=account["id"],
            expires_at=epoch() + SESSION_TTL, revoked=False, created_seq=sequence))
        return sid

    def create_invite(self, connection, address: str, issued_by: str | None = None):
        # One pending code per address. Replacement atomically invalidates the old code.
        connection.execute(update(INVITES).where(
            INVITES.c.email == address, INVITES.c.accepted_by.is_(None)
        ).values(revoked=True))
        token, invite_id = secrets.token_urlsafe(32), new_id()
        issued = epoch()
        expires = issued + INVITE_TTL
        connection.execute(insert(INVITES).values(
            id=invite_id, token_digest=digest(token), email=address,
            expires_at=expires, revoked=False, issued_by=issued_by,
            issued_at=issued))
        return {"id": invite_id, "code": token, "expires_at": expires}

    def cancel_jobs(self, connection, condition, reason):
        connection.execute(update(JOBS).where(condition, JOBS.c.status == "queued").values(
            status="cancelled", reason=reason, finished_at=epoch(), cancel_requested=True))
        connection.execute(update(JOBS).where(condition, JOBS.c.status == "running").values(
            cancel_requested=True, reason=reason))

    def logout(self, connection, sid: str):
        session = digest(sid)
        connection.execute(update(SESSIONS).where(SESSIONS.c.digest == session).values(revoked=True))
        self.cancel_jobs(connection, JOBS.c.session_digest == session, "session_revoked")

    # --- Stage 1.5 admin actions -----------------------------------
    # Every action is member-only: the owner/admin account can never
    # be a target, so a bulk or lineage action cannot cut the
    # operator's own session. There is deliberately no way to grant
    # or revoke the admin role itself (single-operator assumption).
    @staticmethod
    def _member(connection, owner_id: str):
        member = connection.execute(select(ACCOUNTS).where(
            ACCOUNTS.c.id == owner_id, ACCOUNTS.c.role == "member")
        ).mappings().one_or_none()
        if member is None:
            raise Rejected(404, "not_found")
        return member

    @staticmethod
    def _reason(reason):
        return reason if reason in REASON_CODES else "unspecified"

    def _revoke_sessions_and_jobs(self, connection, owner_id, job_reason):
        connection.execute(update(SESSIONS).where(
            SESSIONS.c.owner_id == owner_id).values(revoked=True))
        self.cancel_jobs(connection, JOBS.c.owner_id == owner_id, job_reason)

    def force_logout_member(self, connection, owner_id, actor_id=None,
                            reason=None, *, scope="logout"):
        """Revoke every session and cancel jobs; re-login stays open.

        This is the soft action: unlike blocking, the account can
        sign in again immediately, so it only ends current access.
        """
        self._member(connection, owner_id)
        self._revoke_sessions_and_jobs(connection, owner_id, "session_revoked")
        self.audit(connection, actor_id, owner_id, "member_force_logout",
                   f"{scope}:{self._reason(reason)}")

    def block_member(self, connection, owner_id, actor_id=None,
                     reason=None, *, scope="blocked"):
        """Block sign-in entirely until unblocked (sessions+jobs cut)."""
        self._member(connection, owner_id)
        connection.execute(update(ACCOUNTS).where(ACCOUNTS.c.id == owner_id)
                           .values(blocked=True, active=False, deep_allowed=False))
        self._revoke_sessions_and_jobs(connection, owner_id, "membership_revoked")
        self.audit(connection, actor_id, owner_id, "member_blocked",
                   f"{scope}:{self._reason(reason)}")

    def unblock_member(self, connection, owner_id, actor_id=None, reason=None):
        self._member(connection, owner_id)
        # Deep permission is not restored implicitly; re-grant it
        # explicitly if still intended.
        connection.execute(update(ACCOUNTS).where(ACCOUNTS.c.id == owner_id)
                           .values(blocked=False, active=True))
        self.audit(connection, actor_id, owner_id, "member_unblocked",
                   f"unblocked:{self._reason(reason)}")

    def set_trusted(self, connection, owner_id, enabled, actor_id=None,
                    reason=None):
        self._member(connection, owner_id)
        connection.execute(update(ACCOUNTS).where(ACCOUNTS.c.id == owner_id)
                           .values(trusted=bool(enabled)))
        self.audit(connection, actor_id, owner_id, "member_trusted",
                   f"{'trusted' if enabled else 'untrusted'}:{self._reason(reason)}")

    QUOTA_FIELDS = ("quota_day_jobs", "quota_month_jobs", "quota_day_tokens",
                    "quota_month_tokens", "quota_day_micro_usd",
                    "quota_month_micro_usd")

    def set_member_quota(self, connection, owner_id, overrides,
                         actor_id=None, reason=None):
        self._member(connection, owner_id)
        values = {field: overrides.get(field) for field in self.QUOTA_FIELDS}
        connection.execute(update(ACCOUNTS).where(ACCOUNTS.c.id == owner_id)
                           .values(**values))
        state = "reset" if all(value is None for value in values.values()) else "set"
        self.audit(connection, actor_id, owner_id, "member_quota_changed",
                   f"{state}:{self._reason(reason)}")

    def set_global_caps(self, connection, day_micro_usd, month_micro_usd,
                        actor_id=None, reason=None):
        connection.execute(update(CONTROL).where(CONTROL.c.id == 1).values(
            global_day_micro_usd=day_micro_usd,
            global_month_micro_usd=month_micro_usd))
        state = ("reset" if day_micro_usd is None and month_micro_usd is None
                 else "set")
        self.audit(connection, actor_id, None, "global_cap_changed",
                   f"{state}:{self._reason(reason)}")

    def bulk_targets(self, connection, action):
        """Accounts a bulk action would hit right now.

        Trusted (지인) members and the admin/owner are always
        excluded. Force-logout targets only members with a live
        session; block targets only members not already blocked.
        Recomputed from the database on every call, so a preview can
        never freeze a stale target list into the execution.
        """
        query = select(ACCOUNTS.c.id, ACCOUNTS.c.email).where(
            ACCOUNTS.c.role == "member", ~ACCOUNTS.c.trusted)
        if action == "force_logout":
            query = query.where(ACCOUNTS.c.id.in_(
                select(SESSIONS.c.owner_id).where(
                    ~SESSIONS.c.revoked, SESSIONS.c.expires_at > epoch())))
        elif action == "block":
            query = query.where(~ACCOUNTS.c.blocked, ACCOUNTS.c.active)
        else:
            raise Rejected(422, "invalid_input")
        return [dict(row) for row in connection.execute(
            query.order_by(ACCOUNTS.c.email)).mappings()]

    def bulk_action(self, connection, action, actor_id=None, reason=None):
        # Server-side recalculation at execution time: whatever the
        # preview showed, trusted/owner exclusion is re-derived here
        # under the write gate.
        targets = self.bulk_targets(connection, action)
        for target in targets:
            if action == "force_logout":
                self.force_logout_member(connection, target["id"], actor_id,
                                         reason, scope="bulk_logout")
            else:
                self.block_member(connection, target["id"], actor_id,
                                  reason, scope="bulk_blocked")
        self.audit(connection, actor_id, None, "bulk_action",
                   f"{action}:{self._reason(reason)}")
        return targets

    def lineage_action(self, connection, invite_id, action, actor_id=None,
                       reason=None):
        """Act on the account(s) that joined through one invite.

        Separate from revoking the code itself. Trusted members are
        protected here too: untrust first if the action is intended.
        """
        invitation = connection.execute(select(INVITES).where(
            INVITES.c.id == invite_id)).mappings().one_or_none()
        if invitation is None:
            raise Rejected(404, "not_found")
        if not invitation["accepted_by"]:
            raise Rejected(409, "invite_unused")
        member = self._member(connection, invitation["accepted_by"])
        if member["trusted"]:
            raise Rejected(409, "trusted_protected")
        if action == "force_logout":
            self.force_logout_member(connection, member["id"], actor_id,
                                     reason, scope="lineage_logout")
        elif action == "block":
            self.block_member(connection, member["id"], actor_id,
                              reason, scope="lineage_blocked")
        else:
            raise Rejected(422, "invalid_input")
        return {"id": member["id"], "email": member["email"]}

    def revoke_member(self, connection, owner_id: str, actor_id: str | None = None):
        # Legacy combined action kept for API compatibility; the
        # admin UI uses force-logout / block separately.
        self._member(connection, owner_id)
        connection.execute(update(ACCOUNTS).where(ACCOUNTS.c.id == owner_id)
                           .values(active=False, blocked=True, deep_allowed=False))
        self._revoke_sessions_and_jobs(connection, owner_id, "membership_revoked")
        self.audit(connection, actor_id, owner_id, "member_revoked",
                   "revoked:unspecified")

    def revoke_invite(self, connection, invite_id: str, actor_id: str | None = None,
                      reason=None):
        # Code revocation only: an already-accepted code's account is
        # untouched here; use lineage_action for that account.
        invitation = connection.execute(select(INVITES).where(INVITES.c.id == invite_id)).mappings().one_or_none()
        if invitation is None:
            raise Rejected(404, "not_found")
        connection.execute(update(INVITES).where(INVITES.c.id == invite_id).values(revoked=True))
        self.audit(connection, actor_id, invite_id, "invite_revoked",
                   f"revoked:{self._reason(reason)}")

    def delete_account(self, connection, owner):
        self.audit(connection, owner["id"], owner["id"], "account_deleted")
        self.cancel_jobs(connection, JOBS.c.owner_id == owner["id"], "account_deleted")
        # Remove membership and private rows through FKs. Keep de-identified billing
        # totals and any active worker lease until its call is accounted for.
        connection.execute(delete(INVITES).where(INVITES.c.email == owner["email"]))
        connection.execute(delete(ACCOUNTS).where(ACCOUNTS.c.id == owner["id"]))

    def replace_portfolio(self, connection, owner_id, expected_revision, data):
        current = connection.scalar(select(PORTFOLIOS.c.revision).where(PORTFOLIOS.c.owner_id == owner_id))
        if current != expected_revision:
            raise Rejected(409, "portfolio_changed")
        revision = new_id()
        if current is None:
            connection.execute(insert(PORTFOLIOS).values(owner_id=owner_id, revision=revision, data=data))
        else:
            connection.execute(update(PORTFOLIOS).where(PORTFOLIOS.c.owner_id == owner_id)
                               .values(revision=revision, data=data))
        return {"revision": revision, "data": data}

    @staticmethod
    def owned(connection, table, owner_id, resource_id):
        row = connection.execute(select(table).where(table.c.id == resource_id,
                                                      table.c.owner_id == owner_id)).mappings().one_or_none()
        if row is None:
            raise Rejected(404, "not_found")
        return row
