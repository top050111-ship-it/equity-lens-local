"""Durable account and report records. All application transactions share a write gate."""
from __future__ import annotations

from contextlib import contextmanager
import secrets
import time
from uuid import uuid4

from sqlalchemy import (
    JSON, BigInteger, Boolean, Column, ForeignKey, Index, Integer, MetaData, String,
    Table, UniqueConstraint, create_engine, delete, event, insert, select, text, update,
)

from .identity import Identity, digest
from .settings import INVITE_TTL, SESSION_TTL, Settings

metadata = MetaData()
CONTROL = Table("service_control", metadata,
    Column("id", Integer, primary_key=True), Column("revision", Integer, nullable=False),
    Column("ai_enabled", Boolean, nullable=False))
PUBLIC_RATE = Table("public_rate", metadata,
    Column("provider", String(24), primary_key=True), Column("next_ms", BigInteger, nullable=False))
ACCOUNTS = Table("accounts", metadata,
    Column("id", String(36), primary_key=True), Column("subject", String(180), unique=True, nullable=False),
    Column("email", String(254), unique=True, nullable=False), Column("role", String(12), nullable=False),
    Column("active", Boolean, nullable=False), Column("deep_allowed", Boolean, nullable=False))
INVITES = Table("invites", metadata,
    Column("id", String(36), primary_key=True), Column("token_digest", String(64), unique=True, nullable=False),
    Column("email", String(254), nullable=False, index=True), Column("expires_at", BigInteger, nullable=False),
    Column("revoked", Boolean, nullable=False), Column("accepted_by", String(36)))
SESSIONS = Table("sessions", metadata,
    Column("digest", String(64), primary_key=True),
    Column("owner_id", ForeignKey("accounts.id", ondelete="CASCADE"), index=True, nullable=False),
    Column("expires_at", BigInteger, nullable=False, index=True), Column("revoked", Boolean, nullable=False))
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
    Column("spent", BigInteger, nullable=False), Column("uncertain", Boolean, nullable=False))
Index("ix_reports_owner_created", REPORTS.c.owner_id, REPORTS.c.created_at)


class Rejected(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status, self.code = status, code


def new_id() -> str:
    return str(uuid4())


def epoch() -> int:
    return int(time.time())


class Store:
    def __init__(self, settings: Settings):
        self.settings = settings
        sqlite = settings.database_url.startswith("sqlite")
        self.engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True,
                                    connect_args={"timeout": 20} if sqlite else {})
        if sqlite:
            @event.listens_for(self.engine, "connect")
            def setup(connection, _):
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA busy_timeout=20000")

    def initialize(self):
        """Initialize an empty schema as a deployment step, outside API requests."""
        with self.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text("SELECT pg_advisory_xact_lock(570811604)"))
            metadata.create_all(connection)
            connection.execute(text(
                "INSERT INTO service_control (id, revision, ai_enabled) VALUES (1, 1, false) "
                "ON CONFLICT (id) DO NOTHING"
            ))
        self.ready()

    def ready(self):
        with self.engine.connect() as connection:
            if connection.scalar(select(CONTROL.c.revision).where(CONTROL.c.id == 1)) != 1:
                raise RuntimeError("unsupported hosted schema version")

    @contextmanager
    def transaction(self):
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

    def account(self, connection, identity: Identity):
        return connection.execute(select(ACCOUNTS).where(
            ACCOUNTS.c.subject == identity.subject, ACCOUNTS.c.email == identity.email,
        )).mappings().one_or_none()

    def require(self, connection, identity: Identity, sid: str | None, *, admin: bool = False):
        if not sid or len(sid) != 43:
            raise Rejected(401, "session_required")
        owner = connection.execute(
            select(ACCOUNTS).join(SESSIONS, SESSIONS.c.owner_id == ACCOUNTS.c.id).where(
                ACCOUNTS.c.subject == identity.subject, ACCOUNTS.c.email == identity.email,
                ACCOUNTS.c.active, SESSIONS.c.digest == digest(sid), ~SESSIONS.c.revoked,
                SESSIONS.c.expires_at > epoch())
        ).mappings().one_or_none()
        if owner is None:
            raise Rejected(401, "session_required")
        if admin and owner["role"] != "admin":
            raise Rejected(403, "permission_required")
        return owner

    def start_session(self, connection, identity: Identity, code: str | None) -> str:
        account = self.account(connection, identity)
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
                           active=True, deep_allowed=False)
            connection.execute(insert(ACCOUNTS).values(**account))
        if not account["active"]:
            raise Rejected(403, "permission_required")
        if invite:
            connection.execute(update(INVITES).where(INVITES.c.id == invite["id"]).values(accepted_by=account["id"]))
        sid = secrets.token_urlsafe(32)
        connection.execute(insert(SESSIONS).values(digest=digest(sid), owner_id=account["id"],
                                                    expires_at=epoch() + SESSION_TTL, revoked=False))
        return sid

    def create_invite(self, connection, address: str):
        # One pending code per address. Replacement atomically invalidates the old code.
        connection.execute(update(INVITES).where(
            INVITES.c.email == address, INVITES.c.accepted_by.is_(None)
        ).values(revoked=True))
        token, invite_id = secrets.token_urlsafe(32), new_id()
        expires = epoch() + INVITE_TTL
        connection.execute(insert(INVITES).values(id=invite_id, token_digest=digest(token), email=address,
                                                  expires_at=expires, revoked=False))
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

    def revoke_member(self, connection, owner_id: str):
        if not connection.execute(update(ACCOUNTS).where(
            ACCOUNTS.c.id == owner_id, ACCOUNTS.c.role == "member"
        ).values(active=False, deep_allowed=False)).rowcount:
            raise Rejected(404, "not_found")
        connection.execute(update(SESSIONS).where(SESSIONS.c.owner_id == owner_id).values(revoked=True))
        self.cancel_jobs(connection, JOBS.c.owner_id == owner_id, "membership_revoked")

    def revoke_invite(self, connection, invite_id: str):
        invitation = connection.execute(select(INVITES).where(INVITES.c.id == invite_id)).mappings().one_or_none()
        if invitation is None:
            raise Rejected(404, "not_found")
        connection.execute(update(INVITES).where(INVITES.c.id == invite_id).values(revoked=True))
        if invitation["accepted_by"]:
            self.revoke_member(connection, invitation["accepted_by"])

    def delete_account(self, connection, owner):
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
