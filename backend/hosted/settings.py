"""Host settings are explicit and independent of the local application's .env."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
from urllib.parse import parse_qs, urlsplit

EMAIL = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}$")
SESSION_TTL = 8 * 3600
INVITE_TTL = 24 * 3600


def email_address(value: str) -> str:
    email = value.strip().lower()
    if len(email) > 254 or not EMAIL.fullmatch(email):
        raise ValueError("invalid email")
    return email


@dataclass(frozen=True)
class JobLimits:
    calls: int
    input_tokens: int
    output_tokens: int
    maximum_micro_usd: int
    seconds: int


POLICIES = {
    "summary": JobLimits(1, 2048, 512, 2_000, 30),
    "deep": JobLimits(36, 160_000, 18_000, 150_000, 180),
}
DEEP_SYMBOLS = 8
DEEP_SOURCES = 40


@dataclass(frozen=True)
class Settings:
    environment: str
    database_url: str = field(repr=False)
    issuer: str
    bridge_secret: str = field(repr=False)
    admin_emails: frozenset[str] = field(repr=False)
    provider: str = "disabled"
    account_daily_jobs: int = 4
    account_monthly_jobs: int = 30
    account_daily_micro_usd: int = 450_000
    account_monthly_micro_usd: int = 2_500_000
    global_daily_micro_usd: int = 2_000_000
    global_monthly_micro_usd: int = 10_000_000
    concurrency: int = 2
    # Hardening defaults (PR 4): bounded DB pool/timeouts, a per-account
    # session cap, and progressive-delay attempt limiting. The delay
    # cap is a ceiling on waiting, never a lockout.
    db_pool_size: int = 5
    db_pool_timeout_seconds: int = 10
    db_statement_timeout_ms: int = 15_000
    max_sessions_per_account: int = 5
    attempt_delay_cap_seconds: float = 8.0

    @property
    def cookie_name(self) -> str:
        return "equity_dev_session" if self.environment == "local" else "__Host-equity_session"

    @classmethod
    def from_env(cls) -> Settings:
        environment = os.getenv("EQUITY_HOSTED_ENV", "production")
        database_url = os.environ["EQUITY_HOSTED_DATABASE_URL"]
        secret = os.environ["EQUITY_SITES_BRIDGE_SECRET"]
        issuer = os.environ["EQUITY_SITES_ISSUER"]
        provider = os.getenv("EQUITY_HOSTED_PROVIDER", "disabled")
        if environment not in {"local", "staging", "production"} or provider not in {"disabled", "mock"}:
            raise ValueError("invalid hosted environment or provider")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", secret):
            raise ValueError("invalid Sites bridge secret")
        if environment != "local":
            site = urlsplit(issuer)
            if (site.scheme != "https" or not site.hostname or site.username or site.password
                    or site.path or site.query or site.fragment):
                raise ValueError("Sites issuer must be an HTTPS origin")
            if not database_url.startswith("postgresql+psycopg://"):
                raise ValueError("hosted staging and production require PostgreSQL")
            if parse_qs(urlsplit(database_url).query).get("sslmode") != ["verify-full"]:
                raise ValueError("hosted PostgreSQL requires TLS hostname verification")
        elif issuer != "urn:equity-lens:synthetic":
            raise ValueError("local mode requires the synthetic issuer")
        if environment == "production" and provider != "disabled":
            raise ValueError("production AI has no approved provider")

        def limit(name, default, maximum=100_000_000):
            value = int(os.getenv("EQUITY_HOSTED_" + name, str(default)))
            if not 1 <= value <= maximum:
                raise ValueError("invalid hosted limit")
            return value

        admins = frozenset(email_address(value) for value in
                           os.getenv("EQUITY_HOSTED_ADMINS", "").split(",") if value.strip())
        return cls(environment, database_url, issuer, secret, admins, provider,
                   limit("ACCOUNT_DAY_JOBS", 4, 100), limit("ACCOUNT_MONTH_JOBS", 30, 500),
                   limit("ACCOUNT_DAY_MICRO_USD", 450_000), limit("ACCOUNT_MONTH_MICRO_USD", 2_500_000),
                   limit("GLOBAL_DAY_MICRO_USD", 2_000_000), limit("GLOBAL_MONTH_MICRO_USD", 10_000_000),
                   limit("CONCURRENCY", 2, 8),
                   limit("DB_POOL_SIZE", 5, 50), limit("DB_POOL_TIMEOUT_SECONDS", 10, 120),
                   limit("DB_STATEMENT_TIMEOUT_MS", 15_000, 300_000),
                   limit("MAX_SESSIONS_PER_ACCOUNT", 5, 50))
