"""Small, explicit transports and data-quality helpers. Never log request bodies."""
from __future__ import annotations
import hashlib
import html
import ipaddress
import json
import os
import re
import ssl
import tempfile
import shlex
import math
import threading
from contextlib import contextmanager
from functools import lru_cache
try:
    import certifi
except ImportError:
    certifi = None
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Union
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler, HTTPSHandler


def now():
    return datetime.now(timezone.utc).isoformat()


def stamp(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc)
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result if result.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def age_seconds(value):
    dt = stamp(value)
    return (datetime.now(timezone.utc) - dt).total_seconds() if dt else None


def freshness(value, seconds=900):
    age = age_seconds(value)
    if age is None:
        return '시각 미확인'
    if age < -300:
        return '미래 시각 오류'
    return '최근 관측' if age <= seconds else '오래된 관측 또는 휴장'


def decimal(value):
    if isinstance(value, bool):
        raise ValueError('boolean is not a number')
    try:
        result = Decimal(str(value))
    except Exception as exc:
        raise ValueError('invalid decimal value') from exc
    if not result.is_finite():
        raise ValueError('non-finite number')
    return result


def plain(value, limit=900):
    return re.sub(r'\s+', ' ', html.unescape(re.sub('<[^>]+>', '', str(value or '')))).strip()[:limit]


def _literal_ip(hostname):
    """Parse a literal IP host, including inet_aton-style encodings.

    ``2130706433``, ``0x7f000001``, ``0177.0.0.1`` and ``127.1`` all name
    127.0.0.1 to many resolvers, so a dotted-quad-only check would let a
    configured URL reach loopback by spelling it differently.
    """
    host = hostname.rstrip('.')
    try:
        return ipaddress.ip_address(host.split('%')[0])
    except ValueError:
        pass
    def part(text):
        try:
            if re.fullmatch(r'0[xX][0-9a-fA-F]+', text):
                return int(text, 16)
            if re.fullmatch(r'0[0-7]+', text):
                return int(text, 8)
            if re.fullmatch(r'[0-9]+', text):
                return int(text, 10)
        except ValueError:
            return None
        return None
    pieces = host.split('.')
    if not 1 <= len(pieces) <= 4:
        return None
    values = [part(piece) for piece in pieces]
    if any(value is None for value in values):
        return None
    # inet_aton: the last part fills the remaining bytes.
    head, last = values[:-1], values[-1]
    if any(value > 255 for value in head) or last >= 256 ** (5 - len(values)):
        return None
    packed = bytes(head) + last.to_bytes(5 - len(values), 'big')
    return ipaddress.IPv4Address(packed)


def _blocked_host(hostname):
    """True for non-global literal hosts and local-only names.

    The test is ``not address.is_global`` rather than an enumeration of
    private/loopback/link-local/reserved flags: the shared address
    space 100.64.0.0/10 (CGNAT, RFC 6598) is none of those flags in
    ``ipaddress`` yet is not a public destination, and the same holds
    for documentation/benchmarking ranges. Multicast is excluded
    explicitly because ``is_global`` is True for some multicast
    addresses. Known limitation (no behaviour beyond this): DNS names
    are not resolved here (canonicalisation stays pure and offline),
    so a public name that resolves to a private address (DNS
    rebinding) is not caught by this check; only literal spellings
    are. Fetchers that need stronger guarantees must pin the resolved
    address themselves."""
    if not hostname:
        return True
    host = hostname.rstrip('.').lower()
    if host in ('localhost',) or host.endswith(('.localhost', '.local', '.internal', '.home.arpa')):
        return True
    address = _literal_ip(host)
    if address is None:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return bool(not address.is_global or address.is_multicast)


def assert_public_http_url(value):
    """Reject configured/source URLs that point at non-public hosts (SSRF).

    Applies to URLs that come from configuration or collected content
    (macro feeds, user-specified official documents, evidence links).
    It is deliberately not applied to the local model endpoint
    (127.0.0.1 Ollama), which never goes through ``public_only``.
    """
    p = urlsplit(str(value))
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('invalid source URL')
    if _blocked_host(p.hostname):
        raise ValueError('source URL host is not public')
    return p


def canonical_url(value):
    p = assert_public_http_url(value)
    query = [(k, v) for k, v in parse_qsl(p.query) if not k.startswith('utm_') and k not in ('guccounter', 'guce_referrer')]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(query), ''))


def evidence(provider, title, url, content, observed_at=None, kind='news', *, structured=False, **extra):
    url = canonical_url(url)
    body=json.dumps(content,ensure_ascii=False,allow_nan=False) if structured else plain(content,1600)
    identity = json.dumps([url, kind, plain(title, 240), body, observed_at], ensure_ascii=False, sort_keys=True)
    return dict(id='E' + hashlib.sha256(identity.encode()).hexdigest()[:12],
                provider=provider, title=plain(title, 240), url=url,
                content=body, observed_at=observed_at,
                retrieved_at=now(), kind=kind, **extra)


class NetworkError(RuntimeError):
    def __init__(self, status=0, *, detail=None, category=None, retry_after=None):
        self.status = status
        self.detail=detail
        self.category=category
        self.retry_after=retry_after
        super().__init__(f'network request failed (status={status})')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@lru_cache(maxsize=1)
def verified_ssl_context():
    """Trust the configured platform roots and certifi's public CA bundle."""
    context = ssl.create_default_context()
    if certifi is not None:
        context.load_verify_locations(cafile=certifi.where())
    return context


def _open_url(req, timeout):
    """Single transport seam: no redirects, verified TLS, bounded by caller.

    Every collector (Yahoo/RSS/FRED, SEC/DART, Naver/Nasdaq) and the
    credentialled clients share this opener through ``request`` below, so
    redirect and size policy cannot drift between modules. Tests patch
    this function with synthetic responses; no test needs the network.
    """
    opener = build_opener(NoRedirect(), HTTPSHandler(context=verified_ssl_context()))
    return opener.open(req, timeout=timeout)


# --- Process-wide provider rate limit + circuit breaker -------------------
# One gate for the whole process: parallel collectors must not each apply
# their own spacing and collectively burst a provider. Intervals are
# minimum seconds between request *starts* per provider. SEC/DART keep
# the spacing official_sources used before (fair-access); the others are
# conservative defaults for public endpoints without a published quota.
_PROVIDER_INTERVALS = {
    'yahoo': 0.35, 'naver': 0.35, 'nasdaq': 0.5, 'sec': 0.4,
    'dart': 0.6, 'fred': 0.35, 'toss': 0.4, 'ecb': 0.5,
}
_DEFAULT_PROVIDER_INTERVAL = 0.25
# After a 429 the provider rests: new requests fail fast (callers fall
# back to another provider) instead of queueing behind a long cooldown.
# An explicit provider Retry-After is honoured in full (no upper cap
# truncating it): resting longer only fails fast to a fallback, while
# retrying before the provider-specified time can extend a SEC/DART
# block. The gate is process-wide only — separate processes (the Yahoo
# worker subprocess, a second server) each keep their own gate and are
# not coordinated with each other.
_CIRCUIT_DEFAULT_SECONDS = 60.0
_CIRCUIT_WAIT_SECONDS = 2.0


def provider_for_url(url):
    """Rate-limit bucket for a known data provider, else None.

    Unknown hosts are not gated here: model APIs and the Sites gateway
    have their own retry/budget handling, and resting them after one
    429 would fail a whole report. ``request(public_only=True)`` (feeds,
    official documents) still buckets by host, since those are the
    configured-URL fetches the gate exists for.
    """
    host = (urlsplit(str(url)).hostname or '').lower().rstrip('.')
    if not host or _blocked_host(host):
        return None
    for suffix, provider in (
            ('finance.yahoo.com', 'yahoo'), ('stock.naver.com', 'naver'),
            ('nasdaq.com', 'nasdaq'), ('sec.gov', 'sec'),
            ('fss.or.kr', 'dart'), ('stlouisfed.org', 'fred'),
            ('tossinvest.com', 'toss'), ('ecb.europa.eu', 'ecb')):
        if host == suffix or host.endswith('.' + suffix):
            return provider
    return None


class ProviderGate:
    """Minimum-interval spacing plus a 429 circuit breaker, per provider."""

    def __init__(self, intervals=None):
        self._intervals = dict(_PROVIDER_INTERVALS if intervals is None else intervals)
        self._lock = threading.Lock()
        self._last_start = {}
        self._cooldown_until = {}

    def interval(self, provider):
        return self._intervals.get(provider, _DEFAULT_PROVIDER_INTERVAL)

    def cooldown_remaining(self, provider, *, clock=time.monotonic):
        with self._lock:
            return max(0.0, self._cooldown_until.get(provider, 0.0) - clock())

    def note_rate_limited(self, provider, retry_after=None, *, clock=time.monotonic):
        if provider is None:
            return
        wait = _CIRCUIT_DEFAULT_SECONDS if retry_after is None else float(retry_after)
        wait = max(wait, 1.0)
        with self._lock:
            self._cooldown_until[provider] = max(
                self._cooldown_until.get(provider, 0.0), clock() + wait)

    def note_success(self, provider):
        if provider is None:
            return
        with self._lock:
            self._cooldown_until.pop(provider, None)

    def acquire(self, provider, *, sleep=time.sleep, clock=time.monotonic,
                is_retry=False, max_wait=None):
        """Reserve the next start slot, sleeping outside the lock.

        A fresh request during a 429 cooldown fails fast with
        ``NetworkError(429, category='circuit_open')`` so the caller can
        use a fallback provider at once. A retry of the request that was
        rate-limited already waited its backoff, so it only re-applies
        the minimum interval instead of tripping its own circuit.
        ``max_wait`` bounds the gate wait itself (spacing queue plus a
        short cooldown, up to ~2.6s): a slot that cannot start within
        it raises ``category='deadline'`` without reserving, so a
        deadline-bound caller never sleeps past its budget here.
        Returns the seconds waited.
        """
        if provider is None:
            return 0.0
        with self._lock:
            moment = clock()
            remaining = self._cooldown_until.get(provider, 0.0) - moment
            if remaining > _CIRCUIT_WAIT_SECONDS and not is_retry:
                raise NetworkError(429, category='circuit_open', retry_after=remaining)
            start = max(moment, self._last_start.get(provider, 0.0) + self.interval(provider))
            if remaining > 0 and not is_retry:
                start = max(start, self._cooldown_until[provider])
            wait = start - moment
            if max_wait is not None and wait > max_wait:
                raise NetworkError(0, category='deadline', retry_after=wait)
            self._last_start[provider] = start
        if wait > 0:
            sleep(wait)
        return wait


provider_gate = ProviderGate()


def reset_provider_gate():
    """Clear spacing/cooldown state (tests; a fresh process starts clear)."""
    with provider_gate._lock:
        provider_gate._last_start.clear()
        provider_gate._cooldown_until.clear()


def _retry_after_seconds(headers):
    """Retry-After as seconds (delta or HTTP-date), or None when unusable."""
    try:
        raw = headers.get('Retry-After') if headers is not None else None
    except Exception:
        return None
    if raw is None:
        return None
    try:
        value = float(raw)
        return value if value >= 0 else None
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(str(raw))
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def request(url, *, headers=None, body=None, form=False, timeout=25, raw=False, attempts=3,
            max_bytes=8_000_000, capture_error=False, public_only=False,
            sleep=None, max_retry_delay=30.0, deadline=None,
            retry_rate_limit_without_header=True):
    """Unified bounded transport for every outbound HTTP call.

    Policy, identical for collectors, official sources and credentialled
    clients: redirects are never followed (a 3xx is an error, so a
    configured URL cannot bounce the fetcher to a private host or leak
    credentials to another origin), responses are capped at
    ``max_bytes``, 429/5xx and connection failures retry with backoff
    honouring Retry-After — never before the provider-specified time:
    a Retry-After longer than ``max_retry_delay`` (the longest wait
    this call may sleep) abandons the retry instead of truncating the
    wait, and the provider gate rests the provider for the full
    Retry-After so callers fall back to another source or partial
    collection. The process-wide provider gate spaces
    request starts and rests a provider after a 429. ``public_only``
    additionally rejects non-public literal hosts before any socket is
    opened; it is for configured/collected URLs, not the local model
    endpoint. Failure causes stay distinguishable on the raised
    ``NetworkError``: ``status`` for HTTP (429 vs 400 vs 3xx redirect),
    ``category`` in {timeout, connection, proxy tunnel, circuit_open}.
    ``deadline`` (epoch seconds) bounds the whole call: the provider
    gate wait must fit inside it, the socket timeout shrinks to what
    remains after the gate, and a retry backoff that would cross it
    is abandoned instead of slept through (``category='deadline'``).
    ``retry_rate_limit_without_header=False`` (Yahoo chart) abandons a
    429 that carries no Retry-After instead of re-hitting the provider
    one second later, which almost never succeeds and can extend the
    rate-limit window; a 429 with an explicit Retry-After within the
    wait cap still retries after the full provider-specified wait.
    """
    if public_only:
        assert_public_http_url(url)
    headers = {'User-Agent': 'PersonalStockResearch/0.1', **(headers or {})}
    data = None
    if body is not None:
        data = (urlencode(body) if form else json.dumps(body, ensure_ascii=False)).encode()
        headers['Content-Type'] = 'application/x-www-form-urlencoded' if form else 'application/json'
    if not isinstance(attempts, int) or not 1 <= attempts <= 3:
        raise ValueError('attempts must be between 1 and 3')
    sleep_fn = sleep or time.sleep
    provider = provider_for_url(url)
    if provider is None and public_only:
        provider = (urlsplit(str(url)).hostname or '').lower().rstrip('.') or None
    def _remaining():
        return None if deadline is None else deadline - time.time()

    for attempt in range(attempts):
        try:
            remaining = _remaining()
            if remaining is not None and remaining <= 0:
                raise NetworkError(0, category='deadline')
            provider_gate.acquire(provider, sleep=sleep_fn,
                                  is_retry=attempt > 0,
                                  max_wait=remaining)
            remaining = _remaining()
            if remaining is not None and remaining <= 0:
                raise NetworkError(0, category='deadline')
            effective_timeout = (timeout if remaining is None
                                 else min(timeout, remaining))
            req = Request(url, data=data, headers=headers)
            with _open_url(req, timeout=effective_timeout) as r:
                text = r.read(max_bytes + 1)
                if len(text) > max_bytes:
                    raise ValueError('response too large')
                result = text if raw else json.loads(text)
            provider_gate.note_success(provider)
            return result
        except HTTPError as exc:
            retry_after = _retry_after_seconds(exc.headers)
            if exc.code == 429 or (exc.code == 403 and retry_after is not None):
                # A 403 carrying Retry-After is the provider asking
                # for a rest (e.g. SEC/DART throttling): record it in
                # the gate like a 429, or the next caller re-hits the
                # provider inside the window it asked for.
                provider_gate.note_rate_limited(provider, retry_after)
            elif exc.code in (500, 502, 503, 504) and retry_after is not None:
                # A 5xx carrying any Retry-After — long or short —
                # rests the provider for the full wait even when this
                # call has no retry left (attempts=1): the circuit
                # must not depend on whether a retry was possible, or
                # the next caller re-hits the provider inside the
                # window it asked for. Never retry before the
                # provider-specified time either — truncating the
                # wait to max_retry_delay would re-hit a rate-limited
                # provider early (and can extend a SEC/DART block).
                # This call's own retry still proceeds after sleeping
                # the full Retry-After (is_retry bypasses its circuit).
                provider_gate.note_rate_limited(provider, retry_after)
            if exc.code in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                delay = (max(1.0, retry_after)
                         if retry_after is not None else float(2 ** attempt))
                remaining = _remaining()
                if ((exc.code == 429 and retry_after is None
                        and not retry_rate_limit_without_header)
                        or (retry_after is not None and retry_after > max_retry_delay)
                        or (remaining is not None and delay >= remaining)):
                    pass  # give up this call; fallback / partial instead
                else:
                    sleep_fn(delay)
                    continue
            detail=None
            if capture_error:
                try:
                    problem=json.loads(exc.read(4096))
                    if isinstance(problem,dict):
                        error = problem.get('error')
                        if isinstance(error,str):
                            detail = error[:2000]
                        elif isinstance(error,dict):
                            fields = [error.get(k) for k in ('code','param')]
                            detail = ' / '.join(v for v in fields if isinstance(v,str) and
                                                re.fullmatch(r'[A-Za-z0-9_.\[\]-]{1,100}',v)) or None
                except (OSError,ValueError,TypeError):pass
            category = 'redirect' if 300 <= exc.code < 400 else None
            raise NetworkError(exc.code, detail=detail, category=category,
                               retry_after=retry_after) from None
        except NetworkError:
            raise  # circuit_open from the gate: fail fast, do not retry here
        except (URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, 'reason', exc)
            proxy = re.fullmatch(r'Tunnel connection failed: (\d{3})(?: [^\n]*)?',
                                 str(reason)) if isinstance(exc, URLError) else None
            if proxy:
                status = int(proxy[1])
                if status == 429:
                    provider_gate.note_rate_limited(provider)
                if status < 500 or attempt == attempts - 1:
                    raise NetworkError(status, category='proxy tunnel') from None
                remaining = _remaining()
                if remaining is not None and float(2 ** attempt) >= remaining:
                    raise NetworkError(status, category='proxy tunnel') from None
                sleep_fn(float(2 ** attempt))
                continue
            if attempt == attempts - 1:
                category = 'timeout' if isinstance(reason, TimeoutError) else 'connection'
                raise NetworkError(0, category=category) from None
            remaining = _remaining()
            if remaining is not None and float(2 ** attempt) >= remaining:
                category = 'timeout' if isinstance(reason, TimeoutError) else 'connection'
                raise NetworkError(0, category=category) from None
            sleep_fn(float(2 ** attempt))


def write_private(path, value):
    """Atomic per-file replacement, unique temp path and verified private mode."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def load_env(path: Union[str, Path] = '.env'):
    path_obj = Path(path)
    if not path_obj.exists():
        return
    for line in path_obj.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, sep, value = line.partition('=')
        if not sep or not re.fullmatch(r'[A-Z][A-Z0-9_]*', key.strip()):
            raise ValueError('Invalid .env line; use KEY=value')
        parts = shlex.split(value.strip(), comments=True, posix=True)
        if len(parts) > 1:
            raise ValueError('Quote .env values containing spaces')
        os.environ.setdefault(key.strip(), parts[0] if parts else '')


def load_config(path):
    config=json.loads(Path(path).expanduser().read_text(encoding='utf-8'))
    if not isinstance(config,dict):raise ValueError('config must be an object')
    for key,minimum in (('holdings_refresh_seconds',10),('report_interval_seconds',300)):
        value=config.get(key)
        if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or value<minimum:
            raise ValueError(key+' is invalid')
    hours=config.get('news_lookback_hours',48)
    if isinstance(hours,bool) or not isinstance(hours,(int,float)) or not math.isfinite(hours) or hours<=0:
        raise ValueError('news_lookback_hours is invalid')
    config.setdefault('news_lookback_hours',48)
    for key in ('macro_symbols','fred_series'):
        values=config.setdefault(key,[])
        if not isinstance(values,list) or any(not isinstance(v,str) or not v.strip() for v in values):
            raise ValueError(key+' must be a list of symbols')
    feeds=config.setdefault('macro_feeds',[])
    if not isinstance(feeds,list):raise ValueError('macro_feeds must be a list')
    for feed in feeds:
        if not isinstance(feed,dict) or not isinstance(feed.get('name'),str):raise ValueError('invalid macro feed')
        canonical_url(feed.get('url'))
    for key in ('yahoo_overrides','instruments'):
        if not isinstance(config.get(key,{}),dict):raise ValueError(key+' must be an object')
    budget=config.get('budget',{})
    if not isinstance(budget,dict):raise ValueError('budget must be an object')
    for key in ('max_calls','max_cost_usd','max_seconds'):
        if key in budget and budget[key] is not None and (
                isinstance(budget[key],bool) or not isinstance(budget[key],(int,float))
                or not math.isfinite(budget[key]) or budget[key]<=0):
            raise ValueError('budget.'+key+' must be a positive number or null')
    research=config.get('research',{})
    if not isinstance(research,dict):raise ValueError('research must be an object')
    for key in ('evidence_char_budget','macro_char_budget','link_char_budget','sources_per_company'):
        if key in research and (isinstance(research[key],bool) or not isinstance(research[key],int) or research[key]<=0):
            raise ValueError('research.'+key+' must be a positive integer')
    return config


@contextmanager
def output_lock(output):
    """Serialize writers of the same data directory, including saved-source replay."""
    import fcntl
    output=Path(output);output.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (output/'.run.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise ValueError('같은 출력 폴더에서 다른 분석이 실행 중입니다.') from None
        try:yield
        finally:fcntl.flock(lock,fcntl.LOCK_UN)
