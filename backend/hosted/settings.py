"""Host settings are explicit and independent of the local application's .env."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
from urllib.parse import parse_qs, urlsplit

from common import assert_public_http_url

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
    # FRED macro collection (operator key). Same default-closed
    # gate shape as DART; a user's own FRED key (data BYOK below)
    # takes priority over this operator key at collection time.
    fred_enabled: bool = False
    fred_api_key: str = field(default="", repr=False)
    price_enabled: bool = False
    price_providers: frozenset[str] = frozenset()
    # Stage 4 gates, every one default-closed or safe-by-default.
    # Encryption: configuring keys turns it ON for new writes (no
    # separate enable flag to forget); no keys keeps the legacy
    # plaintext behaviour the terms describe. require_encryption
    # makes a missing keyring a startup failure instead.
    encryption_keys: str = field(default="", repr=False)
    encryption_active_key: str = ""
    require_encryption: bool = False
    # BYOK: users may fund AI jobs with their own provider key.
    # Off by default; requires encryption (keys are never stored
    # in plaintext) and never mixes with the operator ledger.
    byok_enabled: bool = False
    # Data BYOK: users may register their own FRED/OpenDART keys
    # for report collection (separate from model BYOK above, so
    # the operator-funded model lane can stay the only AI path
    # while data keys are user-supplied). Off by default;
    # requires encryption exactly like model BYOK. Turning it on
    # is an owner decision documented in the runbook: encryption
    # keys + EQUITY_HOSTED_DATA_BYOK_ENABLED=1.
    data_byok_enabled: bool = False
    # OIDC alternative to Sites header trust. Off by default; when
    # on, RS256 ID tokens from exactly this issuer/audience are
    # accepted alongside (not instead of) gateway assertions.
    oidc_enabled: bool = False
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""
    oidc_origin: str = ""
    # Alert webhook: empty (default) means alerts never leave the
    # process; they are computed for the admin screen/log only.
    alert_webhook_url: str = field(default="", repr=False)

    @property
    def keyring(self):
        from .crypto import Keyring, parse_keyring
        if not self.encryption_keys:
            return Keyring()
        return Keyring(parse_keyring(self.encryption_keys),
                       self.encryption_active_key)

    @property
    def encryption_configured(self) -> bool:
        return bool(self.encryption_keys and self.encryption_active_key)

    @property
    def oidc_configured(self) -> bool:
        return bool(self.oidc_enabled and self.oidc_issuer
                    and self.oidc_audience and self.oidc_jwks_url)

    @property
    def sec_configured(self) -> bool:
        return self.sec_enabled and bool(self.sec_contact)

    @property
    def dart_configured(self) -> bool:
        return self.dart_enabled and bool(self.dart_api_key)

    @property
    def fred_configured(self) -> bool:
        return self.fred_enabled and bool(self.fred_api_key)

    @property
    def data_byok_configured(self) -> bool:
        return self.data_byok_enabled and self.encryption_configured

    @property
    def price_configured(self) -> bool:
        return self.price_enabled and bool(self.price_providers)

    @property
    def byok_configured(self) -> bool:
        """BYOK half of the AI gate: no operator key required.

        A BYOK-only deployment ("사용자 부담만 허용") is a valid
        configuration: provider kind/model/endpoint are pinned as
        for the operator path and encryption is mandatory, but the
        operator key may be absent. Operator-funded jobs then stay
        closed because provider_configured remains False.
        """
        if not (self.byok_enabled and self.encryption_configured):
            return False
        if self.provider == "mock":
            return True
        return (self.provider == "openai"
                and self.provider_model in PROVIDER_MODELS["openai"]
                and self.provider_base_url in PROVIDER_BASE_URLS)

    @property
    def ai_configured(self) -> bool:
        """Either funding source can run (owner switch still gates)."""
        return self.provider_configured or self.byok_configured

    def validate_gates(self) -> None:
        """Reject half-configured stage 3/4 gates, however built.

        Settings.from_env already fails closed, but a directly
        constructed Settings (tests, embeddings, a future launcher)
        must not bypass the same gates: create_app calls this.
        Deliberately NOT checked here: environment/provider-shape
        rules (local synthetic vs production, PostgreSQL/TLS,
        issuer origin) stay with from_env, and an openai provider
        without any key or BYOK stays constructible so the admin
        screen can show "not configured" and refuse the AI switch
        instead of crashing at startup.
        """
        if self.provider not in {"disabled", "mock", "openai"}:
            raise ValueError("invalid hosted provider")
        if self.provider == "openai" and (
                self.provider_model
                and self.provider_model not in PROVIDER_MODELS["openai"]
                or self.provider_base_url not in PROVIDER_BASE_URLS):
            raise ValueError("real provider is not fully configured")
        if self.deep_provider_enabled and self.provider != "openai":
            raise ValueError(
                "deep provider gate requires the real provider")
        if self.sec_enabled and not self.sec_contact:
            raise ValueError("SEC contact is not configured")
        if self.dart_enabled and (not self.dart_api_key or any(
                char.isspace() for char in self.dart_api_key)):
            raise ValueError("DART operator key is not configured")
        if self.fred_enabled and (not self.fred_api_key or any(
                char.isspace() for char in self.fred_api_key)):
            raise ValueError("FRED operator key is not configured")
        if self.price_enabled and (
                not self.price_providers
                or not self.price_providers <= PRICE_PROVIDERS):
            raise ValueError("price providers are not configured")
        if self.encryption_keys:
            from .crypto import parse_keyring
            if self.encryption_active_key not in parse_keyring(
                    self.encryption_keys):
                raise ValueError("active encryption key is not configured")
        elif self.encryption_active_key or self.require_encryption:
            raise ValueError("encryption is required but no keys are set")
        if self.byok_enabled:
            if not self.encryption_keys:
                raise ValueError("BYOK requires encryption keys")
            if self.provider not in ("openai", "mock"):
                raise ValueError("BYOK requires a configured provider kind")
            if self.provider == "openai" and (
                    self.provider_model not in PROVIDER_MODELS["openai"]
                    or self.provider_base_url not in PROVIDER_BASE_URLS):
                raise ValueError("BYOK provider is not fully configured")
        if self.data_byok_enabled and not self.encryption_keys:
            raise ValueError("data BYOK requires encryption keys")
        if self.oidc_enabled:
            for value in (self.oidc_issuer, self.oidc_jwks_url):
                url = urlsplit(value)
                if (url.scheme != "https" or not url.hostname
                        or url.username or url.password):
                    raise ValueError("OIDC endpoints must be HTTPS URLs")
                # A configured endpoint must not point at loopback /
                # private / link-local space (SSRF into the hosting
                # network); literal spellings are checked here and
                # again at fetch time, redirects are never followed.
                assert_public_http_url(value)
            if not self.oidc_audience or len(self.oidc_audience) > 200:
                raise ValueError("OIDC audience is not configured")
            if self.oidc_origin:
                url = urlsplit(self.oidc_origin)
                if (url.scheme != "https" or not url.hostname or url.path
                        or url.query or url.fragment):
                    raise ValueError("OIDC origin must be an HTTPS origin")
        if self.alert_webhook_url:
            url = urlsplit(self.alert_webhook_url)
            if (url.scheme != "https" or not url.hostname
                    or url.username or url.password):
                raise ValueError("alert webhook must be an HTTPS URL")
            assert_public_http_url(self.alert_webhook_url)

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
        def flag(name):
            value = os.getenv("EQUITY_HOSTED_" + name, "").strip().lower()
            if value in ("", "0", "false", "no"):
                return False
            if value in ("1", "true", "yes"):
                return True
            raise ValueError("invalid hosted flag " + name)

        # Stage 2 double gate, first half: a real provider is only
        # configured with the approved model, an operator key from
        # platform secrets, and a documented endpoint. The owner AI
        # switch (service_control.ai_enabled) is the second half and
        # starts off; configuring the provider never enables AI.
        # BYOK-only is the one exception to the operator key: with
        # BYOK enabled (and encryption, checked below) the operator
        # key may be absent and operator-funded jobs stay closed.
        byok_requested = flag("BYOK_ENABLED")
        provider_model = os.getenv("EQUITY_HOSTED_PROVIDER_MODEL", "")
        provider_key = os.getenv("EQUITY_HOSTED_PROVIDER_API_KEY", "")
        provider_base_url = os.getenv(
            "EQUITY_HOSTED_PROVIDER_BASE_URL", "https://api.openai.com")
        if provider == "openai" and (
                provider_model not in PROVIDER_MODELS["openai"]
                or not provider_key and not byok_requested
                or provider_base_url not in PROVIDER_BASE_URLS):
            raise ValueError("real provider is not fully configured")
        if provider != "openai":
            # A stray key must not quietly arm a later provider flip
            # in the same process; it is dropped, not stored.
            provider_model = provider_key = ""
            provider_base_url = "https://api.openai.com"

        # Stage 3 gates, each explicit and default-closed. Local
        # synthetic mode may not reach real data sources either:
        # its accounts and fixtures must never trigger live SEC,
        # DART or price requests.
        deep_provider_enabled = flag("DEEP_PROVIDER_ENABLED")
        sec_enabled = flag("SEC_ENABLED")
        dart_enabled = flag("DART_ENABLED")
        fred_enabled = flag("FRED_ENABLED")
        price_enabled = flag("PRICE_ENABLED")
        if environment == "local" and (sec_enabled or dart_enabled
                                       or fred_enabled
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
        fred_key = os.getenv("EQUITY_HOSTED_FRED_API_KEY", "").strip()
        if fred_enabled:
            if not fred_key or any(char.isspace() for char in fred_key):
                raise ValueError("FRED operator key is not configured")
        else:
            fred_key = ""
        price_providers = frozenset(
            value.strip().lower() for value in os.getenv(
                "EQUITY_HOSTED_PRICE_PROVIDERS", "").split(",")
            if value.strip())
        if price_enabled:
            if not price_providers or not price_providers <= PRICE_PROVIDERS:
                raise ValueError("price providers are not configured")
        else:
            price_providers = frozenset()

        # Stage 4 configuration. Fail closed on half-configured
        # gates: a typo must surface at startup, not silently
        # disable encryption/BYOK/OIDC or point alerts elsewhere.
        from .crypto import parse_keyring
        encryption_keys = os.getenv("EQUITY_HOSTED_ENCRYPTION_KEYS", "").strip()
        encryption_active = os.getenv(
            "EQUITY_HOSTED_ENCRYPTION_ACTIVE_KEY", "").strip()
        require_encryption = flag("REQUIRE_ENCRYPTION")
        if encryption_keys:
            keyring = parse_keyring(encryption_keys)
            if encryption_active not in keyring:
                raise ValueError("active encryption key is not configured")
        elif encryption_active or require_encryption:
            raise ValueError("encryption is required but no keys are set")
        byok_enabled = byok_requested
        if byok_enabled and not encryption_keys:
            # User keys at rest without encryption is not an option.
            raise ValueError("BYOK requires encryption keys")
        if byok_enabled and provider == "disabled":
            raise ValueError("BYOK requires a configured provider kind")
        data_byok_enabled = flag("DATA_BYOK_ENABLED")
        if environment == "local" and data_byok_enabled:
            # Local is synthetic-only: registering/decrypting a
            # real FRED/OpenDART key there could never be used
            # (SyntheticMarket never touches it), so refuse the
            # configuration instead of storing a live credential
            # for nothing. Same rule as the real-source gates
            # above; staging/production are unaffected.
            raise ValueError(
                "local synthetic mode cannot use data BYOK")
        if data_byok_enabled and not encryption_keys:
            # User data keys at rest without encryption is not an
            # option, exactly like model BYOK.
            raise ValueError("data BYOK requires encryption keys")
        oidc_enabled = flag("OIDC_ENABLED")
        oidc_issuer = os.getenv("EQUITY_HOSTED_OIDC_ISSUER", "").strip()
        oidc_audience = os.getenv("EQUITY_HOSTED_OIDC_AUDIENCE", "").strip()
        oidc_jwks = os.getenv("EQUITY_HOSTED_OIDC_JWKS_URL", "").strip()
        oidc_origin = os.getenv("EQUITY_HOSTED_OIDC_ORIGIN", "").strip()
        if oidc_enabled:
            for value in (oidc_issuer, oidc_jwks):
                url = urlsplit(value)
                if (url.scheme != "https" or not url.hostname
                        or url.username or url.password):
                    raise ValueError("OIDC endpoints must be HTTPS URLs")
            if not oidc_audience or len(oidc_audience) > 200:
                raise ValueError("OIDC audience is not configured")
            if oidc_origin:
                url = urlsplit(oidc_origin)
                if (url.scheme != "https" or not url.hostname or url.path
                        or url.query or url.fragment):
                    raise ValueError("OIDC origin must be an HTTPS origin")
        else:
            oidc_issuer = oidc_audience = oidc_jwks = oidc_origin = ""
        alert_webhook = os.getenv(
            "EQUITY_HOSTED_ALERT_WEBHOOK_URL", "").strip()
        if alert_webhook:
            url = urlsplit(alert_webhook)
            if (url.scheme != "https" or not url.hostname
                    or url.username or url.password):
                raise ValueError("alert webhook must be an HTTPS URL")

        def limit(name, default, maximum=100_000_000):
            value = int(os.getenv("EQUITY_HOSTED_" + name, str(default)))
            if not 1 <= value <= maximum:
                raise ValueError("invalid hosted limit")
            return value

        admins = frozenset(email_address(value) for value in
                           os.getenv("EQUITY_HOSTED_ADMINS", "").split(",") if value.strip())
        settings = cls(environment, database_url, issuer, secret, admins, provider,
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
                   fred_enabled=fred_enabled, fred_api_key=fred_key,
                   price_enabled=price_enabled,
                   price_providers=price_providers,
                   encryption_keys=encryption_keys,
                   encryption_active_key=encryption_active,
                   require_encryption=require_encryption,
                   byok_enabled=byok_enabled,
                   data_byok_enabled=data_byok_enabled,
                   oidc_enabled=oidc_enabled, oidc_issuer=oidc_issuer,
                   oidc_audience=oidc_audience, oidc_jwks_url=oidc_jwks,
                   oidc_origin=oidc_origin,
                   alert_webhook_url=alert_webhook)
        settings.validate_gates()
        return settings
