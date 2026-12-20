"""Structured logs, health metrics and alert hooks (stage 4).

Rules that keep observability from becoming a leak:
- Log/alert payloads carry only allowlisted scalar fields (event
  names, counts, ratios, status codes). Emails, account ids,
  portfolio/symbol material, tokens and keys are rejected by the
  sanitizer, not merely omitted by convention.
- External alert delivery is OFF by default: no webhook URL in
  settings means alerts are only computed and shown on the admin
  screen / structured log. Configuring a URL is the operator's
  explicit opt-in, and the payload stays in the same allowlist.
- Alert evaluation is pure (metrics in, alerts out) so it is
  testable on synthetic numbers; dispatch is injectable and a
  failing webhook never breaks the worker loop.
"""
from __future__ import annotations

import itertools
import json
import logging
import math
import time
import urllib.request

LOGGER = logging.getLogger("equity.hosted")

# The only field names a log line or alert payload may carry.
SAFE_FIELDS = frozenset({
    "event", "level", "status", "kind", "reason", "count", "value",
    "threshold", "ratio", "age_seconds", "queue_depth", "failures",
    "finished", "failure_rate", "uncertain", "held_micro_usd",
    "used_micro_usd", "cap_micro_usd", "worker_age_seconds",
    "funding", "provider", "duration_ms", "http_status",
    "partial", "cancelled", "degraded_rate",
})
# Value-level allowlists, not just field names: a caller bug that
# puts a symbol, email fragment or free text into an allowlisted
# field must still not reach a log line or webhook payload.
_EVENT_VALUES = frozenset({
    "alert", "http_error", "cost_cap_day", "cost_cap_month",
    "uncertain_ledger", "uncertain_ledger_byok", "job_failure_rate",
    "worker_stale", "worker_never_seen",
    "encryption_plaintext_remaining", "encryption_invalid_rows",
    "alert_dispatch_failed",
    "alert_evaluation_failed", "alerts_dispatched",
})
_STRING_VALUES = {
    "event": _EVENT_VALUES,
    "level": frozenset({"info", "warning", "error"}),
    "status": frozenset({"queued", "running", "completed", "partial",
                         "failed", "cancelled", "ok", "error"}),
    "kind": frozenset({"summary", "deep"}),
    "funding": frozenset({"operator", "byok"}),
    "provider": frozenset({"disabled", "mock", "openai"}),
}
# reason is an explicit code allowlist, not a shape pattern: a
# lowercase symbol or account fragment ("aapl", a name) matched
# the old machine-code regex and would have reached the log.
# Only HTTP methods (http_error) and the job/audit reason codes
# this codebase actually produces may pass; a new code must be
# added here deliberately.
# SummaryIncomplete (analysis.py) records the missing metric names
# as "summary_incomplete:<metrics>" in summary_metrics order, so
# every non-empty subset in that order is a produced code; the
# bare prefix alone is never produced and stays rejected.
_SUMMARY_METRICS = ("position_count", "top_weight_pct",
                    "top_three_weight_pct")
_REASON_VALUES = frozenset({
    "GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS",
    "account_deleted", "ai_stopped", "analysis_interrupted",
    "analysis_unavailable", "audit_write_failed",
    "billing_unknown", "byok_key_deleted", "byok_key_required",
    "call_limit", "data_unavailable", "deadline",
    "deadline_partial", "input_limit", "lease_lost",
    "membership_revoked", "output_limit", "permission_revoked",
    "provider_budget_breach", "provider_not_configured",
    "quota_exhausted", "queue_expired", "report_deleted",
    "session_revoked", "stage_incomplete", "summary_only_provider",
    "tokenizer_unavailable", "unsupported_role", "usage_unconfirmed",
    "user_cancelled", "verification_failed", "worker_interrupted",
    # Admin audit reason codes (store.REASON_CODES).
    "unspecified", "suspected_sharing", "cost_control", "security",
    "policy_violation", "owner_request",
} | {
    "summary_incomplete:" + ",".join(missing)
    for size in range(1, len(_SUMMARY_METRICS) + 1)
    for missing in itertools.combinations(_SUMMARY_METRICS, size)
})
# Integer count fields and their ceilings. A caller bug putting
# a huge or fractional number (an id, a timestamp, a balance)
# into a count field is dropped, never logged.
_COUNT_CAPS = {
    "count": 10_000_000, "queue_depth": 10_000_000,
    "failures": 10_000_000, "finished": 10_000_000,
    "uncertain": 10_000_000, "partial": 10_000_000,
    "cancelled": 10_000_000,
    # Micro-USD ceilings sit far above every configurable cap
    # (global month override max is 1e11) while still rejecting
    # id/timestamp-shaped values.
    "held_micro_usd": 10 ** 15, "used_micro_usd": 10 ** 15,
    "cap_micro_usd": 10 ** 15,
}
# Duration/age fields may be fractional but are capped (about
# ten years of seconds, a day of milliseconds).
_DURATION_CAPS = {
    "age_seconds": 315_576_000, "worker_age_seconds": 315_576_000,
    "duration_ms": 86_400_000,
}
_VALUE_CAP = 10 ** 12
_RATE_FIELDS = frozenset({"failure_rate", "degraded_rate"})
_LEVELS = {"info": logging.INFO, "warning": logging.WARNING,
           "error": logging.ERROR}
# Alert thresholds. Cost levels mirror the admin cap badges
# (50/80/100%); alerts fire at 80 and 100 so the operator is not
# paged for ordinary use. Failure rate needs a minimum sample.
COST_ALERT_LEVELS = (80, 100)
FAILURE_RATE_ALERT = 0.5
FAILURE_MIN_SAMPLE = 4
WORKER_STALE_SECONDS = 180
ALERT_COOLDOWN_SECONDS = 3600


def sanitize(fields: dict) -> dict:
    """Keep allowlisted fields with allowlisted values only.

    Strings must match the per-field value set (reason: explicit
    code list); numbers must be finite and in range for their
    field (integer counts under a per-field ceiling, rates
    within 0..1, threshold one of the percent cap badges,
    http_status an integer status). ``ratio`` is a fraction
    (1.0 = 100% of cap, matching evaluate_alerts/admin), not a
    percent; values above 100 (10,000%) are dropped as caller
    bugs. Anything else is dropped, never coerced.
    """
    clean = {}
    for key, value in (fields or {}).items():
        if key not in SAFE_FIELDS:
            continue
        if value is None:
            if key in ("ratio", "failure_rate", "degraded_rate"):
                clean[key] = None
            continue
        if key in _STRING_VALUES:
            if isinstance(value, str) and value in _STRING_VALUES[key]:
                clean[key] = value
        elif key == "reason":
            if isinstance(value, str) and value in _REASON_VALUES:
                clean[key] = value
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        elif not math.isfinite(value):
            continue
        elif key in _COUNT_CAPS:
            if type(value) is int and 0 <= value <= _COUNT_CAPS[key]:
                clean[key] = value
        elif key in _DURATION_CAPS:
            if 0 <= value <= _DURATION_CAPS[key]:
                clean[key] = value
        elif key == "value":
            if 0 <= value <= _VALUE_CAP:
                clean[key] = value
        elif key in _RATE_FIELDS:
            if 0 <= value <= 1:
                clean[key] = value
        elif key == "ratio":
            if 0 <= value <= 100:
                clean[key] = value
        elif key == "threshold":
            if type(value) is int and value in (50, 80, 100):
                clean[key] = value
        elif key == "http_status":
            if type(value) is int and 100 <= value <= 599:
                clean[key] = value
    return clean


def log_event(event: str, level: str = "info", **fields) -> dict:
    """Emit one structured JSON log line; returns the payload."""
    payload = {"ts": int(time.time()), **sanitize(
        {"event": event, "level": level, **fields})}
    LOGGER.log(_LEVELS.get(level, logging.INFO),
               json.dumps(payload, separators=(",", ":"), sort_keys=True))
    return payload


def evaluate_alerts(metrics: dict) -> list[dict]:
    """Pure threshold check over an admin-metrics-shaped dict."""
    alerts = []
    for scope in ("day", "month"):
        cap = (metrics.get("global_caps") or {}).get(scope) or {}
        level = cap.get("level") or 0
        used, ceiling = cap.get("used_micro_usd"), cap.get("cap_micro_usd")
        if ceiling == 0 and used:
            # A zero cap with any usage is 100% consumed, even if
            # the caller computed no ratio/level for cap 0.
            level = 100
        elif ceiling == 0 and not used:
            # Zero cap alone is a deliberate stop (admin badge),
            # not an alert; it alerts once usage lands against it.
            level = 0
        if level >= COST_ALERT_LEVELS[0]:
            alerts.append({
                "event": f"cost_cap_{scope}", "level": "warning"
                if level < 100 else "error", "threshold": level,
                "ratio": cap.get("ratio"),
                "used_micro_usd": used,
                "cap_micro_usd": ceiling})
    uncertain = metrics.get("uncertain") or {}
    by_funding = uncertain.get("by_funding")
    if isinstance(by_funding, dict) and by_funding:
        # Operator and BYOK uncertain charges alert separately:
        # one is the operator's money, the other the user's.
        for funding, event in (("operator", "uncertain_ledger"),
                               ("byok", "uncertain_ledger_byok")):
            bucket = by_funding.get(funding) or {}
            if bucket.get("count"):
                alerts.append({
                    "event": event, "level": "error", "funding": funding,
                    "uncertain": bucket["count"],
                    "held_micro_usd": bucket.get("held_micro_usd")})
    elif uncertain.get("count"):
        alerts.append({"event": "uncertain_ledger", "level": "error",
                       "funding": "operator",
                       "uncertain": uncertain["count"],
                       "held_micro_usd": uncertain.get("held_micro_usd")})
    jobs = metrics.get("jobs_24h") or {}
    # Denominator: completed+partial+failed. Cancelled jobs (user
    # or policy stops) are not failures and stay out; partial is
    # degraded, so the alert rate counts failed+partial.
    by_status = jobs.get("by_status") or {}
    if by_status:
        finished = sum(by_status.get(name, 0) for name in
                       ("completed", "partial", "failed"))
        failures = by_status.get("failed", 0)
        partial = by_status.get("partial", 0)
        cancelled = by_status.get("cancelled", 0)
    else:
        finished = jobs.get("finished") or 0
        failures = jobs.get("failures") or 0
        partial = jobs.get("partial") or 0
        cancelled = jobs.get("cancelled") or 0
    degraded = (None if not finished
                else (failures + partial) / finished)
    if finished >= FAILURE_MIN_SAMPLE and degraded is not None \
            and degraded >= FAILURE_RATE_ALERT:
        alerts.append({"event": "job_failure_rate", "level": "warning",
                       "failures": failures, "partial": partial,
                       "cancelled": cancelled,
                       "finished": finished,
                       "failure_rate": (failures / finished
                                        if finished else None),
                       "degraded_rate": degraded})
    worker = metrics.get("worker") or {}
    age = worker.get("age_seconds")
    if age is not None and age > WORKER_STALE_SECONDS:
        alerts.append({"event": "worker_stale", "level": "error",
                       "worker_age_seconds": age})
    elif age is None and worker.get("never_seen") \
            and (metrics.get("queue_depth") or 0) > 0:
        # Jobs are waiting but no worker has ever checked in.
        # (No queue, no alert: a fresh install is not an outage.
        # External delivery still needs a running process or the
        # admin manual dispatch -- see runbook.)
        alerts.append({"event": "worker_never_seen", "level": "error",
                       "queue_depth": metrics.get("queue_depth")})
    encryption = metrics.get("encryption") or {}
    inventory = encryption.get("inventory") or {}
    plaintext = inventory.get("plaintext")
    if encryption.get("configured") and plaintext:
        # Encryption is on but legacy plaintext rows remain: the
        # terms say so too; this keeps it visible until reencrypt.
        alerts.append({"event": "encryption_plaintext_remaining",
                       "level": "warning", "count": plaintext})
    undecryptable = ((inventory.get("invalid") or 0)
                     + (inventory.get("unknown_key") or 0))
    if undecryptable:
        # Malformed wrappers or rows on a key this process does
        # not hold: reads of those rows fail closed, so this is
        # an error whether or not encryption is configured now
        # (keys switched off over encrypted rows land here too).
        alerts.append({"event": "encryption_invalid_rows",
                       "level": "error", "count": undecryptable})
    return [sanitize(alert) for alert in alerts]


def _https_transport(url: str, payload: dict, seconds: float = 5.0):
    from common import (NoRedirect, assert_public_http_url,
                        verified_ssl_context)
    # Same outbound policy as the JWKS fetch: HTTPS to a public host
    # only, redirects never followed (a webhook 3xx must not bounce
    # the POST -- payload included -- into the internal network),
    # final URL revalidated before the status is trusted.
    parsed = assert_public_http_url(url)
    if parsed.scheme != "https":
        raise ValueError("webhook must be https")
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(
        NoRedirect(),
        urllib.request.HTTPSHandler(context=verified_ssl_context()))
    with opener.open(request, timeout=seconds) as response:
        final = assert_public_http_url(response.geturl())
        if final.scheme != "https":
            raise ValueError("webhook must be https")
        return response.status


class AlertDispatcher:
    """Cooldown-deduped webhook dispatch; off unless configured."""

    def __init__(self, webhook_url: str = "", transport=None,
                 clock=time.monotonic):
        self.webhook_url = webhook_url or ""
        self._transport = transport or _https_transport
        self._clock = clock
        self._sent: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.webhook_url)

    def dispatch(self, alerts: list[dict]) -> dict:
        """Send new alerts; returns {sent, suppressed, failed}.

        With no webhook configured nothing leaves the process:
        alerts are logged and counted as suppressed-by-default.
        """
        result = {"sent": 0, "suppressed": 0, "failed": 0}
        now = self._clock()
        for alert in alerts:
            payload = sanitize(alert)
            log_event(payload.get("event", "alert"),
                      payload.get("level", "warning"),
                      **{key: value for key, value in payload.items()
                         if key not in ("event", "level")})
            if not self.enabled:
                result["suppressed"] += 1
                continue
            key = (f"{payload.get('event')}:{payload.get('threshold')}"
                   f":{payload.get('funding')}")
            if now - self._sent.get(key, -ALERT_COOLDOWN_SECONDS) \
                    < ALERT_COOLDOWN_SECONDS:
                result["suppressed"] += 1
                continue
            try:
                status = self._transport(self.webhook_url, payload)
            except Exception:
                # A dead webhook must not take the worker down or
                # retry in a tight loop; cooldown still applies.
                self._sent[key] = now
                result["failed"] += 1
                continue
            self._sent[key] = now
            if 200 <= int(status) < 300:
                result["sent"] += 1
            else:
                result["failed"] += 1
        return result
