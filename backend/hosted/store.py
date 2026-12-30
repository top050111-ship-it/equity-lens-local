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
from .terms import (ENCRYPTION_STATES, consent_covers,
                    consent_version as consent_version_token)

metadata = MetaData()
CONTROL = Table("service_control", metadata,
    Column("id", Integer, primary_key=True), Column("revision", Integer, nullable=False),
    Column("ai_enabled", Boolean, nullable=False),
    # Stage 1.5 global cost caps: NULL means the settings default, so
    # an operator override (including 0 = stop new AI work) is a row
    # update, never a redeploy.
    Column("global_day_micro_usd", BigInteger),
    Column("global_month_micro_usd", BigInteger),
    # Stage 4 worker heartbeat (observability): last claim-loop
    # tick, NULL until a worker has run. No account data.
    Column("worker_last_seen_at", BigInteger))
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
    Column("created_seq", BigInteger, nullable=False, server_default="0"),
    # Stage 4 session self-service. public_id is the only session
    # identifier ever shown to the owner (the digest stays server
    # side). device_label is a coarse browser/OS family derived
    # server-side, never the raw User-Agent; ip_hash is the gateway
    # HMAC, never a raw IP. created_at is NULL for pre-stage-4 rows.
    Column("public_id", String(36), unique=True),
    Column("created_at", BigInteger),
    Column("device_label", String(64)),
    Column("ip_hash", String(64)))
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
    # Stage 4 BYOK funding: "operator" (default, operator key and
    # ledger) or "byok" (the owner's own key; separate ledger
    # bucket, never counted against operator caps).
    Column("funding", String(8), nullable=False, server_default="operator"),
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
    Column("held_tokens", BigInteger, nullable=False, server_default="0"),
    Column("funding", String(8), nullable=False, server_default="operator"))
Index("ix_reports_owner_created", REPORTS.c.owner_id, REPORTS.c.created_at)
CONSENTS = Table("consents", metadata,
    Column("account_id", ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True),
    Column("terms_version", String(40), primary_key=True),
    Column("accepted_at", BigInteger, nullable=False))
# Stage 4 BYOK keys: ciphertext only (AES-GCM via hosted.crypto,
# AAD-bound to the owner). The plaintext key exists only in memory
# during a job the owner funded; it is never returned by any API.
# fingerprint is a short hash prefix so the owner can tell which
# key is stored without the key (or its tail) being shown.
BYOK_KEYS = Table("byok_keys", metadata,
    Column("owner_id", ForeignKey("accounts.id", ondelete="CASCADE"),
           primary_key=True),
    Column("provider", String(16), nullable=False),
    Column("ciphertext", String(1024), nullable=False),
    Column("fingerprint", String(16), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False))
# Data BYOK keys (FRED/OpenDART): same ciphertext-only contract as
# BYOK_KEYS, one row per (owner, provider). The AAD field binds the
# provider ("data_key:fred"), so a ciphertext copied into the other
# provider's row -- or another account's -- will not decrypt. The
# plaintext exists only in worker memory during that owner's deep
# collection; no API ever returns it.
DATA_PROVIDERS = ("fred", "dart")
DATA_KEYS = Table("data_keys", metadata,
    Column("owner_id", ForeignKey("accounts.id", ondelete="CASCADE"),
           primary_key=True),
    Column("provider", String(16), primary_key=True),
    Column("ciphertext", String(1024), nullable=False),
    Column("fingerprint", String(16), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False))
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
    # Stage 4 self-service / BYOK. Details stay allowlisted codes;
    # a BYOK key or its fingerprint never enters the audit log.
    "session_revoked", "sessions_revoked_others",
    "admin_role_synced",
    "byok_key_set", "byok_key_deleted",
    "data_key_set", "data_key_deleted",
    "alerts_dispatched",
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
    # Full account export keeps detail None; the portfolio-only
    # restore file is distinguished so the audit trail shows which
    # file left the server.
    "account_export": frozenset({None, "portfolio_restore"}),
    "ai_switch": frozenset({"enabled", "disabled"}),
    # Detail is the state-specific consent token, so the audit
    # log preserves which encryption wording was consented to
    # even after a later re-consent replaces the consent row.
    "consent_recorded": frozenset(
        consent_version_token(state) for state in ENCRYPTION_STATES),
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
    "session_revoked": frozenset({"self", "current"}),
    "admin_role_synced": frozenset({"promoted", "demoted"}),
    "sessions_revoked_others": frozenset({"others"}),
    "byok_key_set": frozenset({"set", "replaced"}),
    "byok_key_deleted": frozenset({"deleted"}),
    # Provider + action only; never the key or its fingerprint.
    "data_key_set": frozenset(
        f"{provider}:{action}" for provider in DATA_PROVIDERS
        for action in ("set", "replaced")),
    "data_key_deleted": frozenset(DATA_PROVIDERS),
    "alerts_dispatched": frozenset({"manual"}),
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

        # Stage 4 keyring (empty = legacy plaintext, see crypto.py).
        self.keyring = settings.keyring

    # -- encrypted JSON fields (stage 4) ---------------------------
    # Every read/write of portfolio/report content goes through
    # these two helpers so no call site can forget a field. A
    # decryption failure (lost/rotated-out key, tampered row)
    # fails closed as 503 data_unavailable: the row is preserved
    # for key recovery, never returned as garbage or partial data.
    @staticmethod
    def _aad_field(field, row_id):
        # Row binding: report fields bind the report id into the
        # GCM associated data, so a ciphertext copied into another
        # report row (same owner, same field) will not decrypt.
        return f"{field}:{row_id}" if row_id else field

    def encode_field(self, owner_id, field, value, row_id=None):
        return self.keyring.encrypt_json(
            owner_id, self._aad_field(field, row_id), value)

    def decode_field(self, owner_id, field, value, row_id=None):
        from .crypto import DecryptionError
        try:
            return self.keyring.decrypt_json(
                owner_id, self._aad_field(field, row_id), value)
        except DecryptionError:
            if not row_id:
                raise Rejected(503, "data_unavailable") from None
            # Pre-row-binding rows (owner+field AAD only) stay
            # readable until reencrypt rewrites them row-bound.
            # A row-bound ciphertext copied to another row fails
            # both attempts, so the binding still holds for every
            # row written by current code.
            try:
                return self.keyring.decrypt_json(owner_id, field, value)
            except DecryptionError:
                raise Rejected(503, "data_unavailable") from None

    def decode_report(self, row):
        """Plaintext report dict from a stored row (owner-scoped)."""
        return {
            "id": row["id"], "revision": row["revision"],
            "created_at": row["created_at"],
            "snapshot": self.decode_field(
                row["owner_id"], "snapshot", row["snapshot"],
                row_id=row["id"]),
            "basic": self.decode_field(
                row["owner_id"], "basic", row["basic"], row_id=row["id"]),
            "summary": self.decode_field(
                row["owner_id"], "summary", row["summary"],
                row_id=row["id"]),
            "deep": self.decode_field(
                row["owner_id"], "deep", row["deep"], row_id=row["id"]),
        }

    # Sequential schema migrations. Each step is idempotent DDL so a
    # pre-migration deployment (tables exist, no version rows) upgrades
    # in place; applied versions are recorded in schema_migrations.
    MIGRATIONS = (1, 2, 3, 4, 5, 6)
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

    _STAGE4_COLUMNS = {
        "service_control": (("worker_last_seen_at", "BIGINT"),),
        "sessions": (("public_id", "VARCHAR(36)"),
                     ("created_at", "BIGINT"),
                     ("device_label", "VARCHAR(64)"),
                     ("ip_hash", "VARCHAR(64)")),
        "jobs": (("funding", "VARCHAR(8) NOT NULL DEFAULT 'operator'"),),
        "usage": (("funding", "VARCHAR(8) NOT NULL DEFAULT 'operator'"),),
    }

    def _migrate_5(self, connection):
        # Stage 4: session self-service fields, BYOK funding/keys,
        # worker heartbeat. Additive only; existing rows keep their
        # data (funding defaults to operator, session public ids
        # are backfilled). Encrypted JSON fields need no schema
        # change (wrapper objects in the same columns), so rolling
        # back this migration is a code rollback plus, only if
        # encryption was enabled, the documented decrypt-all step.
        for table, columns in self._STAGE4_COLUMNS.items():
            existing = {column["name"] for column in
                        inspect(connection).get_columns(table)}
            for name, ddl in columns:
                if name not in existing:
                    connection.execute(text(
                        f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
        BYOK_KEYS.create(connection, checkfirst=True)
        missing = connection.execute(select(SESSIONS.c.digest).where(
            SESSIONS.c.public_id.is_(None))).scalars().all()
        for session_digest in missing:
            connection.execute(update(SESSIONS).where(
                SESSIONS.c.digest == session_digest)
                .values(public_id=new_id()))

    def _migrate_6(self, connection):
        # Data BYOK: per-user FRED/OpenDART keys, ciphertext only.
        # Additive table; rolling back is a code rollback plus the
        # documented decrypt-all step, which deletes these rows
        # rather than ever writing a user key in plaintext.
        DATA_KEYS.create(connection, checkfirst=True)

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

    def encryption_state(self, connection):
        """Current terms encryption state: off/transition/on.

        Keys configured but any stored field still plaintext,
        malformed or on a key this process does not hold means
        the deployment is only in transition, however the keys
        are configured. Early-exits on the first such field;
        the on state necessarily scans every field. That scan
        runs on consent checks, which is acceptable at invite
        scale and keeps the wording honest without a cache that
        could disagree with the terms a client just fetched.
        """
        if not self.keyring.enabled:
            return "off"
        for _, _, _, _, row in self._field_rows(connection):
            if row["value"] is not None and \
                    self.keyring.classify(row["value"])[0] != "encrypted":
                return "transition"
        for row in connection.execute(select(BYOK_KEYS)).mappings():
            if self.keyring.classify(row["ciphertext"])[0] != "encrypted":
                return "transition"
        for row in connection.execute(select(DATA_KEYS)).mappings():
            if self.keyring.classify(row["ciphertext"])[0] != "encrypted":
                return "transition"
        return "on"

    def consented(self, connection, account_id, state=None):
        """Consent covers the *current* encryption wording.

        A record from another state (plaintext wording before
        encryption was enabled, encrypted wording before a
        rollback) does not carry over; see terms.consent_covers
        for the transition -> on exception. Data-rights routes
        never consult this, so re-consent cannot lock an owner
        out of export/delete.
        """
        if state is None:
            state = self.encryption_state(connection)
        recorded = connection.execute(select(CONSENTS.c.terms_version)
                                      .where(
            CONSENTS.c.account_id == account_id)).scalars()
        return any(consent_covers(version, state)
                   for version in recorded)

    def record_consent(self, connection, account_id):
        state = self.encryption_state(connection)
        if self.consented(connection, account_id, state):
            return False
        token = consent_version_token(state)
        # Replace any other-state record for this terms version:
        # only the latest consented wording counts, so flipping
        # encryption back later asks again instead of reviving
        # an old consent. The audit log keeps each consent event
        # (with its state token) as the history.
        connection.execute(delete(CONSENTS).where(
            CONSENTS.c.account_id == account_id,
            CONSENTS.c.terms_version.in_(
                [consent_version_token(state)
                 for state in ENCRYPTION_STATES])))
        connection.execute(insert(CONSENTS).values(
            account_id=account_id, terms_version=token,
            accepted_at=epoch()))
        self.audit(connection, account_id, account_id,
                   "consent_recorded", token)
        return True

    def account(self, connection, identity: Identity):
        return connection.execute(select(ACCOUNTS).where(
            ACCOUNTS.c.subject == identity.subject, ACCOUNTS.c.email == identity.email,
        )).mappings().one_or_none()

    def require(self, connection, identity: Identity, sid: str | None, *, admin: bool = False,
                consent_exempt: bool = False, data_rights: bool = False):
        # data_rights is the narrowest exemption: it additionally
        # tolerates a blocked/inactive account, but only the routes
        # that pass it ever answer. That scope is exactly: profile
        # state (GET /session), logout (DELETE /session), session
        # self-service (list/revoke/revoke-others), BYOK and data
        # key deletion (DELETE /byok, DELETE /data-keys/<provider>),
        # account export (full and
        # portfolio-restore) and account deletion. It is documented
        # for operators in SECURITY.md / the runbook; adding a route
        # here widens what a blocked or unconsented session can do
        # and must update that documentation. Consent recording and
        # every general/admin route still require an active,
        # unblocked account, so a blocked data-rights session cannot
        # consent its way back in, run jobs, or reach any general
        # feature.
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
        # Revocation is effective on every request, not just on the
        # next sign-in. The stored role remains the audit/reconciliation
        # source until start_session records the demotion and revokes the
        # old sessions; meanwhile it cannot grant administrative access.
        effective_admin = (owner["role"] == "admin"
                           and owner["email"] in self.settings.admin_emails)
        if admin and not effective_admin:
            raise Rejected(403, "permission_required")
        if owner["role"] == "admin" and not effective_admin:
            # Read-only routes (including /session) must not advertise
            # an admin capability the server no longer permits. Own-data
            # access remains available until re-login synchronises roles.
            owner = {**owner, "role": "member"}
        if (not consent_exempt and not data_rights
                and not self.consented(connection, owner["id"])):
            raise Rejected(403, "consent_required")
        return owner

    def start_session(self, connection, identity: Identity, code: str | None,
                      consent_version: str | None = None,
                      data_rights: bool = False,
                      device_label: str | None = None) -> str:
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
            # Exact current-state token: a consent echoed from
            # terms fetched before an encryption state flip is
            # refused, so consent always matches seen wording.
            if consent_version != consent_version_token(
                    self.encryption_state(connection)):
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
        # Role follows the operator's admin list (env), not whatever
        # was stored at signup: promotion/demotion takes effect at
        # sign-in and is audited. Demotion also revokes every other
        # live session and cancels its jobs, so a session minted
        # while admin cannot keep acting (the new session below is
        # a plain member session).
        desired_role = ("admin" if identity.email in self.settings.admin_emails
                        else "member")
        if account["role"] != desired_role:
            connection.execute(update(ACCOUNTS).where(
                ACCOUNTS.c.id == account["id"]).values(role=desired_role))
            if desired_role == "member":
                self._revoke_sessions_and_jobs(
                    connection, account["id"], "session_revoked")
            self.audit(connection, None, account["id"], "admin_role_synced",
                       "promoted" if desired_role == "admin" else "demoted")
            account = {**account, "role": desired_role}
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
            # Jobs bound to a cap-revoked session are cancelled like
            # any other revoked session's, not left to run.
            self.cancel_jobs(
                connection, JOBS.c.session_digest.in_(excess),
                "session_revoked")
        sid = secrets.token_urlsafe(32)
        # Assigned inside the serialized write gate, so sequences are
        # strictly increasing in sign-in order.
        sequence = (connection.scalar(select(func.max(SESSIONS.c.created_seq))) or 0) + 1
        connection.execute(insert(SESSIONS).values(
            digest=digest(sid), owner_id=account["id"],
            expires_at=epoch() + SESSION_TTL, revoked=False,
            created_seq=sequence, public_id=new_id(),
            created_at=epoch(),
            device_label=(device_label or None),
            ip_hash=identity.ip_hash))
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
        """Cancel queued jobs; flag running ones. Returns counts."""
        queued = connection.execute(update(JOBS).where(
            condition, JOBS.c.status == "queued").values(
            status="cancelled", reason=reason, finished_at=epoch(),
            cancel_requested=True)).rowcount
        running = connection.execute(update(JOBS).where(
            condition, JOBS.c.status == "running").values(
            cancel_requested=True, reason=reason)).rowcount
        return {"cancelled": queued or 0,
                "cancel_requested": running or 0}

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
        # An override may raise the env-configured default only so
        # far (10x): a typo'd extra zero must not silently become a
        # hundredfold spending ceiling. Raising further means
        # raising the env default itself, deliberately.
        for value, default in (
                (day_micro_usd, self.settings.global_daily_micro_usd),
                (month_micro_usd, self.settings.global_monthly_micro_usd)):
            if value is not None and not 0 <= value <= 10 * default:
                raise Rejected(422, "global_cap_too_large")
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
        stored = self.encode_field(owner_id, "portfolio", data)
        if current is None:
            connection.execute(insert(PORTFOLIOS).values(owner_id=owner_id, revision=revision, data=stored))
        else:
            connection.execute(update(PORTFOLIOS).where(PORTFOLIOS.c.owner_id == owner_id)
                               .values(revision=revision, data=stored))
        return {"revision": revision, "data": data}

    # --- Stage 4 session self-service ------------------------------
    def list_sessions(self, connection, owner_id, current_sid):
        """Own live sessions only; digests never leave the server."""
        rows = connection.execute(select(SESSIONS).where(
            SESSIONS.c.owner_id == owner_id, ~SESSIONS.c.revoked,
            SESSIONS.c.expires_at > epoch()).order_by(
            SESSIONS.c.created_seq.desc())).mappings().all()
        current = digest(current_sid) if current_sid else None
        return [{
            "id": row["public_id"], "current": row["digest"] == current,
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "device_label": row["device_label"] or "알 수 없는 기기",
            # Short prefix of the gateway IP HMAC: enough for the
            # owner to tell networks apart, not an address.
            "network": (row["ip_hash"][:8] if row["ip_hash"] else None),
        } for row in rows if row["public_id"]]

    def revoke_own_session(self, connection, owner_id, public_id,
                           current_sid):
        """Revoke one of the owner's sessions (404 for anyone else's)."""
        row = connection.execute(select(SESSIONS).where(
            SESSIONS.c.public_id == public_id,
            SESSIONS.c.owner_id == owner_id, ~SESSIONS.c.revoked)
        ).mappings().one_or_none()
        if row is None:
            raise Rejected(404, "not_found")
        connection.execute(update(SESSIONS).where(
            SESSIONS.c.digest == row["digest"]).values(revoked=True))
        self.cancel_jobs(connection,
                         JOBS.c.session_digest == row["digest"],
                         "session_revoked")
        is_current = bool(current_sid) and row["digest"] == digest(current_sid)
        self.audit(connection, owner_id, owner_id, "session_revoked",
                   "current" if is_current else "self")
        return is_current

    def revoke_other_sessions(self, connection, owner_id, current_sid):
        """Revoke every own session except the current one."""
        current = digest(current_sid) if current_sid else ""
        rows = connection.execute(select(SESSIONS.c.digest).where(
            SESSIONS.c.owner_id == owner_id, ~SESSIONS.c.revoked,
            SESSIONS.c.expires_at > epoch(),
            SESSIONS.c.digest != current)).scalars().all()
        for session_digest in rows:
            connection.execute(update(SESSIONS).where(
                SESSIONS.c.digest == session_digest).values(revoked=True))
            self.cancel_jobs(connection,
                             JOBS.c.session_digest == session_digest,
                             "session_revoked")
        self.audit(connection, owner_id, owner_id,
                   "sessions_revoked_others", "others")
        return len(rows)

    # --- Stage 4 BYOK keys -----------------------------------------
    def byok_status(self, connection, owner_id):
        row = connection.execute(select(BYOK_KEYS).where(
            BYOK_KEYS.c.owner_id == owner_id)).mappings().one_or_none()
        if row is None:
            return None
        return {"provider": row["provider"],
                "fingerprint": row["fingerprint"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"]}

    def set_byok_key(self, connection, owner_id, provider, api_key):
        if not self.keyring.enabled:
            raise Rejected(503, "data_unavailable")
        from hashlib import pbkdf2_hmac as _pbkdf2
        existing = self.byok_status(connection, owner_id)
        values = {
            "provider": provider,
            "ciphertext": self.keyring.encrypt_text(
                owner_id, "byok_key", api_key),
            # Owner-salted fingerprint: the same key registered by
            # two accounts shows different fingerprints, and the
            # stored value is not a bare hash of the key that a
            # leaked row could be rainbow-checked against alone.
            # (Rows written before this keep their old fingerprint
            # until the key is re-registered.)
            # PBKDF2, not a bare fast hash: a leaked fingerprint
            # row must not be cheap to dictionary-check.
            "fingerprint": _pbkdf2(
                "sha256", api_key.encode(),
                f"byok:{owner_id}".encode(), 100_000).hex()[:8],
            "updated_at": epoch(),
        }
        if existing is None:
            connection.execute(insert(BYOK_KEYS).values(
                owner_id=owner_id, created_at=epoch(), **values))
        else:
            connection.execute(update(BYOK_KEYS).where(
                BYOK_KEYS.c.owner_id == owner_id).values(**values))
        self.audit(connection, owner_id, owner_id, "byok_key_set",
                   "replaced" if existing else "set")
        return self.byok_status(connection, owner_id)

    def delete_byok_key(self, connection, owner_id):
        removed = connection.execute(delete(BYOK_KEYS).where(
            BYOK_KEYS.c.owner_id == owner_id)).rowcount
        # Queued BYOK jobs must not survive deletion (a later
        # re-registered key would otherwise resurrect work the
        # owner believed stopped, billed to the new key); running
        # jobs get a cancel request. Runs even when no key row
        # existed, to clear orphaned queued BYOK rows.
        self.cancel_jobs(
            connection,
            (JOBS.c.owner_id == owner_id) & (JOBS.c.funding == "byok"),
            "byok_key_deleted")
        if removed:
            self.audit(connection, owner_id, owner_id,
                       "byok_key_deleted", "deleted")
        return bool(removed)

    def byok_key(self, connection, owner_id):
        """Plaintext key for one funded job, or None. Memory only."""
        from .crypto import DecryptionError
        row = connection.execute(select(BYOK_KEYS.c.ciphertext).where(
            BYOK_KEYS.c.owner_id == owner_id)).scalar_one_or_none()
        if row is None:
            return None
        try:
            return self.keyring.decrypt_text(owner_id, "byok_key", row)
        except DecryptionError:
            raise Rejected(503, "data_unavailable") from None

    # --- Data BYOK keys (FRED/OpenDART) ----------------------------
    def data_key_statuses(self, connection, owner_id):
        """{provider: status|None}; status never carries the key."""
        rows = {row["provider"]: row for row in connection.execute(
            select(DATA_KEYS).where(
                DATA_KEYS.c.owner_id == owner_id)).mappings()}
        return {provider: (
            {"provider": provider,
             "fingerprint": rows[provider]["fingerprint"],
             "created_at": rows[provider]["created_at"],
             "updated_at": rows[provider]["updated_at"]}
            if provider in rows else None)
            for provider in DATA_PROVIDERS}

    def set_data_key(self, connection, owner_id, provider, api_key):
        if provider not in DATA_PROVIDERS:
            raise Rejected(422, "invalid_input")
        if not self.keyring.enabled:
            # Same policy as model BYOK: no encryption, no storage.
            raise Rejected(503, "data_unavailable")
        from hashlib import pbkdf2_hmac as _pbkdf2
        existing = self.data_key_statuses(
            connection, owner_id)[provider]
        values = {
            "ciphertext": self.keyring.encrypt_text(
                owner_id, "data_key:" + provider, api_key),
            # Owner+provider-salted fingerprint, as for BYOK: the
            # same key registered by two accounts (or for both
            # providers) shows different fingerprints, and the
            # stored value is not a bare hash of the key.
            "fingerprint": _pbkdf2(
                "sha256", api_key.encode(),
                f"data_key:{owner_id}:{provider}".encode(),
                100_000).hex()[:8],
            "updated_at": epoch(),
        }
        if existing is None:
            connection.execute(insert(DATA_KEYS).values(
                owner_id=owner_id, provider=provider,
                created_at=epoch(), **values))
        else:
            connection.execute(update(DATA_KEYS).where(
                DATA_KEYS.c.owner_id == owner_id,
                DATA_KEYS.c.provider == provider).values(**values))
        self.audit(connection, owner_id, owner_id, "data_key_set",
                   provider + (":replaced" if existing else ":set"))
        return self.data_key_statuses(connection, owner_id)[provider]

    def delete_data_key(self, connection, owner_id, provider):
        if provider not in DATA_PROVIDERS:
            raise Rejected(422, "invalid_input")
        removed = connection.execute(delete(DATA_KEYS).where(
            DATA_KEYS.c.owner_id == owner_id,
            DATA_KEYS.c.provider == provider)).rowcount
        # No job cancellation: data keys are read at collection
        # time, so a queued deep job simply collects without the
        # deleted key (operator path or an honest partial). There
        # is no billing lane to stop, unlike model BYOK.
        if removed:
            self.audit(connection, owner_id, owner_id,
                       "data_key_deleted", provider)
        return bool(removed)

    def data_key(self, connection, owner_id, provider):
        """Plaintext key for one collection, or None. Memory only."""
        from .crypto import DecryptionError
        row = connection.execute(select(DATA_KEYS.c.ciphertext).where(
            DATA_KEYS.c.owner_id == owner_id,
            DATA_KEYS.c.provider == provider)).scalar_one_or_none()
        if row is None:
            return None
        try:
            return self.keyring.decrypt_text(
                owner_id, "data_key:" + provider, row)
        except DecryptionError:
            raise Rejected(503, "data_unavailable") from None

    # --- Stage 4 encryption migration / rollback -------------------
    _ENCRYPTED_FIELDS = (("portfolios", "data", "portfolio"),
                         ("reports", "snapshot", "snapshot"),
                         ("reports", "basic", "basic"),
                         ("reports", "summary", "summary"),
                         ("reports", "deep", "deep"))

    def _field_rows(self, connection):
        tables = {"portfolios": PORTFOLIOS, "reports": REPORTS}
        for table_name, column, field in self._ENCRYPTED_FIELDS:
            table = tables[table_name]
            key = table.c.owner_id if table_name == "portfolios" \
                else table.c.id
            for row in connection.execute(select(
                    key.label("row_key"), table.c.owner_id,
                    table.c[column].label("value"))).mappings():
                yield table, key, column, field, row

    def encryption_inventory(self, connection):
        """Counts only: plaintext vs per-key encrypted fields.

        BYOK and data key rows are included (top-level totals and
        byok_keys/data_keys breakdowns): a plaintext key row -- which the
        write path never produces -- would count as plaintext
        here instead of hiding outside the inventory. Shape is
        validated (crypto.Keyring.classify), not just sniffed:
        a wrapper naming a key this process does not hold counts
        as unknown_key and a malformed wrapper (bad nonce,
        truncated/non-canonical ciphertext) as invalid, never as
        encrypted. Both feed the admin alert, so undecryptable
        rows surface instead of hiding behind a key-id count.
        """
        counts = {"plaintext": 0, "encrypted": {}, "null": 0,
                  "unknown_key": 0, "invalid": 0,
                  "byok_keys": {"total": 0, "plaintext": 0,
                                "encrypted": {}, "unknown_key": 0,
                                "invalid": 0},
                  "data_keys": {"total": 0, "plaintext": 0,
                                "encrypted": {}, "unknown_key": 0,
                                "invalid": 0}}

        def tally(value, bucket=None):
            if value is None:
                counts["null"] += 1
                return
            status, key_id = self.keyring.classify(value)
            if status == "encrypted":
                counts["encrypted"][key_id] = \
                    counts["encrypted"].get(key_id, 0) + 1
                if bucket is not None:
                    bucket["encrypted"][key_id] = \
                        bucket["encrypted"].get(key_id, 0) + 1
            else:
                counts[status] += 1
                if bucket is not None:
                    bucket[status] += 1

        for _, _, _, _, row in self._field_rows(connection):
            tally(row["value"])
        for row in connection.execute(select(BYOK_KEYS)).mappings():
            counts["byok_keys"]["total"] += 1
            tally(row["ciphertext"], counts["byok_keys"])
        for row in connection.execute(select(DATA_KEYS)).mappings():
            counts["data_keys"]["total"] += 1
            tally(row["ciphertext"], counts["data_keys"])
        return counts

    def reencrypt_all(self, connection):
        """Convert plaintext/retired-key fields to the active key.

        Idempotent and resumable: rows already on the active key
        with row-bound AAD are skipped, so an interrupted run is
        finished by running it again. Report fields written
        before row binding (owner+field AAD) are rewritten
        row-bound even on the active key. Decryption failure
        aborts the transaction, so a missing retired key can
        never half-convert the database.
        """
        if not self.keyring.enabled:
            raise Rejected(503, "data_unavailable")
        converted = 0
        for table, key, column, field, row in list(
                self._field_rows(connection)):
            row_id = row["row_key"] if table is REPORTS else None
            if not self.keyring.needs_reencrypt(row["value"]):
                if not row_id or row["value"] is None:
                    continue
                try:
                    self.keyring.decrypt_json(
                        row["owner_id"],
                        self._aad_field(field, row_id), row["value"])
                    continue  # already row-bound on the active key
                except Exception:
                    pass  # legacy AAD: rewrite below
            plain = self.decode_field(row["owner_id"], field,
                                      row["value"], row_id=row_id)
            connection.execute(update(table).where(
                key == row["row_key"]).values(
                {column: self.encode_field(row["owner_id"], field,
                                           plain, row_id=row_id)}))
            converted += 1
        # Data key ciphertexts rotate with the same keyring.
        for row in connection.execute(select(DATA_KEYS)).mappings().all():
            if self.keyring.key_id_of(row["ciphertext"]) == \
                    self.keyring.active_id:
                continue
            plain = self.data_key(
                connection, row["owner_id"], row["provider"])
            connection.execute(update(DATA_KEYS).where(
                DATA_KEYS.c.owner_id == row["owner_id"],
                DATA_KEYS.c.provider == row["provider"]).values(
                ciphertext=self.keyring.encrypt_text(
                    row["owner_id"],
                    "data_key:" + row["provider"], plain),
                updated_at=epoch()))
            converted += 1
        # BYOK ciphertexts rotate with the same keyring.
        for row in connection.execute(select(BYOK_KEYS)).mappings().all():
            if self.keyring.key_id_of(row["ciphertext"]) == \
                    self.keyring.active_id:
                continue
            plain = self.byok_key(connection, row["owner_id"])
            connection.execute(update(BYOK_KEYS).where(
                BYOK_KEYS.c.owner_id == row["owner_id"]).values(
                ciphertext=self.keyring.encrypt_text(
                    row["owner_id"], "byok_key", plain),
                updated_at=epoch()))
            converted += 1
        return converted

    def decrypt_all(self, connection):
        """Rollback: return content fields to plaintext.

        BYOK and data keys are deleted, never decrypted to
        plaintext rows: rolling back encryption must not leave
        user keys in clear.
        The operator command requires an explicit confirmation
        flag; see the runbook before using this.
        """
        converted = 0
        for table, key, column, field, row in list(
                self._field_rows(connection)):
            if not self.keyring.key_id_of(row["value"]):
                continue
            plain = self.decode_field(
                row["owner_id"], field, row["value"],
                row_id=row["row_key"] if table is REPORTS else None)
            connection.execute(update(table).where(
                key == row["row_key"]).values({column: plain}))
            converted += 1
        removed = connection.execute(delete(BYOK_KEYS)).rowcount
        data_removed = connection.execute(delete(DATA_KEYS)).rowcount
        return {"decrypted": converted, "byok_keys_deleted": removed,
                "data_keys_deleted": data_removed}

    def worker_heartbeat(self, connection):
        connection.execute(update(CONTROL).where(CONTROL.c.id == 1)
                           .values(worker_last_seen_at=epoch()))

    @staticmethod
    def owned(connection, table, owner_id, resource_id):
        row = connection.execute(select(table).where(table.c.id == resource_id,
                                                      table.c.owner_id == owner_id)).mappings().one_or_none()
        if row is None:
            raise Rejected(404, "not_found")
        return row
