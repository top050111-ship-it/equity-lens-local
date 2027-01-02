"""Hosted API. Every private route validates a Sites assertion and an app session."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from typing import Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import jwt
from pydantic import Field
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError

from portfolio_scenarios import rolling_scenario
from research_render import render_deep_report
from .identity import Identity, digest, verify_any
from .observability import AlertDispatcher, evaluate_alerts, log_event
from .jobs import Queue, periods, show_job, usage_in
from .market import market_for
from .portfolio import Portfolio, StrictModel, basic_report, render_report
from .settings import DEEP_SYMBOLS, POLICIES, SESSION_TTL, Settings, email_address
from .store import (ACCOUNTS, AUDIT_LOG, BYOK_KEYS, CONTROL, INVITES, JOBS,
                    PORTFOLIOS, REPORTS, SESSIONS, USAGE, AttemptLimiter,
                    Rejected, SlidingWindowLimiter, Store, epoch, new_id)
from .terms import (BACKUP_RETENTION_DAYS, consent_version,
                    terms_payload)

PREFIX = "/api/hosted"
MAX_BODY = 65_536
MAX_REPORTS = 100
# Import ceiling for an account-export file, mirrored in
# frontend/src/hosted/portfolio-input.ts (ACCOUNT_EXPORT_MAX_BYTES).
# A full export past this size cannot be re-imported, so the export
# says so (export_meta + response headers) and the portfolio-only
# restore file below stays importable at any report count.
ACCOUNT_EXPORT_IMPORT_LIMIT_BYTES = 12_000_000


class LimitedBody:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in {"GET", "HEAD", "OPTIONS"}:
            return await self.app(scope, receive, send)
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_BODY:
                return await JSONResponse({"error": "request_too_large"}, 413,
                                          headers={"Cache-Control": "no-store"})(scope, receive, send)
            body.extend(chunk)
            if not message.get("more_body"):
                break
        pending = True

        async def replay():
            nonlocal pending
            if pending:
                pending = False
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        return await self.app(scope, replay, send)


class SessionInput(StrictModel):
    code: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{43}$")
    consent_version: str | None = Field(default=None, max_length=40)
    # Existing account, expired session, declined re-consent, or a
    # blocked account: open a session that can only exercise data
    # rights (export/delete/logout). Never joins or consumes an
    # invite, and never restores general access.
    data_rights: bool = Field(default=False, strict=True)


class ConsentInput(StrictModel):
    version: str = Field(max_length=40)


class ExportConfirm(StrictModel):
    # Explicit confirmation step before any export leaves the server.
    confirm: Literal[True]


class InviteInput(StrictModel):
    email: str = Field(max_length=254)


class SavePortfolio(StrictModel):
    expected_revision: UUID | None
    data: Portfolio


class CreateReport(StrictModel):
    revision: UUID


class StartJob(StrictModel):
    kind: Literal["summary", "deep"]
    report_id: UUID
    intent: UUID
    # Stage 4 BYOK: "byok" funds the job with the owner's own key
    # and ledger bucket. Default stays operator-funded.
    funding: Literal["operator", "byok"] = "operator"


class ByokInput(StrictModel):
    # Provider API key, write-only: accepted over the authenticated
    # session, encrypted at rest, never returned by any endpoint.
    api_key: str = Field(min_length=20, max_length=512,
                         pattern=r"^[A-Za-z0-9_\-\.]+$")


class DataKeyInput(StrictModel):
    # FRED/OpenDART key, write-only under the same contract as
    # ByokInput. Length bounds cover both providers' issued keys
    # (FRED 32 chars, OpenDART 40) without pinning either format.
    api_key: str = Field(min_length=16, max_length=128,
                         pattern=r"^[A-Za-z0-9_\-]+$")


class RevokeOthers(StrictModel):
    confirm: Literal[True]


class Toggle(StrictModel):
    enabled: bool = Field(strict=True)
    reason_code: Literal["unspecified", "suspected_sharing", "cost_control",
                         "security", "policy_violation", "owner_request"] | None = None


# Admin action reasons are allowlisted codes only (mirrors
# store.REASON_CODES): free-text reasons never reach the audit log.
ReasonCode = Literal["unspecified", "suspected_sharing", "cost_control",
                     "security", "policy_violation", "owner_request"]


class AdminAction(StrictModel):
    reason_code: ReasonCode | None = None


class BulkPreview(StrictModel):
    action: Literal["force_logout", "block"]


class BulkAction(StrictModel):
    action: Literal["force_logout", "block"]
    confirm: Literal[True]
    reason_code: ReasonCode | None = None
    # Accepted for client bookkeeping but deliberately ignored: the
    # server recomputes targets at execution time, so a trusted-list
    # change after preview always wins over a stale preview list.
    expected_target_ids: list[UUID] | None = Field(default=None, max_length=500)


class LineageAction(StrictModel):
    action: Literal["force_logout", "block"]
    confirm: Literal[True]
    reason_code: ReasonCode | None = None


class QuotaInput(StrictModel):
    # NULL = settings default (tokens: unlimited), 0 = no allowance.
    quota_day_jobs: int | None = Field(default=None, ge=0, le=10_000, strict=True)
    quota_month_jobs: int | None = Field(default=None, ge=0, le=100_000, strict=True)
    quota_day_tokens: int | None = Field(default=None, ge=0, le=100_000_000, strict=True)
    quota_month_tokens: int | None = Field(default=None, ge=0, le=1_000_000_000, strict=True)
    quota_day_micro_usd: int | None = Field(default=None, ge=0, le=1_000_000_000, strict=True)
    quota_month_micro_usd: int | None = Field(default=None, ge=0, le=10_000_000_000, strict=True)
    reason_code: ReasonCode | None = None


class GlobalCapsInput(StrictModel):
    # Outer bound only (10x the largest env default settings accept);
    # Store.set_global_caps enforces 10x the actual env default.
    day_micro_usd: int | None = Field(default=None, ge=0, le=1_000_000_000, strict=True)
    month_micro_usd: int | None = Field(default=None, ge=0, le=1_000_000_000, strict=True)
    reason_code: ReasonCode | None = None


def public_report(row):
    packet = {key: row[key] for key in ("id", "revision", "created_at", "snapshot", "basic", "summary", "deep")}
    basic = packet["basic"]
    if (scenario := rolling_scenario(basic.get("scenario"))) is not None:
        packet["basic"] = {**basic, "scenario": scenario}
    deep = packet["deep"]
    if isinstance(deep, dict) and isinstance(deep.get("report"), dict):
        original = deep["report"].get("portfolio_scenarios")
        scenario = rolling_scenario(original)
        if scenario is not None and scenario is not original:
            report = {**deep["report"], "portfolio_scenarios": scenario}
            packet["deep"] = {**deep, "report": report}
            try:
                packet["deep"]["markdown"] = render_deep_report(report, packet["snapshot"])
            except (KeyError, TypeError, ValueError):
                pass  # Older snapshots can lack fields needed to regenerate Markdown.
    return packet


def device_label(user_agent: str | None) -> str:
    """Coarse browser/OS family for the session list.

    Only the family names are stored, never the raw User-Agent
    string (a fingerprinting vector the owner does not need).
    """
    agent = (user_agent or "")[:512]
    browser = ("Edge" if "Edg/" in agent else "Chrome" if "Chrome/" in agent
               else "Firefox" if "Firefox/" in agent
               else "Safari" if "Safari/" in agent else "브라우저")
    system = ("iPhone" if "iPhone" in agent else "iPad" if "iPad" in agent
              else "Android" if "Android" in agent
              else "macOS" if "Mac OS" in agent or "Macintosh" in agent
              else "Windows" if "Windows" in agent
              else "Linux" if "Linux" in agent else "기기")
    return f"{browser} · {system}"


def attachment(filename, value, media_type="application/json", headers=None):
    content = json.dumps(value, ensure_ascii=False, allow_nan=False) if media_type == "application/json" else value
    return Response(content, media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             **(headers or {})})


def _export_payload(payload):
    """Stamp size/restorability honestly; return (payload, headers).

    The full export is never truncated -- it is the owner's data
    copy. But past the import ceiling it cannot be re-imported, so
    that fact travels inside the file (export_meta) and in response
    headers the UI can warn from, instead of being discovered at
    restore time. The portfolio-only restore file is the round-trip
    guarantee at any report count.
    """
    payload["export_meta"] = {
        "bytes": 0,
        "import_limit_bytes": ACCOUNT_EXPORT_IMPORT_LIMIT_BYTES,
        "restorable": True,
        "warning": None,
    }
    size = len(json.dumps(payload, ensure_ascii=False,
                          allow_nan=False).encode("utf-8"))
    # Writing the real byte count can change the digit length; one
    # more pass settles it (the count is then exact or off by the
    # digit-width difference, never understated past the limit check
    # below, which uses the final serialization).
    payload["export_meta"]["bytes"] = size
    size = len(json.dumps(payload, ensure_ascii=False,
                          allow_nan=False).encode("utf-8"))
    payload["export_meta"]["bytes"] = size
    restorable = size <= ACCOUNT_EXPORT_IMPORT_LIMIT_BYTES
    payload["export_meta"]["restorable"] = restorable
    if not restorable:
        payload["export_meta"]["warning"] = (
            "이 파일은 가져오기 상한(12MB)을 넘어 그대로 다시 가져올 수 "
            "없습니다. 포트폴리오 복원에는 '포트폴리오 복원 파일'을 "
            "따로 내려받으세요. 보고서 원본은 이 파일에 그대로 들어 "
            "있습니다.")
        size = len(json.dumps(payload, ensure_ascii=False,
                              allow_nan=False).encode("utf-8"))
        payload["export_meta"]["bytes"] = size
    return payload, {"X-Export-Bytes": str(size),
                     "X-Export-Restorable": "true" if restorable else "false"}


# Export / basic-report caps (per hour): account key first, IP-hash key
# second. Generous for a person, tight enough to stop bulk scraping.
EXPORT_LIMITS = (10, 30)
REPORT_LIMITS = (30, 60)
RATE_WINDOW = 3600


def create_app(settings: Settings | None = None, store: Store | None = None,
               attempt_limiter: AttemptLimiter | None = None,
               rate_limiter: SlidingWindowLimiter | None = None,
               oidc_fetcher=None, alert_transport=None):
    config = settings or (store.settings if store is not None
                          else Settings.from_env())
    # Directly constructed Settings must not bypass the stage 3/4
    # gate consistency checks that from_env enforces.
    config.validate_gates()
    if store is not None and store.settings != config:
        # One Settings object governs a process. A store built
        # from different settings would silently diverge: terms
        # and gates read config while writes encrypt (or not)
        # under the store's keyring, quotas and admin emails.
        # Redeploying with new settings means a new Store over
        # the same database, never a mismatched pair. (Directly
        # constructed production+mock etc. stays a from_env-only
        # exclusion, as validate_gates documents.)
        raise ValueError("store settings do not match app settings")
    storage = store or Store(config)
    if config.encryption_configured:
        try:
            with storage.transaction(read_only=True) as db:
                inventory = storage.encryption_inventory(db)
        except Exception:
            inventory = {}  # schema not ready yet; terms/admin
            # still surface the transition once it is.
        if inventory.get("plaintext"):
            log_event("encryption_plaintext_remaining", "warning",
                      count=inventory["plaintext"])
        undecryptable = (inventory.get("invalid", 0)
                         + inventory.get("unknown_key", 0))
        if undecryptable:
            log_event("encryption_invalid_rows", "error",
                      count=undecryptable)
    limiter = attempt_limiter or AttemptLimiter(config.attempt_delay_cap_seconds)
    rate = rate_limiter or SlidingWindowLimiter()
    queue = Queue(storage, config)
    market = market_for(config, storage)
    # Alert dispatch is off unless a webhook is configured; the
    # transport is injectable so tests never leave the process.
    alerts = AlertDispatcher(config.alert_webhook_url,
                             transport=alert_transport)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(LimitedBody)
    app.state.storage = storage
    app.state.attempt_limiter = limiter

    @app.middleware("http")
    async def boundary(request, call_next):
        origin = request.headers.get("origin")
        allowed_origins = {config.issuer}
        if config.oidc_configured and config.oidc_origin:
            allowed_origins.add(config.oidc_origin)
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin not in allowed_origins:
            response = JSONResponse({"error": "origin_denied"}, 403)
        else:
            try:
                response = await call_next(request)
            except SQLAlchemyError:
                response = JSONResponse({"error": "service_unavailable"}, 503)
        if response.status_code >= 500:
            # Structured, allowlisted fields only (no path ids,
            # emails or bodies): see hosted.observability.
            log_event("http_error", "error",
                      http_status=response.status_code,
                      reason=request.method)
        response.headers.update({"Cache-Control": "no-store, private", "Referrer-Policy": "no-referrer",
                                 "X-Content-Type-Options": "nosniff"})
        return response

    @app.exception_handler(Rejected)
    async def rejected(_, exc):
        # Retry-After carries the limiter's actual wait (rounded up
        # to whole seconds), not a fixed guess. A 429 without a
        # known wait (queue full) omits the header instead of
        # inventing one.
        headers = ({"Retry-After": str(max(1, math.ceil(exc.retry_after)))}
                   if exc.status == 429 and exc.retry_after else None)
        return JSONResponse({"error": exc.code}, exc.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(_, exc):
        issues = [{"field": ".".join(str(part) for part in issue["loc"]), "type": issue["type"]}
                  for issue in exc.errors()[:10]]
        return JSONResponse({"error": "invalid_input", "issues": issues}, 422)

    def identity(request: Request) -> Identity:
        try:
            if request.url.query:
                raise ValueError("query strings are not supported")
            return verify_any(request.headers.get("authorization"),
                              request.method, request.url.path, config,
                              oidc_fetcher=oidc_fetcher)
        except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError):
            raise Rejected(401, "sign_in_required") from None

    def cookie(request: Request):
        return request.cookies.get(config.cookie_name)

    def owner(connection, request, principal, *, admin=False, consent_exempt=False,
              data_rights=False):
        return storage.require(connection, principal, cookie(request), admin=admin,
                               consent_exempt=consent_exempt, data_rights=data_rights)

    def attempt_keys(kind, principal):
        keys = [(kind, principal.email)]
        if principal.ip_hash:
            keys.append((kind + "-ip", principal.ip_hash))
        return keys

    def rate_check(kind, principal, account_id, limits):
        keys = [((kind, account_id), limits[0], RATE_WINDOW)]
        if principal.ip_hash:
            keys.append(((kind + "-ip", principal.ip_hash), limits[1], RATE_WINDOW))
        retry = rate.check(keys)
        if retry > 0:
            raise Rejected(429, "rate_limited", retry_after=retry)

    @app.get("/health")
    def health():
        storage.ready()
        return {"ok": True}

    @app.get(PREFIX + "/terms")
    def terms(principal: Identity = Depends(identity)):
        # Any platform identity may read the terms (invitees must
        # consent before joining), so the payload carries the
        # state wording and its consent token but no global
        # plaintext-row count -- that is admin inventory detail.
        if config.encryption_configured:
            with storage.transaction(read_only=True) as db:
                state = storage.encryption_state(db)
        else:
            state = "off"
        return terms_payload(config.encryption_configured, state=state)

    @app.post(PREFIX + "/consent", status_code=204)
    def consent(body: ConsentInput, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            member = owner(db, request, principal, consent_exempt=True)
            if body.version != consent_version(
                    storage.encryption_state(db)):
                raise Rejected(403, "consent_required")
            storage.record_consent(db, member["id"])

    @app.get(PREFIX + "/session")
    def profile(request: Request, principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            # terms_version is the current encryption state's
            # consent token: after a state flip an existing
            # account lands on the consent screen (or the login
            # gate's consent_required) instead of authenticated.
            enc_state = storage.encryption_state(db)
            token = consent_version(enc_state)
            member = storage.account(db, principal)
            try:
                member = owner(db, request, principal, data_rights=True)
            except Rejected:
                state = "login" if member or principal.email in config.admin_emails else "invitation"
                return {"state": state, "terms_version": token,
                        # Lets the gate offer the data-rights entry
                        # only when an account (and its data) exists,
                        # including a blocked account: general sign-in
                        # stays refused, export/delete stay reachable.
                        "account_exists": member is not None,
                        "blocked": member is not None and (
                            not member["active"] or member["blocked"]),
                        "consent_required": member is None
                        or not storage.consented(db, member["id"], enc_state)}
            if not member["active"] or member["blocked"]:
                # Data-rights-only session on a blocked account: the
                # gate renders export/delete/logout and nothing else,
                # whatever the consent state.
                return {"state": "data_rights", "terms_version": token,
                        "email": member["email"], "account_id": member["id"],
                        "backup_retention_days": BACKUP_RETENTION_DAYS}
            if not storage.consented(db, member["id"], enc_state):
                # The consent screen also carries export/delete/
                # logout, so it needs the same identifiers the
                # account tab uses (own account id, backup notice).
                return {"state": "consent", "terms_version": token,
                        "email": member["email"], "account_id": member["id"],
                        "backup_retention_days": BACKUP_RETENTION_DAYS}
            allowance = queue.allowance(db, member["id"])
            byok_allowance = queue.allowance(db, member["id"], "byok")
            return {"state": "authenticated", "account_id": member["id"], "role": member["role"],
                    "email": member["email"], "synthetic": market.synthetic, "deep_allowed": member["deep_allowed"],
                    "terms_version": token, "backup_retention_days": BACKUP_RETENTION_DAYS,
                    # ai_enabled: any funding lane open. In a
                    # BYOK-only deployment operator_ai_enabled is
                    # False and only the BYOK lane can start.
                    "ai_enabled": allowance["enabled"]
                    or byok_allowance["enabled"],
                    "operator_ai_enabled": allowance["enabled"],
                    "byok_ai_enabled": byok_allowance["enabled"],
                    "byok_enabled": config.byok_enabled,
                    "byok_present": storage.byok_status(
                        db, member["id"]) is not None,
                    "data_byok_enabled": config.data_byok_enabled,
                    "data_keys_present": {
                        provider: status is not None
                        for provider, status in
                        storage.data_key_statuses(
                            db, member["id"]).items()},
                    "encryption_enabled": config.encryption_configured,
                    "oidc_enabled": config.oidc_configured,
                    # Deep availability is distinct from the account
                    # permission: on the real provider the operator
                    # deep gate must also be on (stage 3).
                    "deep_enabled": config.provider == "mock" or (
                        config.provider == "openai"
                        and config.deep_provider_enabled),
                    "quota": {key: allowance[key] for key in ("day_jobs", "month_jobs")},
                    "analysis_limits": {"deep_symbols": DEEP_SYMBOLS, "summary_calls": POLICIES["summary"].calls,
                                        "deep_calls": POLICIES["deep"].calls}}

    @app.post(PREFIX + "/session", status_code=204)
    async def sign_in(body: SessionInput, request: Request, response: Response, principal: Identity = Depends(identity)):
        # Progressive delay on failed invite/session attempts: the
        # wait is slept through (never a lockout), success resets it.
        # The delay is awaited on the event loop after atomically
        # reserving a serialized slot, so a flood of delayed attempts
        # cannot exhaust the thread pool that serves every other
        # route; only the short database work runs in the pool.
        keys = attempt_keys("session", principal)
        await limiter.await_many(keys)

        def attempt():
            with storage.transaction() as db:
                return storage.start_session(
                    db, principal, body.code, body.consent_version,
                    data_rights=body.data_rights,
                    device_label=device_label(
                        request.headers.get("user-agent")))

        try:
            sid = await run_in_threadpool(attempt)
        except Rejected:
            for key in keys:
                limiter.record_failure(key)
            raise
        for key in keys:
            limiter.record_success(key)
        response.set_cookie(config.cookie_name, sid, max_age=SESSION_TTL, httponly=True,
                            secure=config.environment != "local", samesite="lax", path="/")

    @app.delete(PREFIX + "/session", status_code=204)
    def sign_out(request: Request, response: Response, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            try:
                owner(db, request, principal, data_rights=True)
            except Rejected:
                pass
            else:
                storage.logout(db, cookie(request))
        response.delete_cookie(config.cookie_name, path="/", secure=config.environment != "local", httponly=True)

    # --- Stage 4 session self-service ------------------------------
    @app.get(PREFIX + "/sessions")
    def list_sessions(request: Request, principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal, data_rights=True)
            return {"sessions": storage.list_sessions(
                db, member["id"], cookie(request))}

    @app.delete(PREFIX + "/sessions/{public_id}", status_code=204)
    def revoke_session(public_id: UUID, request: Request,
                       response: Response,
                       principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            member = owner(db, request, principal, data_rights=True)
            was_current = storage.revoke_own_session(
                db, member["id"], str(public_id), cookie(request))
        if was_current:
            response.delete_cookie(
                config.cookie_name, path="/",
                secure=config.environment != "local", httponly=True)

    @app.post(PREFIX + "/sessions/revoke-others")
    def revoke_other_sessions(body: RevokeOthers, request: Request,
                              principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            member = owner(db, request, principal, data_rights=True)
            count = storage.revoke_other_sessions(
                db, member["id"], cookie(request))
            return {"revoked": count}

    # --- Stage 4 BYOK ----------------------------------------------
    def _byok_gate():
        if not config.byok_enabled:
            raise Rejected(403, "byok_unavailable")

    @app.get(PREFIX + "/byok")
    def byok_status(request: Request, principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal)
            return {"enabled": config.byok_enabled,
                    "key": storage.byok_status(db, member["id"])}

    @app.put(PREFIX + "/byok")
    def byok_set(body: ByokInput, request: Request,
                 principal: Identity = Depends(identity)):
        _byok_gate()
        with storage.transaction() as db:
            member = owner(db, request, principal)
            rate_check("byok", principal, member["id"], EXPORT_LIMITS)
            status = storage.set_byok_key(
                db, member["id"], config.provider, body.api_key)
            return {"enabled": True, "key": status}

    @app.delete(PREFIX + "/byok", status_code=204)
    def byok_delete(request: Request, principal: Identity = Depends(identity)):
        # Deletion stays available even if BYOK was switched off:
        # turning the feature off must not strand stored keys.
        with storage.transaction() as db:
            member = owner(db, request, principal, data_rights=True)
            storage.delete_byok_key(db, member["id"])

    # --- Data BYOK (FRED/OpenDART user keys) -----------------------
    def _data_keys_payload(db, member_id):
        return {"enabled": config.data_byok_enabled,
                "encryption_enabled": config.encryption_configured,
                "operator": {"fred": config.fred_configured,
                             "dart": config.dart_configured},
                "keys": storage.data_key_statuses(db, member_id)}

    @app.get(PREFIX + "/data-keys")
    def data_keys_status(request: Request,
                         principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal)
            return _data_keys_payload(db, member["id"])

    @app.put(PREFIX + "/data-keys/{provider}")
    def data_key_set(provider: Literal["fred", "dart"],
                     body: DataKeyInput, request: Request,
                     principal: Identity = Depends(identity)):
        if not config.data_byok_enabled:
            raise Rejected(403, "data_byok_unavailable")
        with storage.transaction() as db:
            member = owner(db, request, principal)
            rate_check("data-key", principal, member["id"],
                       EXPORT_LIMITS)
            storage.set_data_key(
                db, member["id"], provider, body.api_key)
            return _data_keys_payload(db, member["id"])

    @app.delete(PREFIX + "/data-keys/{provider}", status_code=204)
    def data_key_delete(provider: Literal["fred", "dart"],
                        request: Request,
                        principal: Identity = Depends(identity)):
        # Deletion stays available even if data BYOK was switched
        # off, and in a data-rights session: turning the feature
        # off must not strand stored keys.
        with storage.transaction() as db:
            member = owner(db, request, principal, data_rights=True)
            storage.delete_data_key(db, member["id"], provider)

    @app.get(PREFIX + "/portfolio")
    def read_portfolio(request: Request, principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal)
            row = db.execute(select(PORTFOLIOS.c.revision, PORTFOLIOS.c.data).where(
                PORTFOLIOS.c.owner_id == member["id"])).mappings().one_or_none()
            if row is None:
                return None
            return {"revision": row["revision"],
                    "data": storage.decode_field(
                        member["id"], "portfolio", row["data"])}

    @app.put(PREFIX + "/portfolio")
    def save_portfolio(body: SavePortfolio, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            member = owner(db, request, principal)
            revision = str(body.expected_revision) if body.expected_revision else None
            return storage.replace_portfolio(db, member["id"], revision, body.data.model_dump(mode="json", exclude_none=True))

    @app.delete(PREFIX + "/portfolio/{revision}", status_code=204)
    def delete_portfolio(revision: UUID, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            member = owner(db, request, principal)
            if not db.execute(delete(PORTFOLIOS).where(PORTFOLIOS.c.owner_id == member["id"],
                                                       PORTFOLIOS.c.revision == str(revision))).rowcount:
                raise Rejected(404, "not_found")

    @app.post(PREFIX + "/reports", status_code=201)
    def create_report(body: CreateReport, request: Request, principal: Identity = Depends(identity)):
        revision = str(body.revision)
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal)
            existing = db.execute(select(REPORTS).where(REPORTS.c.owner_id == member["id"],
                                  REPORTS.c.revision == revision)).mappings().one_or_none()
            if existing:
                return public_report(storage.decode_report(existing))
            row = db.execute(select(PORTFOLIOS.c.data).where(PORTFOLIOS.c.owner_id == member["id"],
                                                               PORTFOLIOS.c.revision == revision)).scalar_one_or_none()
            if row is None:
                raise Rejected(409, "portfolio_changed")
        snapshot = Portfolio.model_validate(
            storage.decode_field(member["id"], "portfolio", row)).freeze()
        at = datetime.now(timezone.utc).isoformat()
        basic = basic_report(snapshot, market, at)
        with storage.transaction() as db:
            member = owner(db, request, principal)
            existing = db.execute(select(REPORTS).where(REPORTS.c.owner_id == member["id"],
                                  REPORTS.c.revision == revision)).mappings().one_or_none()
            if existing:
                return public_report(storage.decode_report(existing))
            if db.scalar(select(func.count()).select_from(REPORTS).where(REPORTS.c.owner_id == member["id"])) >= MAX_REPORTS:
                raise Rejected(409, "report_limit")
            rate_check("report", principal, member["id"], REPORT_LIMITS)
            packet = dict(id=new_id(), owner_id=member["id"], created_at=epoch(), revision=revision, snapshot=snapshot,
                          basic=basic, summary=None, deep=None)
            stored = {**packet,
                      "snapshot": storage.encode_field(
                          member["id"], "snapshot", snapshot,
                          row_id=packet["id"]),
                      "basic": storage.encode_field(
                          member["id"], "basic", basic,
                          row_id=packet["id"])}
            db.execute(insert(REPORTS).values(**stored))
            return public_report(packet)

    @app.get(PREFIX + "/reports")
    def list_reports(request: Request, principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal)
            rows = db.execute(select(REPORTS.c.id, REPORTS.c.created_at, REPORTS.c.basic).where(
                REPORTS.c.owner_id == member["id"]).order_by(REPORTS.c.created_at.desc(), REPORTS.c.id)).mappings()
            items = []
            for row in rows:
                basic = storage.decode_field(member["id"], "basic",
                                             row["basic"],
                                             row_id=row["id"])
                items.append({"id": row["id"],
                              "created_at": row["created_at"],
                              "as_of": basic["as_of"],
                              "position_count": basic["position_count"]})
            return items

    @app.get(PREFIX + "/reports/{report_id}")
    def read_report(report_id: UUID, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal)
            return public_report(storage.decode_report(
                storage.owned(db, REPORTS, member["id"], str(report_id))))

    @app.post(PREFIX + "/reports/{report_id}/export/{fmt}")
    def download_report(report_id: UUID, fmt: Literal["md", "json"], body: ExportConfirm,
                        request: Request, principal: Identity = Depends(identity)):
        # Assemble (and serialize) before spending the rate limit or
        # writing the audit row: a 404 or a rendering failure must
        # consume neither. Limit + audit land only once the export
        # is known to succeed, re-checked under the write gate.
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal)
            report = public_report(storage.decode_report(
                storage.owned(db, REPORTS, member["id"], str(report_id))))
        filename = f"equity-lens-{report_id}.{fmt}"
        response = (attachment(filename, render_report(report), "text/markdown")
                    if fmt == "md" else attachment(filename, report))
        with storage.transaction() as db:
            member = owner(db, request, principal)
            storage.owned(db, REPORTS, member["id"], str(report_id))
            rate_check("export", principal, member["id"], EXPORT_LIMITS)
            storage.audit(db, member["id"], str(report_id), "report_export", fmt)
        return response

    @app.delete(PREFIX + "/reports/{report_id}", status_code=204)
    def delete_report(report_id: UUID, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            member = owner(db, request, principal)
            report = storage.owned(db, REPORTS, member["id"], str(report_id))
            storage.cancel_jobs(db, JOBS.c.report_id == report["id"], "report_deleted")
            db.execute(delete(REPORTS).where(REPORTS.c.id == report["id"], REPORTS.c.owner_id == member["id"]))

    @app.post(PREFIX + "/jobs", status_code=202)
    def start_job(body: StartJob, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            member = owner(db, request, principal)
            report = storage.decode_report(storage.owned(
                db, REPORTS, member["id"], str(body.report_id)))
            return queue.enqueue(db, member, digest(cookie(request)),
                                 report, body.kind, str(body.intent),
                                 funding=body.funding)

    @app.get(PREFIX + "/jobs")
    def list_jobs(request: Request, principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal)
            rows = db.execute(select(JOBS).where(JOBS.c.owner_id == member["id"], JOBS.c.report_id.is_not(None))
                              .order_by(JOBS.c.created_at.desc(), JOBS.c.id.desc()).limit(100)).mappings()
            return [show_job(row) for row in rows]

    @app.get(PREFIX + "/jobs/{job_id}")
    def job_status(job_id: UUID, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal)
            return show_job(storage.owned(db, JOBS, member["id"], str(job_id)))

    @app.delete(PREFIX + "/jobs/{job_id}", status_code=204)
    def cancel_job(job_id: UUID, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            member = owner(db, request, principal)
            job = storage.owned(db, JOBS, member["id"], str(job_id))
            storage.cancel_jobs(db, JOBS.c.id == job["id"], "user_cancelled")

    @app.post(PREFIX + "/account/export")
    def export_account(body: ExportConfirm, request: Request, principal: Identity = Depends(identity)):
        # Same ordering as report export: assemble and serialize the
        # whole payload first (repeatable-read snapshot), then spend
        # the rate limit and write the audit row only on success.
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal, data_rights=True)
            owned_reports = db.execute(select(REPORTS).where(REPORTS.c.owner_id == member["id"])).mappings()
            reports = [public_report(storage.decode_report(row)) for row in owned_reports]
            owned_jobs = db.execute(select(JOBS).where(JOBS.c.owner_id == member["id"])).mappings()
            jobs = [show_job(row) for row in owned_jobs]
            portfolio = db.execute(select(PORTFOLIOS.c.revision, PORTFOLIOS.c.data).where(
                PORTFOLIOS.c.owner_id == member["id"])).mappings().one_or_none()
            # Export is the owner's own plaintext copy; the BYOK
            # key itself is never exported, and neither is its
            # fingerprint (a correlation handle the restore path
            # does not need): presence and timestamps only.
            byok = storage.byok_status(db, member["id"])
            # Data keys follow the same export policy: presence
            # and timestamps only, never the key or fingerprint.
            data_keys = storage.data_key_statuses(db, member["id"])
            payload = {
                "portfolio": ({"revision": portfolio["revision"],
                               "data": storage.decode_field(
                                   member["id"], "portfolio",
                                   portfolio["data"])}
                              if portfolio else None),
                "reports": reports, "jobs": jobs,
                "byok": ({"provider": byok["provider"],
                          "key_registered": True,
                          "created_at": byok["created_at"],
                          "updated_at": byok["updated_at"]}
                         if byok else None),
                "data_keys": [
                    {"provider": provider, "key_registered": True,
                     "created_at": status["created_at"],
                     "updated_at": status["updated_at"]}
                    for provider, status in data_keys.items()
                    if status]}
        payload, headers = _export_payload(payload)
        response = attachment("equity-lens-account.json", payload,
                              headers=headers)
        with storage.transaction() as db:
            member = owner(db, request, principal, data_rights=True)
            rate_check("export", principal, member["id"], EXPORT_LIMITS)
            storage.audit(db, member["id"], member["id"], "account_export")
        return response

    @app.post(PREFIX + "/account/export/portfolio")
    def export_portfolio_restore(body: ExportConfirm, request: Request,
                                 principal: Identity = Depends(identity)):
        # Portfolio-only restore file: same export shape the import
        # reads, without report bodies, so it stays far under the
        # import ceiling however many reports accumulate. This is
        # the round-trip guarantee the full export cannot make past
        # 12MB. Same confirm, rate limit and audit as full export.
        with storage.transaction(read_only=True) as db:
            member = owner(db, request, principal, data_rights=True)
            portfolio = db.execute(select(PORTFOLIOS.c.revision, PORTFOLIOS.c.data).where(
                PORTFOLIOS.c.owner_id == member["id"])).mappings().one_or_none()
            payload = {
                "portfolio": ({"revision": portfolio["revision"],
                               "data": storage.decode_field(
                                   member["id"], "portfolio",
                                   portfolio["data"])}
                              if portfolio else None),
                "reports": [], "jobs": [], "restore_only": True}
        payload, headers = _export_payload(payload)
        response = attachment("equity-lens-portfolio-restore.json",
                              payload, headers=headers)
        with storage.transaction() as db:
            member = owner(db, request, principal, data_rights=True)
            rate_check("export", principal, member["id"], EXPORT_LIMITS)
            storage.audit(db, member["id"], member["id"],
                          "account_export", "portfolio_restore")
        return response

    @app.delete(PREFIX + "/account", status_code=204)
    def remove_account(request: Request, response: Response, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            storage.delete_account(db, owner(db, request, principal, data_rights=True))
        response.delete_cookie(config.cookie_name, path="/", secure=config.environment != "local", httponly=True)

    # --- Stage 1.5: admin remote user management -------------------
    # Every route below re-checks the admin role server-side via
    # owner(..., admin=True); hiding the screen is never the gate.
    # There is no endpoint to grant/revoke the admin role itself.
    def _ratio(used, cap):
        if cap is None:
            return None
        if cap == 0:
            # Zero cap is a full stop: badge level 100 in the
            # admin screen. Alerting is separate -- evaluate_alerts
            # only fires once usage exists against the zero cap.
            return 1.0
        return used / cap

    def _cap_level(ratio):
        if ratio is None:
            return 0
        for threshold in (100, 80, 50):
            if ratio * 100 >= threshold:
                return threshold
        return 0

    @app.get(PREFIX + "/admin")
    def admin_status(request: Request, principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            admin = owner(db, request, principal, admin=True)
            accounts = [dict(row) for row in db.execute(
                select(ACCOUNTS).order_by(ACCOUNTS.c.email)).mappings()]
            email_by_id = {row["id"]: row["email"] for row in accounts}
            invites = [dict(row) for row in db.execute(
                select(INVITES).order_by(INVITES.c.issued_at.desc(),
                                         INVITES.c.expires_at.desc())
                .limit(200)).mappings()]
            # Lineage: the latest invite each account accepted. This
            # is queried separately from the capped display list
            # above, so lineage (and the lineage action keyed by its
            # invite id) survives however many newer invites exist.
            accepted = [dict(row) for row in db.execute(
                select(INVITES).where(INVITES.c.accepted_by.is_not(None))
            ).mappings()]
            lineage = {}
            for row in accepted:
                if row["accepted_by"]:
                    current = lineage.get(row["accepted_by"])
                    if (current is None or (row["accepted_at"] or 0)
                            >= (current["accepted_at"] or 0)):
                        lineage[row["accepted_by"]] = row
            day, month = periods(epoch())
            # Per-account usage buckets from the cost ledger. Tokens
            # count actuals plus still-reserved held_tokens.
            buckets = {row["id"]: {name: {"reports": 0, "jobs": 0, "tokens": 0,
                                          "spent_micro_usd": 0,
                                          "held_micro_usd": 0}
                                   for name in ("today", "month", "total")}
                       for row in accounts}
            byok_buckets = {row["id"]: {"jobs": 0, "tokens": 0,
                                        "spent_micro_usd": 0,
                                        "held_micro_usd": 0}
                            for row in accounts}
            usage_rows = db.execute(
                select(USAGE.c.owner_id, USAGE.c.day, USAGE.c.month,
                       USAGE.c.funding,
                       func.count().label("jobs"),
                       func.coalesce(func.sum(USAGE.c.spent), 0).label("spent"),
                       func.coalesce(func.sum(USAGE.c.held), 0).label("held"),
                       func.coalesce(func.sum(
                           JOBS.c.input_tokens + JOBS.c.output_tokens
                           + USAGE.c.held_tokens), 0).label("tokens"))
                .join(JOBS, JOBS.c.id == USAGE.c.job_id)
                .group_by(USAGE.c.owner_id, USAGE.c.day, USAGE.c.month,
                          USAGE.c.funding)
            ).mappings()
            for row in usage_rows:
                if row["owner_id"] not in buckets:
                    continue
                if (row["funding"] or "operator") == "byok":
                    # Separate bucket: BYOK spend never mixes into
                    # the operator usage/quota figures above.
                    bucket = byok_buckets[row["owner_id"]]
                    if row["month"] == month:
                        bucket["jobs"] += row["jobs"]
                        bucket["tokens"] += int(row["tokens"])
                        bucket["spent_micro_usd"] += int(row["spent"])
                        bucket["held_micro_usd"] += int(row["held"])
                    continue
                names = ["total"]
                if row["month"] == month:
                    names.append("month")
                if row["day"] == day:
                    names.append("today")
                for name in names:
                    bucket = buckets[row["owner_id"]][name]
                    bucket["jobs"] += row["jobs"]
                    bucket["tokens"] += int(row["tokens"])
                    bucket["spent_micro_usd"] += int(row["spent"])
                    bucket["held_micro_usd"] += int(row["held"])
            for owner_id, created_at in db.execute(
                    select(REPORTS.c.owner_id, REPORTS.c.created_at)):
                if owner_id not in buckets:
                    continue
                report_day, report_month = periods(created_at)
                buckets[owner_id]["total"]["reports"] += 1
                if report_month == month:
                    buckets[owner_id]["month"]["reports"] += 1
                if report_day == day:
                    buckets[owner_id]["today"]["reports"] += 1
            members = []
            for row in accounts:
                limits = queue.effective_limits(db, row["id"])
                allowance = queue.allowance(db, row["id"])
                usage = buckets[row["id"]]
                for bucket in usage.values():
                    bucket["total_micro_usd"] = (bucket["spent_micro_usd"]
                                                 + bucket["held_micro_usd"])
                invite = lineage.get(row["id"])
                members.append({
                    "id": row["id"], "email": row["email"],
                    "role": row["role"], "active": row["active"],
                    "blocked": row["blocked"], "trusted": row["trusted"],
                    "deep_allowed": row["deep_allowed"],
                    "created_at": row["created_at"],
                    "last_login_at": row["last_login_at"],
                    "invite": None if invite is None else {
                        "id": invite["id"],
                        "issued_by_id": invite["issued_by"],
                        "issued_by_email": email_by_id.get(invite["issued_by"]),
                        "issued_at": invite["issued_at"],
                        "accepted_at": invite["accepted_at"],
                        "expires_at": invite["expires_at"],
                        "revoked": invite["revoked"],
                    },
                    "usage": usage,
                    "byok_usage": byok_buckets[row["id"]],
                    "byok_present": storage.byok_status(
                        db, row["id"]) is not None,
                    # Presence only, as with BYOK: never a data
                    # key or its fingerprint in the admin view.
                    "data_keys_present": {
                        provider: status is not None
                        for provider, status in
                        storage.data_key_statuses(
                            db, row["id"]).items()},
                    "quota": {
                        "effective": limits,
                        "overrides": {field: row[field] for field in (
                            "quota_day_jobs", "quota_month_jobs",
                            "quota_day_tokens", "quota_month_tokens",
                            "quota_day_micro_usd", "quota_month_micro_usd")},
                        "remaining": {
                            key: (None if allowance[key] == float("inf")
                                  else allowance[key])
                            for key in ("day_jobs", "month_jobs", "day_tokens",
                                        "month_tokens", "day_micro_usd",
                                        "month_micro_usd")},
                        "ratio": {
                            "day_cost": _ratio(usage["today"]["total_micro_usd"],
                                               limits["day_micro_usd"]),
                            "month_cost": _ratio(usage["month"]["total_micro_usd"],
                                                 limits["month_micro_usd"]),
                            "month_jobs": _ratio(usage["month"]["jobs"],
                                                 limits["month_jobs"]),
                        },
                    },
                })
            recent = sorted(
                (row for row in members if row["created_at"] is not None),
                key=lambda row: row["created_at"], reverse=True)[:10]
            control = db.execute(select(CONTROL).where(
                CONTROL.c.id == 1)).mappings().one()
            _, global_day_used = usage_in(db, USAGE.c.day, day)
            _, global_month_used = usage_in(db, USAGE.c.month, month)
            global_limits = queue.effective_limits(db, None)

            def cap_payload(used, cap, override, default):
                ratio = _ratio(used, cap)
                return {"cap_micro_usd": cap, "used_micro_usd": int(used),
                        "override_micro_usd": override,
                        "default_micro_usd": default, "ratio": ratio,
                        "level": _cap_level(ratio),
                        "badge": _cap_level(ratio) >= 50}

            usage = db.execute(select(
                USAGE.c.kind, USAGE.c.funding,
                func.count().label("jobs"),
                func.sum(USAGE.c.spent).label("spent_micro_usd"),
                func.sum(USAGE.c.held).label("held_micro_usd"))
                .where(USAGE.c.month == month)
                .group_by(USAGE.c.kind, USAGE.c.funding)).mappings()
            statuses = db.execute(select(JOBS.c.status, func.count())
                                  .group_by(JOBS.c.status))
            # Audit rows stay id-only in the payload too (no email,
            # portfolio, symbol or token material); the admin screen
            # resolves ids against the member/invite lists it has.
            audit = [dict(row) for row in db.execute(select(
                    AUDIT_LOG.c.created_at, AUDIT_LOG.c.actor_id,
                    AUDIT_LOG.c.target_id, AUDIT_LOG.c.event,
                    AUDIT_LOG.c.detail)
                    .order_by(AUDIT_LOG.c.created_at.desc(),
                              AUDIT_LOG.c.id.desc()).limit(100)).mappings()]
            # Stage 4 observability: counts/ratios only, no
            # account content. Alerts are computed here for display;
            # external dispatch happens in the worker (and only
            # when a webhook is configured).
            now = epoch()
            caps = {
                "day": cap_payload(
                    global_day_used, global_limits["global_day_micro_usd"],
                    control["global_day_micro_usd"],
                    config.global_daily_micro_usd),
                "month": cap_payload(
                    global_month_used,
                    global_limits["global_month_micro_usd"],
                    control["global_month_micro_usd"],
                    config.global_monthly_micro_usd),
            }
            uncertain_rows = db.execute(select(
                USAGE.c.funding, func.count(),
                func.coalesce(func.sum(USAGE.c.held), 0))
                .where(USAGE.c.uncertain)
                .group_by(USAGE.c.funding)).all()
            uncertain_by_funding = {
                funding: {"count": 0, "held_micro_usd": 0}
                for funding in ("operator", "byok")}
            for funding, count, held in uncertain_rows:
                bucket = uncertain_by_funding.get(
                    funding or "operator",
                    uncertain_by_funding["operator"])
                bucket["count"] += count
                bucket["held_micro_usd"] += int(held)
            uncertain_row = (
                sum(b["count"] for b in uncertain_by_funding.values()),
                sum(b["held_micro_usd"]
                    for b in uncertain_by_funding.values()))
            finished_24h = db.execute(select(
                JOBS.c.status, func.count()).where(
                JOBS.c.finished_at >= now - 86400,
                JOBS.c.status.in_(("completed", "partial", "failed",
                                   "cancelled")))
                .group_by(JOBS.c.status)).all()
            finished_counts = {status: count
                               for status, count in finished_24h}
            # Cancelled is not a failure and stays out of the
            # denominator; partial counts as finished (degraded).
            finished_total = sum(finished_counts.get(name, 0)
                                 for name in ("completed", "partial",
                                              "failed"))
            failures = finished_counts.get("failed", 0)
            oldest_queued = db.scalar(select(func.min(JOBS.c.created_at))
                                      .where(JOBS.c.status == "queued"))
            worker_seen = control["worker_last_seen_at"]
            observability = {
                "worker": {
                    "last_seen_at": worker_seen,
                    "age_seconds": (None if worker_seen is None
                                    else max(0, now - worker_seen)),
                    "never_seen": worker_seen is None,
                    "stale": bool(worker_seen is not None
                                  and now - worker_seen > 180),
                },
                "queue_depth": db.scalar(select(func.count()).select_from(
                    JOBS).where(JOBS.c.status == "queued")) or 0,
                "oldest_queued_age_seconds": (
                    None if oldest_queued is None
                    else max(0, now - oldest_queued)),
                "jobs_24h": {
                    "finished": finished_total, "failures": failures,
                    "partial": finished_counts.get("partial", 0),
                    "cancelled": finished_counts.get("cancelled", 0),
                    "failure_rate": (None if not finished_total
                                     else failures / finished_total),
                    "degraded_rate": (
                        None if not finished_total else
                        (failures + finished_counts.get("partial", 0))
                        / finished_total),
                    "by_status": finished_counts,
                },
                "uncertain": {"count": uncertain_row[0],
                              "held_micro_usd": int(uncertain_row[1]),
                              "by_funding": uncertain_by_funding},
                "encryption": {
                    "configured": config.encryption_configured,
                    "active_key": config.encryption_active_key or None,
                    "inventory": storage.encryption_inventory(db),
                },
                "byok_enabled": config.byok_enabled,
                "data_byok_enabled": config.data_byok_enabled,
                "oidc_enabled": config.oidc_configured,
                "alert_webhook_configured": alerts.enabled,
            }
            observability["alerts"] = evaluate_alerts({
                "global_caps": caps, **observability})
            return {
                "admin_id": admin["id"],
                "members": members,
                "recent_members": [
                    {key: row[key] for key in (
                        "id", "email", "role", "created_at", "trusted",
                        "blocked")} for row in recent],
                "invites": [{
                    "id": row["id"], "email": row["email"],
                    "expires_at": row["expires_at"],
                    "accepted_by": row["accepted_by"],
                    "accepted_email": email_by_id.get(row["accepted_by"]),
                    "accepted_at": row["accepted_at"],
                    "issued_by": row["issued_by"],
                    "issued_by_email": email_by_id.get(row["issued_by"]),
                    "issued_at": row["issued_at"],
                    "revoked": row["revoked"],
                } for row in invites],
                "global_caps": caps,
                "observability": observability,
                "usage": [dict(row) for row in usage],
                "ai_enabled": queue.allowance(db, None)["enabled"]
                or queue.allowance(db, None, "byok")["enabled"],
                "operator_ai_enabled":
                    queue.allowance(db, None)["enabled"],
                "byok_ai_enabled":
                    queue.allowance(db, None, "byok")["enabled"],
                "provider": config.provider,
                "provider_configured": config.provider_configured,
                "byok_configured": config.byok_configured,
                "ai_configured": config.ai_configured,
                "provider_model": config.provider_model or None,
                "deep_provider_enabled": config.deep_provider_enabled,
                "data_sources": {
                    "sec": config.sec_configured,
                    "dart": config.dart_configured,
                    "dart_daily_limit": config.dart_daily_limit,
                    "fred": config.fred_configured,
                    "data_byok": config.data_byok_enabled,
                    "price": config.price_configured,
                    "price_providers": sorted(config.price_providers),
                },
                "audit": audit,
                "queue": {status: count for status, count in statuses},
            }

    @app.post(PREFIX + "/admin/invites", status_code=201)
    def invite_member(body: InviteInput, request: Request, principal: Identity = Depends(identity)):
        keys = attempt_keys("invite", principal)
        limiter.wait_many(keys)
        try:
            with storage.transaction() as db:
                admin = owner(db, request, principal, admin=True)
                try:
                    address = email_address(body.email)
                except ValueError:
                    raise Rejected(422, "invalid_input") from None
                if (config.environment == "local" and not address.endswith("@example.test")
                        or address in config.admin_emails
                        or db.scalar(select(ACCOUNTS.c.id).where(ACCOUNTS.c.email == address))):
                    raise Rejected(422, "invitation_invalid")
                issued = storage.create_invite(db, address, admin["id"])
                storage.audit(db, admin["id"], issued["id"], "invite_issued")
        except Rejected:
            for key in keys:
                limiter.record_failure(key)
            raise
        for key in keys:
            limiter.record_success(key)
        return issued

    @app.delete(PREFIX + "/admin/invites/{invite_id}", status_code=204)
    def revoke_invite(invite_id: UUID, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            storage.revoke_invite(db, str(invite_id), admin["id"])

    @app.post(PREFIX + "/admin/invites/{invite_id}/revoke", status_code=204)
    def revoke_invite_with_reason(invite_id: UUID, body: AdminAction,
                                  request: Request,
                                  principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            storage.revoke_invite(db, str(invite_id), admin["id"],
                                  body.reason_code)

    @app.post(PREFIX + "/admin/invites/{invite_id}/lineage-action")
    def lineage_action(invite_id: UUID, body: LineageAction,
                       request: Request,
                       principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            target = storage.lineage_action(db, str(invite_id), body.action,
                                            admin["id"], body.reason_code)
            return {"action": body.action, "target": target}

    @app.put(PREFIX + "/admin/members/{account_id}/deep", status_code=204)
    def deep_access(account_id: UUID, body: Toggle, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            if not db.execute(update(ACCOUNTS).where(ACCOUNTS.c.id == str(account_id),
                ACCOUNTS.c.role == "member", ACCOUNTS.c.active,
                ~ACCOUNTS.c.blocked).values(deep_allowed=body.enabled)).rowcount:
                raise Rejected(404, "not_found")
            storage.audit(db, admin["id"], str(account_id),
                          "member_deep_changed",
                          f"{'enabled' if body.enabled else 'disabled'}:"
                          f"{body.reason_code or 'unspecified'}")
            if not body.enabled:
                storage.cancel_jobs(db, (JOBS.c.owner_id == str(account_id)) & (JOBS.c.kind == "deep"), "permission_revoked")

    @app.put(PREFIX + "/admin/members/{account_id}/trusted", status_code=204)
    def trusted_member(account_id: UUID, body: Toggle, request: Request,
                       principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            storage.set_trusted(db, str(account_id), body.enabled,
                                admin["id"], body.reason_code)

    @app.post(PREFIX + "/admin/members/{account_id}/force-logout", status_code=204)
    def force_logout_member(account_id: UUID, body: AdminAction,
                            request: Request,
                            principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            storage.force_logout_member(db, str(account_id), admin["id"],
                                        body.reason_code)

    @app.post(PREFIX + "/admin/members/{account_id}/block", status_code=204)
    def block_member(account_id: UUID, body: AdminAction, request: Request,
                     principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            storage.block_member(db, str(account_id), admin["id"],
                                 body.reason_code)

    @app.post(PREFIX + "/admin/members/{account_id}/unblock", status_code=204)
    def unblock_member(account_id: UUID, body: AdminAction, request: Request,
                       principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            storage.unblock_member(db, str(account_id), admin["id"],
                                   body.reason_code)

    @app.put(PREFIX + "/admin/members/{account_id}/quota", status_code=204)
    def member_quota(account_id: UUID, body: QuotaInput, request: Request,
                     principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            storage.set_member_quota(
                db, str(account_id),
                body.model_dump(exclude={"reason_code"}),
                admin["id"], body.reason_code)

    @app.post(PREFIX + "/admin/bulk/preview")
    def bulk_preview(body: BulkPreview, request: Request,
                     principal: Identity = Depends(identity)):
        with storage.transaction(read_only=True) as db:
            owner(db, request, principal, admin=True)
            targets = storage.bulk_targets(db, body.action)
            return {"action": body.action, "count": len(targets),
                    "targets": targets}

    @app.post(PREFIX + "/admin/bulk")
    def bulk_action(body: BulkAction, request: Request,
                    principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            # Targets are recomputed here under the write gate; the
            # preview list the client saw is never trusted.
            targets = storage.bulk_action(db, body.action, admin["id"],
                                          body.reason_code)
            return {"action": body.action, "count": len(targets),
                    "targets": targets}

    @app.put(PREFIX + "/admin/global-caps", status_code=204)
    def global_caps(body: GlobalCapsInput, request: Request,
                    principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            storage.set_global_caps(db, body.day_micro_usd,
                                    body.month_micro_usd, admin["id"],
                                    body.reason_code)

    @app.delete(PREFIX + "/admin/members/{account_id}", status_code=204)
    def revoke_member(account_id: UUID, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            storage.revoke_member(db, str(account_id), admin["id"])

    @app.post(PREFIX + "/admin/alerts/dispatch")
    def dispatch_alerts(request: Request,
                        principal: Identity = Depends(identity)):
        # Manual dispatch of currently-active alerts. With no
        # webhook configured this sends nothing externally and
        # reports suppressed counts (the safe default).
        with storage.transaction(read_only=True) as db:
            owner(db, request, principal, admin=True)
            status = admin_status(request, principal)
        active = status["observability"]["alerts"]
        result = alerts.dispatch(active)
        try:
            with storage.transaction() as db:
                storage.audit(db, status["admin_id"], None,
                              "alerts_dispatched", "manual")
        except Exception:
            # The dispatch already happened; an audit-write
            # failure must not invite a duplicate re-send.
            log_event("alert_dispatch_failed", "warning",
                      reason="audit_write_failed")
        return {"active": active, **result,
                "webhook_configured": alerts.enabled}

    @app.put(PREFIX + "/admin/ai", status_code=204)
    def switch_ai(body: Toggle, request: Request, principal: Identity = Depends(identity)):
        with storage.transaction() as db:
            admin = owner(db, request, principal, admin=True)
            if body.enabled and not config.ai_configured:
                # Owner switch is only the second half of the gate:
                # without a configured funding lane (operator key
                # or BYOK) it cannot enable AI. BYOK-only counts.
                raise Rejected(403, "analysis_unavailable")
            db.execute(update(CONTROL).values(ai_enabled=body.enabled))
            storage.audit(db, admin["id"], None, "ai_switch",
                          "enabled" if body.enabled else "disabled")
            if not body.enabled:
                storage.cancel_jobs(db, JOBS.c.id.is_not(None), "ai_stopped")

    return app
