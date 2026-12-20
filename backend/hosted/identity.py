"""Verify dispatch-to-API identity with the standard HS256 JWT algorithm."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import re

import jwt

from .settings import Settings, email_address

AUDIENCE = "equity-lens-hosted"
MAX_ASSERTION_SECONDS = 30


@dataclass(frozen=True)
class Identity:
    subject: str
    email: str
    # HMAC of the client IP minted by the gateway, for rate-limit keys.
    # The raw IP never reaches the API or its logs.
    ip_hash: str | None = None


def verify_assertion(header: str | None, method: str, path: str, settings: Settings) -> Identity:
    if not header or not header.startswith("Bearer ") or len(header) > 3000:
        raise ValueError("missing gateway assertion")
    claims = jwt.decode(header[7:], settings.bridge_secret, algorithms=["HS256"], audience=AUDIENCE,
                        issuer=settings.issuer, leeway=2,
                        options={"require": ["sub", "email", "exp", "iat", "iss", "aud", "htm", "path"]})
    issued, expires = claims["iat"], claims["exp"]
    if (type(issued) is not int or type(expires) is not int or not 0 < expires - issued <= MAX_ASSERTION_SECONDS
            or claims["htm"] != method or claims["path"] != path
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,180}", claims["sub"])):
        raise ValueError("invalid gateway assertion")
    ip_hash = claims.get("iph")
    if ip_hash is not None and not (isinstance(ip_hash, str)
                                    and re.fullmatch(r"[0-9a-f]{64}", ip_hash)):
        raise ValueError("invalid gateway assertion")
    return Identity(claims["sub"], email_address(claims["email"]), ip_hash)


def digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


# --- Stage 4: OIDC alternative to Sites header trust ---------------
# Default off. When enabled, a browser-held ID token (RS256, verified
# against the configured issuer's JWKS) is accepted as an alternative
# identity source feeding the exact same invite/session/owner
# isolation flow. It never replaces those checks: an OIDC identity
# without an invite or session gets nothing, same as a Sites one.
# Subjects are namespaced by a hash of the FULL issuer URL
# ("oidc:<sha256(issuer)[:16]>:<sub>") so an OIDC subject can
# never collide with a Sites subject, nor with the same sub from
# a different issuer sharing a host (different tenant/path/port).
# Migration: accounts created under the earlier host-only
# namespace ("oidc:<host>:<sub>") will not match the new subject;
# the email-uniqueness guard then refuses a duplicate account
# (403) instead of silently merging. The operator must rewrite
# those accounts.subject rows to the new namespace (same sub)
# before enabling this build, or delete/re-invite the account.
# See the runbook OIDC section.
# Fail-closed: wrong issuer/audience/signature/expiry, an unverified
# email, an unknown kid after one JWKS refresh, or any fetch error
# all reject. HS256 tokens are never accepted here (algorithm
# confusion), and the bridge secret is never an OIDC key.
OIDC_MAX_TOKEN_SECONDS = 3600
_JWKS_CACHE: dict = {}
_JWKS_TTL_SECONDS = 600


def _fetch_jwks(url: str) -> dict:
    import json as _json
    import urllib.request
    from common import (NoRedirect, assert_public_http_url,
                        verified_ssl_context)
    # Same outbound policy as every collector: HTTPS to a public
    # host only, redirects never followed (a 3xx is an error, so a
    # JWKS endpoint cannot bounce the fetch into the internal
    # network), and the final URL is revalidated before reading.
    parsed = assert_public_http_url(url)
    if parsed.scheme != "https":
        raise ValueError("jwks must be https")
    request = urllib.request.Request(
        url, headers={"Accept": "application/json"}, method="GET")
    opener = urllib.request.build_opener(
        NoRedirect(),
        urllib.request.HTTPSHandler(context=verified_ssl_context()))
    with opener.open(request, timeout=5) as response:
        final = assert_public_http_url(response.geturl())
        if final.scheme != "https":
            raise ValueError("jwks must be https")
        raw = response.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise ValueError("jwks too large")
    document = _json.loads(raw)
    if not isinstance(document, dict) or not isinstance(
            document.get("keys"), list):
        raise ValueError("invalid jwks")
    return document


def _oidc_key(settings: Settings, kid: str, fetcher, now: float):
    cached = _JWKS_CACHE.get(settings.oidc_jwks_url)
    for attempt in (0, 1):
        if cached is None or now - cached[0] > _JWKS_TTL_SECONDS \
                or attempt:
            document = fetcher(settings.oidc_jwks_url)
            cached = (now, document)
            _JWKS_CACHE[settings.oidc_jwks_url] = cached
        for jwk in cached[1].get("keys", []):
            if isinstance(jwk, dict) and jwk.get("kid") == kid \
                    and jwk.get("kty") == "RSA":
                return jwt.algorithms.RSAAlgorithm.from_jwk(jwk)
        # Unknown kid: refresh once (key rotation), then fail.
    raise ValueError("unknown oidc signing key")


def verify_oidc_token(token: str, settings: Settings, *,
                      fetcher=None, now: float | None = None,
                      expected_nonce: str | None = None) -> Identity:
    """Verify an RS256 ID token; raise ValueError on any failure.

    Error contract: EVERY failure -- malformed token, bad
    signature/claims, unknown kid, and JWKS fetch/parse outages --
    is a ValueError, so the API layer maps all of them to
    401 sign_in_required. A dead IdP must never surface as a 500
    (and must never be distinguishable enough to probe the IdP
    through this service). expected_nonce, when the login wiring
    supplies the nonce it sent, must match the token's nonce
    claim exactly; without wiring the nonce is not checked here
    (documented limitation, see runbook).
    """
    import time as _time
    if not settings.oidc_configured or not token or len(token) > 8192:
        raise ValueError("oidc not configured")
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(
                header.get("kid"), str):
            raise ValueError("invalid oidc token header")
        key = _oidc_key(settings, header["kid"], fetcher or _fetch_jwks,
                        _time.time() if now is None else now)
        claims = jwt.decode(
            token, key, algorithms=["RS256"],
            audience=settings.oidc_audience, issuer=settings.oidc_issuer,
            leeway=30,
            options={"require": ["sub", "email", "exp", "iat", "iss",
                                 "aud"]})
    except ValueError:
        raise
    except Exception:
        # JWKS outage, malformed JWK, signature/expiry/audience
        # failures from PyJWT: one fail-closed contract.
        raise ValueError("invalid oidc token") from None
    issued, expires = claims["iat"], claims["exp"]
    if (type(issued) is not int or type(expires) is not int
            or not 0 < expires - issued <= OIDC_MAX_TOKEN_SECONDS
            or claims.get("email_verified") is not True
            or not isinstance(claims["sub"], str)
            or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,128}", claims["sub"])
            or expected_nonce is not None
            and claims.get("nonce") != expected_nonce):
        raise ValueError("invalid oidc claims")
    namespace = sha256(settings.oidc_issuer.encode("utf-8")).hexdigest()[:16]
    return Identity(f"oidc:{namespace}:{claims['sub']}",
                    email_address(claims["email"]), None)


def verify_any(header: str | None, method: str, path: str,
               settings: Settings, *, oidc_fetcher=None) -> Identity:
    """Sites assertion first; OIDC only when enabled and RS256.

    The unverified header only selects the verifier; each verifier
    fully checks its own token. An HS256 token can never reach the
    OIDC path and an RS256 token can never reach the bridge path.
    """
    if settings.oidc_configured and header \
            and header.startswith("Bearer ") and len(header) <= 8192:
        try:
            algorithm = jwt.get_unverified_header(header[7:]).get("alg")
        except Exception:
            algorithm = None
        if algorithm == "RS256":
            return verify_oidc_token(header[7:], settings,
                                     fetcher=oidc_fetcher)
    return verify_assertion(header, method, path, settings)
