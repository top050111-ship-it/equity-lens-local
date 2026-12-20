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
    # Summary ceiling covers the stage 2 real provider worst case:
    # 2048 input + 512 output tokens at gpt-5.4-mini Standard rates
    # ($0.75/$4.50 per 1M) with the 10% regional-endpoint uplift is
    # 4_224 micro-USD; 4_500 keeps headroom without loosening quotas.
    "summary": JobLimits(1, 2048, 512, 4_500, 30),
    # Stage 3: no owner-supplied local real-report cost/time
    # measurements exist yet, so the pre-existing conservative deep
    # ceilings are kept unchanged (never raised on a guess; the
    # measurement procedure and the quality/quota trade-off table
    # are in the runbook). At gpt-5.4-mini list rates the token
    # ceilings alone would price to 201_000 micro-USD, so the
    # 150_000 reservation is the binding hard cap: per-call quotes
    # must fit the remaining hold, and a breach disables AI.
    "deep": JobLimits(36, 160_000, 18_000, 150_000, 180),
}
DEEP_SYMBOLS = 8
DEEP_SOURCES = 40
# Stage 3 price sources the operator may explicitly enable. Yahoo
# and Naver publish no automated-collection/redistribution grant
# for this use (see runbook), so price fetching stays off until
# the operator turns it on and accepts that terms risk; Nasdaq is
# the same class of unofficial endpoint. SEC/DART are official
# APIs with their own activation below.
PRICE_PROVIDERS = frozenset({"yahoo", "naver", "nasdaq"})
# OpenDART documents a request limit that generally trips at
# 20_000 requests/day (status 020); the hosted default stops well
# before it so one operator key shared by every account cannot be
# exhausted by invitees. The operator may raise it in settings
# after confirming their key's actual limit.
DART_DAILY_LIMIT_DEFAULT = 5_000
# Stage 2: exactly one real provider/model pair is approved, so its
# pricing, tokenizer and retention terms are the ones in the runbook.
# The key is read only from platform secret settings, never the repo
# or the browser. Regional endpoints are the documented OpenAI data
# residency hosts; anything else is rejected so the key cannot be
# pointed at an arbitrary origin.
PROVIDER_MODELS = {"openai": frozenset({"gpt-5.4-mini"})}
PROVIDER_BASE_URLS = frozenset({
    "https://api.openai.com", "https://us.api.openai.com",
    "https://eu.api.openai.com", "https://au.api.openai.com",
    "https://jp.api.openai.com", "https://in.api.openai.com",
    "https://ae.api.openai.com", "https://ca.api.openai.com",
    "https://sg.api.openai.com", "https://kr.api.openai.com",
    "https://gb.api.openai.com",
})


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
    # Stage 2 real provider. The key is excluded from reprs; an
    # empty key means the provider gate stays closed.
    provider_model: str = ""
    provider_api_key: str = field(default="", repr=False)
    provider_base_url: str = "https://api.openai.com"
    # Stage 3 deep + real-data gates. Every one defaults closed:
    # configuring the summary provider never enables deep analysis
    # or any external data source by itself. Deep on the real
    # provider additionally needs the per-account deep_allowed
    # permission and the owner AI switch (selective opening).
    deep_provider_enabled: bool = False
    sec_enabled: bool = False
    sec_contact: str = field(default="", repr=False)
    dart_enabled: bool = False
    dart_api_key: str = field(default="", repr=False)
    dart_daily_limit: int = DART_DAILY_LIMIT_DEFAULT
    price_enabled: bool = False
    price_providers: frozenset[str] = frozenset()

    @property
    def sec_configured(self) -> bool:
        return self.sec_enabled and bool(self.sec_contact)

    @property
    def dart_configured(self) -> bool:
        return self.dart_enabled and bool(self.dart_api_key)

    @property
    def price_configured(self) -> bool:
        return self.price_enabled and bool(self.price_providers)

    @property
    def provider_configured(self) -> bool:
        """First half of the AI double gate (owner switch is second).

        mock is synthetic-only; openai needs the approved model and
        an operator key from platform secrets. disabled never opens.
        """
        if self.provider == "mock":
            return True
        return (self.provider == "openai"
                and self.provider_model in PROVIDER_MODELS["openai"]
                and bool(self.provider_api_key)
                and self.provider_base_url in PROVIDER_BASE_URLS)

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
        if environment not in {"local", "staging", "production"} or provider not in {"disabled", "mock", "openai"}:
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
        if environment == "local" and provider == "openai":
            raise ValueError("local synthetic mode cannot use a real provider")
        if environment == "production" and provider == "mock":
            raise ValueError("production AI has no approved provider")
        # Stage 2 double gate, first half: a real provider is only
        # configured with the approved model, an operator key from
        # platform secrets, and a documented endpoint. The owner AI
        # switch (service_control.ai_enabled) is the second half and
        # starts off; configuring the provider never enables AI.
        provider_model = os.getenv("EQUITY_HOSTED_PROVIDER_MODEL", "")
        provider_key = os.getenv("EQUITY_HOSTED_PROVIDER_API_KEY", "")
        provider_base_url = os.getenv(
            "EQUITY_HOSTED_PROVIDER_BASE_URL", "https://api.openai.com")
        if provider == "openai" and (
                provider_model not in PROVIDER_MODELS["openai"]
                or not provider_key
                or provider_base_url not in PROVIDER_BASE_URLS):
            raise ValueError("real provider is not fully configured")
        if provider != "openai":
            # A stray key must not quietly arm a later provider flip
            # in the same process; it is dropped, not stored.
            provider_model = provider_key = ""
            provider_base_url = "https://api.openai.com"

        def flag(name):
            value = os.getenv("EQUITY_HOSTED_" + name, "").strip().lower()
            if value in ("", "0", "false", "no"):
                return False
            if value in ("1", "true", "yes"):
                return True
            raise ValueError("invalid hosted flag " + name)

        # Stage 3 gates, each explicit and default-closed. Local
        # synthetic mode may not reach real data sources either:
        # its accounts and fixtures must never trigger live SEC,
        # DART or price requests.
        deep_provider_enabled = flag("DEEP_PROVIDER_ENABLED")
        sec_enabled = flag("SEC_ENABLED")
        dart_enabled = flag("DART_ENABLED")
        price_enabled = flag("PRICE_ENABLED")
        if environment == "local" and (sec_enabled or dart_enabled
                                       or price_enabled):
            raise ValueError(
                "local synthetic mode cannot use real data sources")
        if deep_provider_enabled and provider != "openai":
            # Deep on the mock is already synthetic-only; the flag
            # exists solely to open deep on the real provider, so
            # setting it without that provider is a configuration
            # error worth surfacing, not silently ignoring.
            raise ValueError(
                "deep provider gate requires the real provider")
        sec_contact = os.getenv("EQUITY_HOSTED_SEC_CONTACT", "").strip()
        if sec_enabled:
            # SEC fair access requires a declared User-Agent with a
            # real contact email; without one requests get 403.
            sec_contact = email_address(sec_contact)
        else:
            sec_contact = ""
        dart_key = os.getenv("EQUITY_HOSTED_DART_API_KEY", "").strip()
        if dart_enabled:
            if not dart_key or any(char.isspace() for char in dart_key):
                raise ValueError("DART operator key is not configured")
        else:
            dart_key = ""
        price_providers = frozenset(
            value.strip().lower() for value in os.getenv(
                "EQUITY_HOSTED_PRICE_PROVIDERS", "").split(",")
            if value.strip())
        if price_enabled:
            if not price_providers or not price_providers <= PRICE_PROVIDERS:
                raise ValueError("price providers are not configured")
        else:
            price_providers = frozenset()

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
                   limit("MAX_SESSIONS_PER_ACCOUNT", 5, 50),
                   provider_model=provider_model,
                   provider_api_key=provider_key,
                   provider_base_url=provider_base_url,
                   deep_provider_enabled=deep_provider_enabled,
                   sec_enabled=sec_enabled, sec_contact=sec_contact,
                   dart_enabled=dart_enabled, dart_api_key=dart_key,
                   dart_daily_limit=limit(
                       "DART_DAILY_LIMIT", DART_DAILY_LIMIT_DEFAULT, 20_000),
                   price_enabled=price_enabled,
                   price_providers=price_providers)
