"""Owner authentication for an HTTPS-hosted Equity Lens instance."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import os
import re
import secrets
import time
from urllib.parse import urlsplit


COOKIE = '__Host-equity_session'
SESSION_SECONDS = 8 * 60 * 60


@dataclass(frozen=True, repr=False)
class WebAccess:
    origin: str
    key: bytes

    @classmethod
    def from_environment(cls):
        origin = os.environ.get('EQUITY_WEB_ORIGIN', '').rstrip('/')
        parsed = urlsplit(origin)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment or origin != 'https://' + parsed.netloc):
            raise RuntimeError('EQUITY_WEB_ORIGIN must be the HTTPS site origin')
        password = os.environ.get('EQUITY_WEB_PASSWORD', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', password):
            raise RuntimeError('Set EQUITY_WEB_PASSWORD to a random URL-safe token of 32 to 128 characters')
        return cls(origin, cls.password_key(password))

    @staticmethod
    def password_key(password):
        return hashlib.sha256(password.encode('utf-8')).digest()

    def accepts(self, password):
        return password.isascii() and hmac.compare_digest(self.password_key(password), self.key)

    def signature(self, value):
        return hmac.new(self.key, ('equity-web-session:' + value).encode('utf-8'), 'sha256').hexdigest()

    def session(self):
        value = str(int(time.time()) + SESSION_SECONDS) + '.' + secrets.token_urlsafe(24)
        return value + '.' + self.signature(value)

    def authenticated(self, cookie):
        if not cookie or len(cookie) > 128 or not cookie.isascii():
            return False
        value, sep, signature = cookie.rpartition('.')
        expires, _, nonce = value.partition('.')
        return bool(sep and nonce and expires.isdecimal() and 0 < int(expires) - int(time.time()) <= SESSION_SECONDS
                    and hmac.compare_digest(signature, self.signature(value)))
