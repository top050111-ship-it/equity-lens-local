"""Stage 3 shared public-data collection: global spacing, shared cache.

One DB-backed request clock per provider is shared by every API
and worker process, so fair-access spacing holds across the whole
deployment, not per process. The shared cache stores only the
public original payload, its collection time and its
credential-free source -- never an account id, email, portfolio
or analysis result. An expired entry is never silently substituted
for a failed live request: the failure surfaces and the report
goes partial with the reason named.

Live behaviour is unverified: development used synthetic
transports only, and every source stays disabled until the
operator enables it in settings.

Data BYOK attribution: a payload fetched with one account's own
FRED/OpenDART key enters this same shared cache, keyed by the
credential-free source identity (``_sanitized`` strips
``api_key``/``crtfc_key``) with no owner, account or key
attribution stored. That is deliberate and safe only because the
cached payload is the public original -- byte-identical whoever's
key fetched it, containing nothing about the fetching account.
What must never cross accounts (portfolio, analysis, the key
itself) is never written here. The global spacing and the DART
daily counter likewise stay global whichever key paid for the
request, so one account's key cannot be used to burst past the
deployment-wide fair-access budget or exhaust it unnoticed.

Cache-hit honesty (F1): the shared public-original cache is
served regardless of key validity -- a warm entry is a hit even
for an account with no key at all (cache-only, never a live
request) and even when the account's own registered key would
be rejected live. That must not silently imply the key works:
the adapter records cache hits vs live successes per provider
so collection can warn that a registered key went unverified
when everything came from cache, and the terms (section 9)
disclose the cache exception, including cache-only reuse
without any key.
"""
from __future__ import annotations

from datetime import datetime, timezone
from inspect import Parameter, signature
from zoneinfo import ZoneInfo
import hashlib
import json
import re
import threading
import time
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from sqlalchemy import delete, insert, select, text, update

from common import NetworkError, request
from official_sources import OfficialError
from .settings import email_address
from .store import PUBLIC_CACHE, PUBLIC_RATE, PUBLIC_USAGE, Store, epoch

# Minimum milliseconds between live request *starts*, deployment-wide.
# SEC fair access caps automated access at 10 requests/second in
# total with a declared User-Agent; 250ms keeps this service at a
# quarter of that. DART and the price endpoints mirror the local
# process gate intervals (common._PROVIDER_INTERVALS).
GAP_MS = {"SEC": 250, "DART": 600, "FRED": 350, "yahoo": 350,
          "naver": 350, "nasdaq": 500}
# Longest a caller waits for its reserved slot. Beyond this the
# provider queue is saturated and the collection goes partial
# instead of holding a job lease hostage.
MAX_SLOT_WAIT_SECONDS = 30.0
# Payloads larger than this are returned live but not cached, so a
# single huge filing cannot bloat the shared store. The hosted live
# cap (16MB in get/fetch_live) is deliberately below the local
# collector's 40MB: hosted memory/DB are shared by every account.
# An 8-16MB payload therefore works live but is refetched next time
# (spacing/budget still apply), and >16MB fails as
# ``*_response_too_large`` partial instead of invalid_response.
MAX_CACHE_BYTES = 8 * 1024 * 1024
_SENSITIVE_PARAMS = frozenset({"crtfc_key", "api_key"})
# In-process duplicate suppression for one cache key. Separate worker
# processes can still race the same miss; that residual duplicate is
# bounded by the global spacing/daily budget below and is documented
# in the runbook rather than hidden behind a DB claim row that could
# poison the cache if a worker dies mid-fetch.
_KEY_LOCKS = {}
_KEY_LOCKS_GUARD = threading.Lock()


class FeedUnavailable(Exception):
    """A public source could not be collected; ``code`` is safe to show.

    Codes are stable machine labels (``sec_rate_limit``,
    ``dart_daily_limit``, ``yahoo_http_403`` ...). They never carry
    a URL, key, account or symbol.
    """

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _sanitized(url, params):
    """Credential-free source identity for cache keys and storage."""
    target = urlsplit(url)
    public = [(key, value) for key, value in parse_qsl(target.query)
              if key not in _SENSITIVE_PARAMS]
    public += [(key, str(value)) for key, value in sorted(
        (params or {}).items()) if key not in _SENSITIVE_PARAMS]
    return urlunsplit((target.scheme, target.netloc, target.path,
                       urlencode(public), ""))


def _cache_key(provider, source, raw):
    identity = json.dumps([provider, source, raw], sort_keys=True)
    return hashlib.sha256(identity.encode()).hexdigest()


class _KeyLock:
    """Refcounted per-key lock; bounded by keys currently in flight."""

    def __init__(self, key):
        self.key = key
        self.lock = None

    def acquire(self, timeout=None):
        with _KEY_LOCKS_GUARD:
            entry = _KEY_LOCKS.get(self.key)
            if entry is None:
                entry = [threading.Lock(), 0]
                _KEY_LOCKS[self.key] = entry
            entry[1] += 1
            self.lock = entry[0]
        if timeout is None:
            self.lock.acquire()
            return True
        if self.lock.acquire(timeout=max(0.0, timeout)):
            return True
        self._release_ref()
        self.lock = None
        return False

    def _release_ref(self):
        with _KEY_LOCKS_GUARD:
            entry = _KEY_LOCKS.get(self.key)
            if entry is not None:
                entry[1] -= 1
                if entry[1] <= 0:
                    del _KEY_LOCKS[self.key]

    def release(self):
        if self.lock is not None:
            self.lock.release()
            self.lock = None
            self._release_ref()


class SharedPublicCache:
    """DB-backed spacing + shared cache for public originals only.

    ``transport`` matches ``common.request`` and is injectable so
    tests never touch the network. ``sleep`` is injectable for the
    same reason; production sleeps for real, outside any DB
    transaction, until the reserved slot.
    """

    def __init__(self, store: Store, *, transport=request,
                 sleep=time.sleep, now_fn=time.time):
        self.store = store
        self.transport = transport
        self.sleep = sleep
        self.now_fn = now_fn

    # -- global spacing / daily budget ------------------------------
    def _reserve(self, provider, *, daily_limit=None, deadline=None,
                 timeout=20):
        """Claim the next request slot; return seconds to wait.

        Slot allocation and the daily counter move atomically under
        the store write gate, using database time so every process
        shares one clock. A saturated queue, an exhausted daily
        budget, or a slot that cannot finish by ``deadline`` raises
        before anything is consumed. The DART day is derived from
        the database-clock slot instant in Asia/Seoul (the reserved
        send time), not the caller's local clock at reservation
        time, so a slot reserved just before KST midnight for just
        after it counts against the new provider day.
        """
        gap = GAP_MS[provider]
        zone = ZoneInfo("Asia/Seoul") if provider == "DART" else timezone.utc
        with self.store.transaction() as db:
            current_ms = int(db.scalar(text(
                "SELECT EXTRACT(EPOCH FROM clock_timestamp()) * 1000"
                if db.dialect.name == "postgresql" else
                "SELECT (julianday('now') - 2440587.5) * 86400000")))
            next_ms = db.scalar(select(PUBLIC_RATE.c.next_ms).where(
                PUBLIC_RATE.c.provider == provider))
            slot_ms = max(current_ms, next_ms or current_ms)
            wait = (slot_ms - current_ms) / 1000
            if deadline is not None and slot_ms / 1000 + timeout > deadline:
                raise FeedUnavailable(provider.lower() + "_deadline")
            if wait > MAX_SLOT_WAIT_SECONDS:
                raise FeedUnavailable(provider.lower() + "_rate_limit")
            day = datetime.fromtimestamp(
                slot_ms / 1000, zone).date().isoformat()
            if daily_limit is not None:
                used = db.scalar(select(PUBLIC_USAGE.c.requests).where(
                    PUBLIC_USAGE.c.provider == provider,
                    PUBLIC_USAGE.c.day == day))
                if used is not None and used >= daily_limit:
                    raise FeedUnavailable(
                        provider.lower() + "_daily_limit")
                if used is None:
                    db.execute(insert(PUBLIC_USAGE).values(
                        provider=provider, day=day, requests=1))
                else:
                    db.execute(update(PUBLIC_USAGE).where(
                        PUBLIC_USAGE.c.provider == provider,
                        PUBLIC_USAGE.c.day == day).values(
                            requests=PUBLIC_USAGE.c.requests + 1))
            if next_ms is None:
                db.execute(insert(PUBLIC_RATE).values(
                    provider=provider, next_ms=slot_ms + gap))
            else:
                db.execute(update(PUBLIC_RATE).where(
                    PUBLIC_RATE.c.provider == provider).values(
                        next_ms=slot_ms + gap))
            return wait

    # -- cache rows ---------------------------------------------------
    def read(self, key):
        """(fetched_at, expires_at, payload bytes) or None."""
        with self.store.transaction(read_only=True) as db:
            row = db.execute(select(PUBLIC_CACHE).where(
                PUBLIC_CACHE.c.cache_key == key)).mappings().one_or_none()
            if row is None:
                return None
            return (row["fetched_at"], row["expires_at"],
                    bytes(row["payload"]))

    def write(self, key, provider, source, payload: bytes, ttl):
        if len(payload) > MAX_CACHE_BYTES:
            return False
        now = epoch()
        with self.store.transaction() as db:
            existing = db.scalar(select(PUBLIC_CACHE.c.cache_key).where(
                PUBLIC_CACHE.c.cache_key == key))
            values = dict(provider=provider, source=source[:1024],
                          fetched_at=now, expires_at=now + int(ttl),
                          payload=payload)
            if existing is None:
                db.execute(insert(PUBLIC_CACHE).values(
                    cache_key=key, **values))
            else:
                db.execute(update(PUBLIC_CACHE).where(
                    PUBLIC_CACHE.c.cache_key == key).values(**values))
        return True

    def evict(self, key):
        with self.store.transaction() as db:
            db.execute(delete(PUBLIC_CACHE).where(
                PUBLIC_CACHE.c.cache_key == key))

    # -- high-level fetch ---------------------------------------------
    def _cached_value(self, key, raw, validate):
        cached = self.read(key)
        if cached is None:
            return None, False
        fetched_at, expires_at, payload = cached
        if not fetched_at <= epoch() < expires_at:
            return None, False
        try:
            value = payload if raw else json.loads(payload)
            if validate is not None:
                validate(value)
        except (ValueError, FeedUnavailable):
            # Corrupt or poisoned row (for example a DART error body
            # cached before raw validation existed): evict and
            # refetch live so the accurate reason surfaces instead
            # of the error being replayed for the whole TTL.
            self.evict(key)
            return None, False
        return value, True

    def peek(self, provider, url, *, params=None, raw=False,
             validate=None):
        """(value, True) on a warm cache hit, else (None, False).

        Cache-only: never a live request, never spacing/budget.
        This is the no-key path -- an account without any FRED/
        DART key (its own or the operator's) may still reuse a
        public original another collection already cached, as
        disclosed in terms section 9. A miss is the caller's
        named ``*_disabled`` partial, not a fetch.
        """
        source = _sanitized(url, params)
        key = _cache_key(provider, source, raw)
        return self._cached_value(key, raw, validate)

    def get(self, provider, url, *, params=None, headers=None,
            raw=False, ttl=3600, daily_limit=None,
            max_bytes=16_000_000, timeout=20, validate=None,
            deadline=None):
        value, _hit = self.get_with_status(
            provider, url, params=params, headers=headers, raw=raw,
            ttl=ttl, daily_limit=daily_limit, max_bytes=max_bytes,
            timeout=timeout, validate=validate, deadline=deadline)
        return value

    def get_with_status(self, provider, url, *, params=None,
                        headers=None, raw=False, ttl=3600,
                        daily_limit=None, max_bytes=16_000_000,
                        timeout=20, validate=None, deadline=None):
        """(payload, was_cache_hit); failures raise FeedUnavailable.

        ``validate(value)`` runs on cached and live values alike and
        may raise FeedUnavailable (for example a DART error status,
        raw or JSON): an error body is never cached as if it were
        data, a poisoned cached error is evicted and refetched, and
        a daily-limit status reported by the provider itself maps
        to the same partial reason as the local counter. A cache
        hit is free even past ``deadline``; a live fetch must be
        able to finish by it. The hit flag lets callers stay
        honest that a registered key was never exercised when
        everything was served from cache (see module docstring).
        """
        source = _sanitized(url, params)
        key = _cache_key(provider, source, raw)
        value, hit = self._cached_value(key, raw, validate)
        if hit:
            return value, True
        lock = _KeyLock(key)
        wait = None if deadline is None else deadline - self.now_fn()
        if not lock.acquire(wait):
            raise FeedUnavailable(provider.lower() + "_deadline")
        try:
            value, hit = self._cached_value(key, raw, validate)
            if hit:
                return value, True
            value = self.fetch_live(
                provider, url, params=params, headers=headers, raw=raw,
                daily_limit=daily_limit, max_bytes=max_bytes,
                timeout=timeout, deadline=deadline)
            if validate is not None:
                validate(value)
            if raw:
                if isinstance(value, memoryview):
                    value = value.tobytes()
                if not isinstance(value, (bytes, bytearray)):
                    raise FeedUnavailable(
                        provider.lower() + "_invalid_response")
                payload = bytes(value)
            else:
                try:
                    payload = json.dumps(
                        value, ensure_ascii=False,
                        allow_nan=False).encode()
                except (TypeError, ValueError):
                    raise FeedUnavailable(
                        provider.lower() + "_invalid_response") from None
            # Expired rows reach here only after a successful live
            # fetch; the stale payload was never returned above.
            self.write(key, provider, source, payload, ttl)
            return value, False
        finally:
            lock.release()

    def fetch_live(self, provider, url, *, params=None, headers=None,
                   raw=False, daily_limit=None, max_bytes=16_000_000,
                   timeout=20, deadline=None):
        """One live request under the global spacing/daily budget.

        No caching: callers whose payload must be transformed before
        it may be stored (price series, where only completed
        sessions may be cached) use this and write the transformed
        record themselves. With ``deadline`` (epoch seconds) the
        slot wait plus transport timeout are capped so the request
        cannot hold a job lease past its collection budget; a slot
        that cannot finish in time raises ``*_deadline`` before any
        daily budget is consumed. The deadline is also handed to the
        transport itself, so the in-process provider gate wait
        (spacing queue / short 429 cooldown, up to ~2.6s) and any
        retry backoff inside ``common.request`` fit within it and
        the socket timeout shrinks to what remains after the gate,
        instead of the gate wait extending past the deadline.
        """
        if deadline is not None:
            remaining = deadline - self.now_fn()
            if remaining < 0.5:
                raise FeedUnavailable(provider.lower() + "_deadline")
            timeout = min(timeout, remaining)
        wait = self._reserve(provider, daily_limit=daily_limit,
                             deadline=deadline, timeout=timeout)
        if wait > 0:
            self.sleep(wait)
        if deadline is not None:
            remaining = deadline - self.now_fn()
            if remaining < 0.5:
                raise FeedUnavailable(provider.lower() + "_deadline")
            timeout = min(timeout, remaining)
        full = url + ("?" + urlencode(params) if params else "")
        kwargs = {}
        if deadline is not None:
            # Synthetic transports in tests may not accept deadline;
            # the real common.request does and enforces the gate wait.
            try:
                params_ = signature(self.transport).parameters
            except (TypeError, ValueError):
                params_ = {}
            if ("deadline" in params_ or any(
                    param.kind is Parameter.VAR_KEYWORD
                    for param in params_.values())):
                kwargs["deadline"] = deadline
        try:
            return self.transport(
                full, headers=headers, attempts=1, timeout=timeout,
                raw=raw, max_bytes=max_bytes, **kwargs)
        except NetworkError as exc:
            label = provider.lower()
            if exc.status == 429 or exc.category == "circuit_open":
                raise FeedUnavailable(label + "_rate_limit") from None
            if exc.status:
                # 403 from a cloud egress IP is the known Yahoo/Naver
                # blocking mode: name it, never dress it up as data.
                raise FeedUnavailable(
                    f"{label}_http_{exc.status}") from None
            raise FeedUnavailable(
                label + "_" + (exc.category or "connection")) from None
        except ValueError as exc:
            if str(exc) == "response too large":
                raise FeedUnavailable(
                    provider.lower() + "_response_too_large") from None
            raise FeedUnavailable(
                provider.lower() + "_invalid_response") from None

    def cleanup(self):
        """Drop expired cache rows and stale daily counters.

        Daily counters are DART-only and keyed by Asia/Seoul day;
        keep yesterday's row so a cleanup racing a just-before-
        midnight reservation cannot erase a counter still in use.
        """
        now = epoch()
        from datetime import timedelta
        day = (datetime.now(ZoneInfo("Asia/Seoul")).date()
               - timedelta(days=1)).isoformat()
        with self.store.transaction() as db:
            db.execute(delete(PUBLIC_CACHE).where(
                PUBLIC_CACHE.c.expires_at <= now))
            db.execute(delete(PUBLIC_USAGE).where(
                PUBLIC_USAGE.c.day < day))


# Routes the hosted official clients may request. Matching is exact
# after rejecting encoded/backslash/dot-segment paths outright: a
# prefix check alone would let ../ or %2e%2e%2f walk out of the
# allowlisted tree once the origin normalizes it. The ticker map is
# the one www.sec.gov/files document the resolver needs; everything
# else is a submissions/companyfacts JSON or an Archives filing
# document under a numeric CIK/accession directory.
def _clean_target(url):
    if not isinstance(url, str) or len(url) > 1024:
        return None
    if any(ord(char) < 33 or ord(char) == 127 for char in url):
        return None
    try:
        target = urlsplit(url)
        port = target.port
    except ValueError:
        return None
    if (target.scheme != "https" or target.username or target.password
            or port is not None or target.fragment
            or target.query or "\\" in target.path
            or "%" in target.path or "//" in target.path):
        return None
    segments = target.path.split("/")
    if any(segment in (".", "..") for segment in segments):
        return None
    # Repeated decoding must not reveal a dot segment either.
    decoded = target.path
    for _ in range(3):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if decoded != target.path:
        return None
    return target


def _sec_route_allowed(url):
    target = _clean_target(url)
    if target is None:
        return False
    if target.netloc == "data.sec.gov":
        return bool(re.fullmatch(
            r"/(?:submissions|api/xbrl/companyfacts)/CIK\d{10}\.json",
            target.path))
    if target.netloc == "www.sec.gov":
        if target.path == "/files/company_tickers.json":
            return True
        return bool(re.fullmatch(
            r"/Archives/edgar/data/\d{1,10}/\d{18}/"
            r"(?:[\w.\-]+/)*[\w.\-]+", target.path))
    return False


# DART routes and the exact parameters the hosted collector sends.
# Values are pattern-checked so no caller-supplied string can widen
# the request (extra filters, another key, path-like values).
_DART_PARAMS = {
    "/api/corpCode.xml": {},
    "/api/list.json": {
        "corp_code": r"\d{8}", "bgn_de": r"\d{8}", "end_de": r"\d{8}",
        "last_reprt_at": r"Y", "page_no": r"[1-3]",
        "page_count": r"100", "sort": r"date", "sort_mth": r"desc",
        "pblntf_ty": r"A",
    },
    "/api/fnlttSinglAcntAll.json": {
        "corp_code": r"\d{8}", "bsns_year": r"\d{4}",
        "reprt_code": r"11011|11012|11013|11014",
        "fs_div": r"CFS|OFS",
    },
    "/api/document.xml": {"rcept_no": r"\d{14}"},
}


def _dart_route_allowed(url, params, api_key):
    target = _clean_target(url)
    if (target is None or target.netloc != "opendart.fss.or.kr"
            or target.path not in _DART_PARAMS):
        return False
    if not isinstance(params, dict):
        return False
    # The operator key from settings, and only that key.
    if params.get("crtfc_key") != api_key:
        return False
    allowed = _DART_PARAMS[target.path]
    for key, value in params.items():
        if key == "crtfc_key":
            continue
        pattern = allowed.get(key)
        if pattern is None or isinstance(value, bool) \
                or not isinstance(value, (str, int)) \
                or not re.fullmatch(pattern, str(value)):
            return False
    return True


def _dart_status(value, raw):
    """Provider status from a DART body, or None for a real payload.

    corpCode.xml/document.xml succeed as ZIP bytes; on error (020
    daily limit, bad key, ...) OpenDART answers HTTP 200 with a
    status body instead. That body must be recognized before
    caching, or it is replayed as ZIP_EXPECTED for the 24h TTL.
    """
    if isinstance(value, dict):
        status = value.get("status")
        return str(status) if status is not None else "invalid"
    if isinstance(value, (bytes, bytearray, memoryview)):
        payload = bytes(value)
        if raw and payload.startswith(b"PK"):
            return None
        text = payload[:4096].decode("utf-8", "ignore")
        match = (re.search(r"<status>\s*(\d{3})\s*</status>", text)
                 or re.search(r'"status"\s*:\s*"(\d{3})"', text))
        if match:
            return match.group(1)
        return "invalid"
    return "invalid"


# FRED routes/series the hosted macro collector may request. The
# series list mirrors the local config.example fred_series; a
# caller cannot widen it (or point the key at another FRED
# endpoint) through parameters.
FRED_SERIES = ("DGS2", "DGS10", "FEDFUNDS", "CPIAUCSL", "PCEPILFE",
               "UNRATE", "GDPC1", "T10YIE", "BAMLH0A0HYM2")
_FRED_PARAMS = {
    "/fred/series": {},
    "/fred/series/observations": {"sort_order": r"desc",
                                  "limit": r"40"},
}


def _fred_route_allowed(url, params, api_key):
    target = _clean_target(url)
    if (target is None or target.netloc != "api.stlouisfed.org"
            or target.path not in _FRED_PARAMS):
        return False
    if not isinstance(params, dict):
        return False
    # The effective key (the account's own, else the operator's),
    # and only that key.
    if params.get("api_key") != api_key:
        return False
    if params.get("series_id") not in FRED_SERIES:
        return False
    if params.get("file_type") != "json":
        return False
    allowed = _FRED_PARAMS[target.path]
    for key, value in params.items():
        if key in ("api_key", "series_id", "file_type"):
            continue
        pattern = allowed.get(key)
        if pattern is None or isinstance(value, bool) \
                or not isinstance(value, (str, int)) \
                or not re.fullmatch(pattern, str(value)):
            return False
    return True


class OfficialCacheAdapter:
    """``official_sources`` cache interface over the shared cache.

    SEC/DART collectors call ``get(url, provider=..., headers=...,
    params=..., raw=..., ttl=...)`` and expect OfficialError on
    failure. This adapter enforces each source's activation gate,
    exact route/parameter allowlists, a forced declared SEC
    User-Agent (caller headers are never trusted), global spacing,
    daily budget and DART status validation, and translates
    failures to OfficialError codes the collectors already record
    as partial-collection warnings.
    """

    def __init__(self, cache: SharedPublicCache, settings,
                 deadline=None, data_keys=None):
        self.cache = cache
        self.settings = settings
        self.deadline = deadline
        # The job owner's own FRED/OpenDART keys (data BYOK),
        # decrypted in worker memory for this collection only.
        # Ignored unless the owner enabled data BYOK, so switching
        # the feature off stops use even if a caller passes keys.
        self.data_keys = (dict(data_keys or {})
                          if settings.data_byok_enabled else {})
        # Per-provider outcome counts for this collection, so a
        # registered key that only ever saw cache hits can be
        # named unverified instead of silently looking healthy.
        self.cache_hits = {}
        self.live_successes = {}

    def effective_key(self, provider):
        """(key, is_user_key) for "fred"/"dart": user key first.

        The account's registered key takes priority; without one
        the operator gate/key applies exactly as before. A present
        but rejected user key never falls back to the operator
        key -- that would mask the bad key and spend the operator
        budget the user meant to spare; collection goes partial
        with the rejection named instead.
        """
        user_key = self.data_keys.get(provider)
        if user_key:
            return user_key, True
        if provider == "dart" and self.settings.dart_configured:
            return self.settings.dart_api_key, False
        if provider == "fred" and self.settings.fred_configured:
            return self.settings.fred_api_key, False
        return None, False

    def unverified_user_keys(self):
        """Registered-key providers served only from cache so far.

        A warm shared cache answers without exercising the key,
        so a dead key would otherwise look healthy. Providers
        with at least one live success are verified; providers
        never attempted are not listed (nothing was collected
        for them, so nothing implies the key works).
        """
        return tuple(
            provider for provider in ("fred", "dart")
            if self.data_keys.get(provider)
            and self.cache_hits.get(provider.upper(), 0)
            and not self.live_successes.get(provider.upper(), 0))

    def get(self, url, *, provider, headers=None, params=None,
            raw=False, ttl=3600):
        cache_only = False
        user_key = False
        if provider == "SEC":
            if not self.settings.sec_configured:
                raise OfficialError("SEC", "sec_disabled")
            if not _sec_route_allowed(url) or params:
                raise OfficialError("SEC", "sec_unapproved_route")
            daily_limit = None
            # Fair access identity is forced from settings; a caller
            # cannot substitute a browser or anonymous User-Agent.
            headers = {
                "User-Agent": "Equity Lens research "
                + self.settings.sec_contact,
                "Accept-Encoding": "identity"}
        elif provider == "DART":
            key, user_key = self.effective_key("dart")
            # No key at all: cache-only reuse of an already
            # cached public original (terms section 9), never a
            # live request. The route check pins the empty key
            # parameter, so no credential can ride this path.
            cache_only = not key
            if not _dart_route_allowed(url, params, key or ""):
                raise OfficialError("DART", "dart_unapproved_route")
            # Global daily budget whichever key pays (see module
            # docstring): a user key neither bypasses nor is
            # separately metered by the deployment counter.
            daily_limit = self.settings.dart_daily_limit
            headers = {"Accept-Encoding": "identity"}
        elif provider == "FRED":
            key, user_key = self.effective_key("fred")
            cache_only = not key  # see DART branch above
            if not _fred_route_allowed(url, params, key or ""):
                raise OfficialError("FRED", "fred_unapproved_route")
            daily_limit = None
            headers = {"Accept-Encoding": "identity"}
        else:
            # Fund product pages / user documents (provider "IR")
            # are not connected in hosted mode; refuse honestly
            # instead of fetching arbitrary configured URLs.
            raise OfficialError(provider, "source_not_connected")

        def validate(value):
            if provider == "FRED":
                # An error body (error_code) is never cached as
                # data. Only its presence is read -- the provider
                # message is never propagated, so nothing in it
                # (key echo included) can reach a report or log.
                if not isinstance(value, dict) \
                        or "error_code" in value:
                    raise FeedUnavailable(
                        "fred_user_key_invalid" if user_key
                        else "fred_invalid_response")
                if url.endswith("/fred/series"):
                    ok = isinstance(value.get("seriess"), list) \
                        and bool(value["seriess"])
                else:
                    ok = isinstance(
                        value.get("observations"), list)
                if not ok:
                    raise FeedUnavailable("fred_invalid_response")
                return
            if provider != "DART":
                return
            status = _dart_status(value, raw)
            if status is None:
                return  # raw ZIP payload
            if not raw and status in ("000", "013"):
                return
            if status == "020":
                # Provider-side daily limit: same partial reason as
                # the local counter, and the error is not cached.
                raise FeedUnavailable("dart_daily_limit")
            if status in ("010", "011") and user_key:
                # Unregistered/disabled credential: name it as the
                # account's own key being rejected so the owner
                # can fix it; the key itself never appears.
                raise FeedUnavailable("dart_user_key_invalid")
            if status == "invalid":
                raise FeedUnavailable("dart_invalid_response")
            raise FeedUnavailable("dart_status_" + status)

        if cache_only:
            value, hit = self.cache.peek(
                provider, url, params=params, raw=raw,
                validate=validate)
            if not hit:
                raise OfficialError(
                    provider, provider.lower() + "_disabled")
            self.cache_hits[provider] = \
                self.cache_hits.get(provider, 0) + 1
            return value
        try:
            value, hit = self.cache.get_with_status(
                provider, url, params=params, headers=headers,
                raw=raw, ttl=ttl, daily_limit=daily_limit,
                validate=validate, deadline=self.deadline)
            counts = self.cache_hits if hit else self.live_successes
            counts[provider] = counts.get(provider, 0) + 1
            return value
        except FeedUnavailable as exc:
            if provider == "FRED" and user_key \
                    and exc.code == "fred_http_400":
                # FRED answers a bad api_key with HTTP 400; our
                # parameters are allowlisted, so a 400 on a user
                # key is the key being rejected. Label it as such
                # (cautiously worded in the report) instead of a
                # bare HTTP error the owner cannot act on.
                raise OfficialError(
                    provider, "fred_user_key_invalid") from None
            raise OfficialError(provider, exc.code) from None

class SecPublicTransport:
    """Direct SEC fetch through the shared spacing/cache layer.

    Kept for callers that need one document without the full
    collector; activation still requires ``approved=True`` plus a
    declared contact, exactly like the settings gate.
    """

    def __init__(self, store: Store, contact: str, *,
                 approved: bool = False, transport=request,
                 sleep=time.sleep):
        self.store = store
        self.service_agent = "Equity Lens research " + email_address(contact)
        self.approved = approved
        self.cache = SharedPublicCache(store, transport=transport,
                                       sleep=sleep)

    def get(self, url: str, *, raw: bool = False, ttl=3600):
        if not self.approved:
            raise FeedUnavailable("sec_disabled")
        if not _sec_route_allowed(url):
            raise FeedUnavailable("sec_unapproved_route")
        return self.cache.get(
            "SEC", url, raw=raw, ttl=ttl, timeout=8,
            max_bytes=2_000_000,
            headers={"User-Agent": self.service_agent,
                     "Accept-Encoding": "identity"})
