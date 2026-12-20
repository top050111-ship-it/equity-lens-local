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
