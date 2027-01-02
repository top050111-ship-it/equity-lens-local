# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Daily price history with independent sources and timestamped local data."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import tempfile
import time
from bisect import bisect_left
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from urllib.parse import quote

from common import NetworkError
from market_sessions import (LONDON_FX, NEW_YORK, SEOUL, SESSION_CLOSE_GRACE_SECONDS,
                             completed_close_is_current, current_session,
                             last_completed_session, session_close_epoch,
                             truncate_incomplete)
from price_history_sources import (NASDAQ, NAVER_KR, NAVER_US, PROVIDER_TIMEZONES,
                                   alternate_sources, fetch_alternate, naver_kr_url,
                                   read_import)

# --- Policy constants -----------------------------------------------------
CHART_BASE = "https://query1.finance.yahoo.com/v8/finance/chart/"
DEFAULT_CHART_RANGE = "1y"
TOTAL_RETURN_CHART_RANGE = "max"
INTERVAL = "1d"
TIMEOUT_SECONDS = 15
MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_FACTOR = 2.0
# Longest provider Retry-After this collector will sleep through
# before one bounded retry. A longer Retry-After is never truncated:
# the retry is abandoned (fallback/partial) rather than re-hitting
# Yahoo before the provider-specified time.
RETRY_AFTER_WAIT_CAP_SECONDS = 15.0
CACHE_TTL_SECONDS = 86400  # 1 day; also invalidated when a new session completes
# A series whose last bar is older than the last completed session is
# "lagging": the provider may not have published the final bar yet (or
# the bound day was a holiday / the stock was halted -- indistinguishable
# without a calendar). It is never recorded as complete through the
# bound and never cached for the full TTL; this short TTL bounds both
# the wait for the final close and holiday refetch frequency.
LAGGING_CACHE_TTL_SECONDS = 900
FALLBACK_CACHE_DAYS = 7
# A freshly fetched series whose last completed session is older than
# this is stale (delisted/halted/wrong listing), not a current series:
# it must not be returned as ok. Ten calendar days covers long holiday
# stretches; the alternate-provider and CSV paths use the same bound.
STALE_SERIES_DAYS = 10
# Price basis recorded on every result (see technical_analysis): Yahoo
# quote closes are raw (dividend/split adjustment is separate), the
# alternate providers do not document their adjustment, so theirs is
# recorded as unconfirmed rather than assumed raw or adjusted.
PRICE_BASIS_RAW = '원시 종가(배당·분할 미조정)'
PRICE_BASIS_ADJUSTED = '조정종가(배당·분할 조정)'
PRICE_BASIS_UNCONFIRMED = '공급처 종가(조정 여부 미확인)'
CACHE_DIR_NAME = "price_history_cache"
# v5 keeps the provider's raw currency in the cache. Older entries could
# carry a listing-based guess indistinguishable from a confirmed currency.
CACHE_VERSION = 5
# Existing equity caches remain valid. FX v5 candles may have been
# assigned to the previous calendar day in New York and cannot be reused.
FX_CACHE_VERSION = 6
FX_SYMBOL = "KRW=X"
YAHOO_SOURCE = "Yahoo Finance chart"
# A session this far in the future is a clock/data error, not a quote.
_FUTURE_TOLERANCE_SECONDS = 300

_SYMBOL_RE = re.compile(r"^[A-Za-z0-9.^=\-]+$")


# --- Pure parsing ---------------------------------------------------------

def chart_url(yahoo_symbol: str, chart_range: str = DEFAULT_CHART_RANGE) -> str:
    """Yahoo v8 chart URL for one symbol (same host/path as ``collectors``)."""
    return (CHART_BASE + quote(yahoo_symbol, safe="")
            + "?interval=" + INTERVAL + "&range=" + quote(chart_range, safe="")
            + "&includePrePost=false&includeAdjustedClose=true")


def _positive_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def parse_yahoo_chart(payload, expected_zone=None) -> dict:
    """Parse Yahoo v8 chart JSON into daily series aligned in exchange time.

    ``expected_zone`` is the listing-bound exchange zone (see
    ``trusted_exchange_timezone``). When given, it -- never the
    provider-reported ``exchangeTimezoneName`` -- converts bar
    timestamps to session dates and is reported as
    ``exchange_timezone``: a mismatched reported zone (for example
    Pacific/Kiritimati on a US symbol) would otherwise shift every
    bar date by a day before the completed-session bound is applied.

    Pure function: no network, clock, or disk. Raises ``ValueError`` with
    a short reason when the payload is malformed or carries no usable
    close. Sessions whose close is null/non-finite/<=0 are dropped
    (their date is dropped with them, so the three lists stay aligned);
    volume is unavailable when a retained session lacks a valid volume.
    Keep Yahoo's dividend/split-adjusted close separate from the technical
    closing price. An absent adjustment stays absent for that session.
    """
    if not isinstance(payload, dict):
        raise ValueError("Yahoo chart 응답이 JSON 객체가 아닙니다.")
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        raise ValueError("Yahoo chart 응답에 chart가 없습니다.")
    error = chart.get("error")
    if error:
        if isinstance(error, dict):
            detail = str(error.get("description") or error.get("code") or error)[:120]
        else:
            detail = str(error)[:120]
        raise ValueError("Yahoo chart 오류: " + detail)
    results = chart.get("result")
    if not isinstance(results, list) or not results:
        raise ValueError("Yahoo chart 결과 없음")
    result = results[0]
    if not isinstance(result, dict):
        raise ValueError("Yahoo chart 결과 형식 오류")
    timestamps = result.get("timestamp")
    indicators = result.get("indicators") or {}
    quote_rows = indicators.get("quote") if isinstance(indicators, dict) else None
    quotes = quote_rows[0] if isinstance(quote_rows, list) and quote_rows else None
    if not isinstance(timestamps, list) or not timestamps:
        raise ValueError("Yahoo chart 타임스탬프 없음")
    if not isinstance(quotes, dict):
        raise ValueError("Yahoo chart 시세(quote) 없음")
    closes_raw = quotes.get("close")
    if not isinstance(closes_raw, list) or not closes_raw:
        raise ValueError("Yahoo chart 종가 없음")
    volumes_raw = quotes.get("volume")
    if not isinstance(volumes_raw, list):
        volumes_raw = []
    adjusted_rows = indicators.get("adjclose")
    adjusted = adjusted_rows[0] if isinstance(adjusted_rows, list) and adjusted_rows else None
    adjusted = adjusted.get("adjclose") if isinstance(adjusted, dict) else None
    if not isinstance(adjusted, list) or len(adjusted) != len(timestamps):
        adjusted = None

    meta = result["meta"] if isinstance(result.get("meta"), dict) else {}
    zone_name = meta.get("exchangeTimezoneName")
    # FX dates are only meaningful under the provider's documented
    # London-day convention. If the response stops confirming that
    # convention (or names a different product), do not guess a date.
    # Equity listings still use the known listing zone below.
    if expected_zone == LONDON_FX and (
            zone_name != LONDON_FX or meta.get("symbol") != FX_SYMBOL
            or meta.get("instrumentType") != "CURRENCY" or meta.get("currency") != "KRW"):
        raise ValueError("USD/KRW 공급처의 런던 관측일·상품·통화를 확인할 수 없습니다.")
    if isinstance(expected_zone, str) and expected_zone:
        # The caller bound this listing to its exchange zone; the
        # reported zone is not consulted for dates or provenance.
        zone_name = expected_zone
    try:
        zone = ZoneInfo(zone_name) if isinstance(zone_name, str) else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc
        zone_name = None
    sessions = {}
    for i in range(min(len(timestamps), len(closes_raw))):
        close = closes_raw[i]
        if not _positive_number(close):
            continue  # missing/invalid session: drop it, do not invent a close
        timestamp = timestamps[i]
        if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
            continue
        try:
            day = datetime.fromtimestamp(timestamp, zone).date().isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        volume = volumes_raw[i] if i < len(volumes_raw) else None
        if (not isinstance(volume, (int, float)) or isinstance(volume, bool)
                or not math.isfinite(volume) or volume < 0):
            volume = None
        previous = sessions.get(day)
        if previous is None or timestamp >= previous[0]:
            adjusted_close = adjusted[i] if adjusted is not None else None
            sessions[day] = (timestamp, float(close), float(volume) if volume is not None else None,
                             float(adjusted_close) if _positive_number(adjusted_close) else None)
    if not sessions:
        raise ValueError("Yahoo chart 유효 종가 없음")
    dates = sorted(sessions)
    closes = [sessions[day][1] for day in dates]
    volumes = [sessions[day][2] for day in dates]
    adjusted_closes = [sessions[day][3] for day in dates]
    return {"dates": dates, "closes": closes,
            "volumes": volumes if all(v is not None for v in volumes) else None,
            "adjusted_closes": adjusted_closes if any(v is not None for v in adjusted_closes) else None,
            "currency": meta.get("currency"), "meta_symbol": meta.get("symbol"),
            "instrument_type": meta.get("instrumentType"),
            "exchange_timezone": zone_name if isinstance(zone_name, str) else None}


# --- Cache ----------------------------------------------------------------

def _data_dir() -> Path:
    data = os.getenv("EQUITY_DATA_DIR")
    return Path(data).expanduser().resolve() if data else Path(__file__).resolve().parent / "data"


ROLLING_IMPORT_SOURCE = '사용자 롤링 CSV'


def import_rolling_history(symbol, currency, market, report_at, *, import_dir=None):
    """Read an explicit local total-return or FX series as of the report cutoff."""
    if not _SYMBOL_RE.fullmatch(symbol):
        return None
    fx = symbol == FX_SYMBOL
    zone = LONDON_FX if fx else SEOUL if market in ('KOSPI', 'KOSDAQ') else NEW_YORK
    basis = 'usdkrw_close' if fx else 'dividend_split_adjusted'
    folder = Path(import_dir) if import_dir is not None else _data_dir() / 'rolling_history_imports'
    path = folder / (symbol + '.csv')
    if not path.is_file():
        return None
    identity = {'symbol': symbol, 'currency': currency, 'timezone': zone, 'basis': basis}
    cutoff = last_completed_session(zone, report_at)
    levels = {}
    try:
        if path.stat().st_size > 5_000_000:
            raise ValueError('CSV 크기 상한 초과')
        with path.open(encoding='utf-8-sig', newline='') as stream:
            reader = csv.DictReader(stream)
            fields = reader.fieldnames or []
            if len(fields) != 6 or set(fields) != {*identity, 'date', 'close'}:
                raise ValueError('CSV 열 형식 불일치')
            seen = set()
            for row in reader:
                if any(row[key] != value for key, value in identity.items()):
                    raise ValueError('종목·통화·시간대·가격 기준 불일치')
                try:
                    day = date.fromisoformat(row['date'])
                    value = float(row['close'])
                except (ValueError, TypeError):
                    raise ValueError('CSV 날짜 또는 종가 형식 확인 필요') from None
                if day.isoformat() != row['date'] or day.weekday() >= 5 or day in seen:
                    raise ValueError('날짜 형식·중복·거래일 확인 필요')
                seen.add(day)
                if not math.isfinite(value) or value <= 0:
                    raise ValueError('유한한 양의 종가가 필요합니다.')
                if day <= cutoff:
                    levels[day] = value
        if not levels:
            raise ValueError('보고서 기준 시각까지 완료된 거래일 없음')
    except (OSError, UnicodeError, csv.Error):
        reason = 'CSV 읽기 또는 인코딩 오류'
    except ValueError as exc:
        reason = str(exc)
    else:
        days = sorted(levels)
        field = 'closes' if fx else 'adjusted_closes'
        return {'status': 'ok', 'symbol': symbol, 'currency': currency, 'source': ROLLING_IMPORT_SOURCE,
                'exchange_timezone': zone, 'instrument_type': 'CURRENCY' if fx else 'EQUITY',
                'dates': [day.isoformat() for day in days], field: [levels[day] for day in days]}
    return {**_missing(symbol, symbol, reason, 0), 'source': ROLLING_IMPORT_SOURCE}


def default_cache_dir() -> Path:
    """``<data>/price_history_cache``, following the repo's data-dir layout.

    ``<data>`` is ``$EQUITY_DATA_DIR`` when set, else ``backend/data``
    (same resolution as ``server.py``/``app.py``). ``$EQUITY_PRICE_HISTORY_CACHE``
    overrides the full cache directory (mirrors ``$EQUITY_PUBLIC_CACHE``).
    """
    override = os.getenv("EQUITY_PRICE_HISTORY_CACHE")
    if override:
        return Path(override).expanduser().resolve()
    return _data_dir() / CACHE_DIR_NAME


def _cache_path(cache_dir: Path, yahoo_symbol: str, chart_range: str) -> Path:
    key = hashlib.sha256(
        ("price-history-v1:" + yahoo_symbol + ":" + chart_range).encode("utf-8")
    ).hexdigest()
    return Path(cache_dir) / (key + ".json")


def _cache_version(yahoo_symbol: str) -> int:
    return FX_CACHE_VERSION if yahoo_symbol == FX_SYMBOL else CACHE_VERSION


def _inferred_timezone(yahoo_symbol: str, market=None) -> str:
    """Exchange timezone when the provider did not report one.

    Supported listings are Korean (.KS/.KQ), US and Yahoo's USD/KRW
    currency series. The latter uses London calendar-day timestamps and
    a separate full-day completion policy, not an equity-market close.
    Other instruments are judged on the US close.
    """
    if yahoo_symbol == FX_SYMBOL:
        return LONDON_FX
    if market in ("KOSPI", "KOSDAQ") or yahoo_symbol.endswith((".KS", ".KQ")):
        return SEOUL
    return NEW_YORK


def expected_exchange_timezone(provider, yahoo_symbol: str, market=None) -> str:
    """The only zone allowed to set a listing's completed-session bound.

    Shared by the local collector and the hosted market so the two
    cannot drift: an alternate provider's own zone (Naver KR/US,
    Nasdaq), else the zone inferred from the market/symbol suffix
    (KR = Asia/Seoul, US = America/New_York).
    """
    return (PROVIDER_TIMEZONES.get(provider)
            or _inferred_timezone(yahoo_symbol, market))


def trusted_exchange_timezone(zone, provider, yahoo_symbol: str, market=None) -> str:
    """A reported/cached zone, trusted only when it matches the listing.

    The completed-session bound is bound to the listing, never to a
    reported zone on its own: Asia/Seoul or UTC on a US symbol is
    already past its close while New York is still intraday, so
    trusting it would adopt a still-open session's partial bar as a
    final close (and cache it). A mismatched zone is replaced by the
    expected one; UTC is therefore never trusted for the bound.
    Normal Yahoo responses (New York for US, Seoul for .KS/.KQ)
    agree by construction.
    """
    expected = expected_exchange_timezone(provider, yahoo_symbol, market)
    return zone if zone == expected else expected


def complete_through_for(dates, bound: str) -> str:
    """Honest completeness claim for a fetched series.

    ``bound`` is the last completed session. When the provider has not
    published that session's bar yet, the series is only known complete
    through its last bar; claiming the bound would let the cache serve
    the previous session for the full TTL and never guarantee a refetch
    of the final close.
    """
    return dates[-1] if dates and dates[-1] < bound else bound


def _read_cache(path: Path, yahoo_symbol: str, chart_range: str,
                ttl: int, now_epoch: float, *, require_current: bool = True,
                market=None):
    """Read the series and its provenance.

    A record is current only while no session has completed since it
    was fetched that it does not already contain: after the close, a
    series fetched intraday (partial bar excluded) must be replaced by
    the final close, not served from cache until the TTL expires. The
    stale-fallback read passes ``require_current=False`` because there
    an older completed-session series is exactly what is wanted. That
    relaxation never extends to completeness: a record whose
    ``complete_through`` or last bar passes the listing-bound last
    completed session (judged in the expected zone, never the cached
    ``exchange_timezone``) is a miss on both reads, so a poisoned or
    pre-fix record cannot serve a still-open session's partial bar --
    not even as the stale fallback.

    A lagging record (last bar older than the bound: final bar not yet
    published, holiday, or halt) is current only briefly and only when
    it was fetched after the bound session completed; a record fetched
    before that close must refetch immediately after it. This also
    covers pre-fix records that claimed ``complete_through`` = bound
    while missing the bound bar. The stale-fallback read
    (``require_current=False``) is exempt from the short TTL: there an
    older series is exactly what is wanted, with its age named.
    """
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("version") != _cache_version(yahoo_symbol):
            return None
        if record.get("yahoo_symbol") != yahoo_symbol or record.get("chart_range") != chart_range:
            return None
        fetched_at = record.get("fetched_at")
        if not isinstance(fetched_at, (int, float)) or isinstance(fetched_at, bool):
            return None
        age = now_epoch - float(fetched_at)
        if not math.isfinite(age) or age < -_FUTURE_TOLERANCE_SECONDS or age >= ttl:
            return None
        complete_through = record.get("complete_through")
        if (not isinstance(complete_through, str)
                or date.fromisoformat(complete_through).isoformat() != complete_through):
            return None
        dates, closes, volumes = record.get("dates"), record.get("closes"), record.get("volumes")
        if (not isinstance(dates, list) or not isinstance(closes, list)
                or not closes or len(dates) != len(closes)):
            return None
        if dates != sorted(set(dates)) or any(date.fromisoformat(day).isoformat() != day for day in dates):
            return None
        if volumes is not None and (not isinstance(volumes, list) or len(volumes) != len(closes)
                                   or any(not isinstance(v, (int, float)) or isinstance(v, bool)
                                          or not math.isfinite(v) or v < 0 for v in volumes)):
            return None
        if not all(_positive_number(c) for c in closes):
            return None
        if dates[-1] > complete_through:
            return None  # a bar past the completed bound was never a final close
        provider = record.get("provider", YAHOO_SOURCE)
        if provider not in (YAHOO_SOURCE, NAVER_KR, NAVER_US, NASDAQ):
            return None
        zone_name = expected_exchange_timezone(provider, yahoo_symbol, market)
        # Unlike equity cache bounds, correcting the stored timezone
        # cannot recover FX dates that were already mislabelled at parse.
        if yahoo_symbol == FX_SYMBOL and (provider != YAHOO_SOURCE
                or record.get("exchange_timezone") != LONDON_FX):
            return None
        bound = last_completed_session(zone_name, now_epoch).isoformat()
        if complete_through > bound or dates[-1] > bound:
            return None  # claims a session that has not completed: never serve it
        if require_current and dates[-1] < bound:
            # Lagging series. Serve it only as a short-lived negative
            # cache: fetched after the bound session completed (so the
            # provider really had not published it / it was a holiday)
            # and younger than the lagging TTL. Otherwise a session
            # completed since the fetch; refetch its final close.
            if float(fetched_at) < session_close_epoch(zone_name, bound):
                return None
            if age >= min(ttl, LAGGING_CACHE_TTL_SECONDS):
                return None
        adjusted = record.get("adjusted_closes")
        if (not isinstance(adjusted, list) or len(adjusted) != len(closes)
                or any(c is not None and not _positive_number(c) for c in adjusted)):
            adjusted = None
        partial = record.get("partial_session_excluded")
        return {"dates": list(dates), "closes": [float(c) for c in closes], "provider": provider,
                "fetched_at": float(fetched_at),
                "adjusted_closes": adjusted, "currency": record.get("currency"),
                "meta_symbol": record.get("meta_symbol"),
                "instrument_type": record.get("instrument_type"), "exchange_timezone": zone_name,
                "complete_through": complete_through,
                "partial_session_excluded": partial if isinstance(partial, str) else None,
                "listing_identity_confirmed": record.get("listing_identity_confirmed") is True,
                "volumes": [float(v) for v in volumes] if volumes is not None else None}
    except (OSError, ValueError, TypeError):
        return None  # corrupt/unreadable cache is a miss, never an error


def _write_cache(path: Path, symbol: str, yahoo_symbol: str, chart_range: str,
                 parsed: dict, now_epoch: float, provider: str) -> None:
    """Atomically write one cache record (best effort; cache failure is ignored)."""
    try:
        record = {"version": _cache_version(yahoo_symbol), "symbol": symbol,
                  "yahoo_symbol": yahoo_symbol, "chart_range": chart_range,
                  "fetched_at": now_epoch, "provider": provider, "dates": parsed["dates"],
                  "closes": parsed["closes"], "volumes": parsed["volumes"],
                  "adjusted_closes": parsed.get("adjusted_closes"),
                  "currency": parsed.get("currency"), "meta_symbol": parsed.get("meta_symbol"),
                  "listing_identity_confirmed": parsed.get("listing_identity_confirmed") is True,
                  "instrument_type": parsed.get("instrument_type"),
                  "exchange_timezone": parsed.get("exchange_timezone"),
                  "complete_through": parsed["complete_through"],
                  "partial_session_excluded": parsed.get("partial_session_excluded")}
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
        temp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False))
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        pass  # a failed cache write must never fail the collection itself


# --- Fetching --------------------------------------------------------------

def _default_fetch(yahoo_symbol: str, chart_range: str, timeout: int):
    """Fetch one Yahoo chart payload via the repo's ``collectors.request``.

    ``collectors.request`` returns ``None`` (instead of raising) on
    HTTP/network failure, so ``None`` is converted to an error here for
    the retry loop. ``attempts=1``: the outer retry policy owns retries.
    Imported lazily so unit tests with a stubbed fetcher never import
    the collectors stack.
    """
    from collectors import request as collectors_request, request_error_label
    payload = collectors_request(chart_url(yahoo_symbol, chart_range),
                                 timeout=timeout, attempts=1)
    if payload is None:
        detail = request_error_label() or "네트워크/HTTP 오류"
        if re.match(r"HTTP 4[0-9]{2}\b", detail):
            match = re.search(r"Retry-After ([0-9]+(?:\.[0-9]+)?)초", detail)
            raise PriceHistoryUnavailable(
                detail,
                retry_after=float(match.group(1)) if match else None)
        raise RuntimeError("Yahoo chart 응답 없음 (" + detail + ")")
    return payload


class PriceHistoryUnavailable(RuntimeError):
    """The current request was denied or rate-limited.

    ``retry_after`` carries the provider-specified wait in seconds
    when Yahoo sent one (parsed from the transport label), else
    None: only an explicit Retry-After earns a retry, so a bare 429
    still fails fast to the fallback providers.
    """

    def __init__(self, message, *, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def _fetch_with_retry(fetch, yahoo_symbol, chart_range, timeout, attempts, sleep):
    """Bounded fetch retries; ``sleep`` is injectable for tests.

    Total attempts are capped at ``MAX_ATTEMPTS`` whatever the caller
    asks for — never an unbounded retry. A 429/denial carrying an
    explicit Retry-After at or under
    ``RETRY_AFTER_WAIT_CAP_SECONDS`` is retried once per remaining
    attempt after sleeping the full provider-specified wait (never
    less); a longer Retry-After, or one without a header, fails fast
    so alternate providers/partial collection take over instead of
    re-hitting Yahoo early.
    """
    total = min(max(1, attempts), MAX_ATTEMPTS)
    for attempt in range(1, total + 1):
        try:
            payload = fetch(yahoo_symbol, chart_range, timeout)
            if payload is None:
                raise RuntimeError("Yahoo chart 응답 없음 (네트워크/HTTP 오류)")
            return payload, attempt, None
        except PriceHistoryUnavailable as exc:
            retry_after = getattr(exc, "retry_after", None)
            if (attempt == total or retry_after is None
                    or not (0 <= retry_after <= RETRY_AFTER_WAIT_CAP_SECONDS)):
                return None, attempt, exc
            sleep(max(retry_after,
                      BACKOFF_BASE_SECONDS * BACKOFF_FACTOR ** (attempt - 1)))
        except Exception as exc:
            if attempt == total:
                return None, attempt, exc
            sleep(BACKOFF_BASE_SECONDS * BACKOFF_FACTOR ** (attempt - 1))


def _expected_currency(symbol, yahoo_symbol, market):
    if market in ("KOSPI", "KOSDAQ") or yahoo_symbol.endswith((".KS", ".KQ")):
        return "KRW"
    if market in ("NASDAQ", "NYSE", "AMEX"):
        return "USD"
    if yahoo_symbol == FX_SYMBOL:
        return "KRW"
    if yahoo_symbol.startswith("^") or "=" in yahoo_symbol:
        return None  # indices/FX: currency varies, do not guess
    return "USD" if re.fullmatch(r"[A-Za-z]{1,6}(?:[.-][A-Za-z])?", symbol or "") else None


def _check_identity(parsed, symbol, yahoo_symbol, market):
    """Reject a series that names another instrument or currency.

    Known limitation: when meta.symbol is absent the symbol check
    cannot run; only the currency check (when expected and present)
    guards identity then.
    """
    meta_symbol = parsed.get("meta_symbol")
    if yahoo_symbol == FX_SYMBOL and (
            parsed.get("exchange_timezone") != LONDON_FX or meta_symbol != FX_SYMBOL
            or parsed.get("instrument_type") != "CURRENCY" or parsed.get("currency") != "KRW"):
        raise ValueError("USD/KRW 공급처의 런던 관측일·상품·통화를 확인할 수 없습니다.")
    if meta_symbol is not None:
        normalise = lambda value: str(value).upper().replace(".", "-")
        if normalise(meta_symbol) != normalise(yahoo_symbol):
            raise ValueError(f"종목 불일치: 응답 심볼 {meta_symbol} != 요청 {yahoo_symbol}")
    expected = _expected_currency(symbol, yahoo_symbol, market)
    currency = parsed.get("currency")
    if expected and currency and currency != expected:
        raise ValueError(f"통화 불일치: 응답 {currency} != 기대 {expected}")
    if expected and not currency:
        # Only for displaying technical indicators. Keep the provider field
        # empty in both local and hosted caches so a read repeats this check.
        parsed["inferred_currency"] = expected


def _missing(symbol: str, yahoo_symbol: str, reason: str, attempts: int) -> dict:
    return {"status": "missing", "symbol": symbol, "yahoo_symbol": yahoo_symbol,
            "reason": reason, "data_points": 0, "as_of": None,
            "cached": False, "attempts": attempts}


def _adjusted_complete(parsed):
    """True when every session has a usable adjusted close.

    This is the same completeness rule technical_analysis applies
    before switching its indicator series to adjusted closes, so the
    recorded price_basis names the basis actually calculated on.
    """
    closes, adjusted = parsed.get("closes"), parsed.get("adjusted_closes")
    return (isinstance(adjusted, list) and isinstance(closes, list)
            and len(adjusted) == len(closes) and bool(closes)
            and all(_positive_number(value) for value in adjusted))


def _history(symbol, yahoo_symbol, parsed, provider, attempts, chart_range, *,
             cached=False, note=None, now_epoch=None, stale_fallback=False):
    result = {"status": "ok", "symbol": symbol, "yahoo_symbol": yahoo_symbol,
              "dates": parsed["dates"], "closes": parsed["closes"], "volumes": parsed["volumes"],
              "data_points": len(parsed["closes"]), "as_of": parsed["dates"][-1],
              "cached": cached, "attempts": attempts, "source": provider, "chart_range": chart_range,
              # Every adopted bar is a completed session; complete_through
              # is the bound that was applied, in the exchange timezone.
              "complete_through": parsed.get("complete_through")}
    if parsed.get("partial_session_excluded"):
        # Explicit, never silent: today's still-open session was present
        # in the provider payload and was not adopted as a close.
        result["partial_session_excluded"] = parsed["partial_session_excluded"]
    result["currency"] = parsed.get("currency") or parsed.get("inferred_currency")
    if parsed.get("inferred_currency"):
        result["currency_inferred"] = True
        note = " · ".join(filter(None, (note, "공급처 통화 정보가 없어 상장 시장 기준으로 통화를 추정했습니다.")))
    # price_basis names the series technical indicators are actually
    # calculated on: complete Yahoo adjusted closes switch the basis
    # to adjusted (technical_analysis does the same switch); an
    # incomplete/absent adjustment stays raw, alternate providers
    # stay unconfirmed.
    if provider == YAHOO_SOURCE and _adjusted_complete(parsed):
        result["price_basis"] = PRICE_BASIS_ADJUSTED
    elif provider == YAHOO_SOURCE:
        result["price_basis"] = PRICE_BASIS_RAW
    else:
        result["price_basis"] = PRICE_BASIS_UNCONFIRMED
    if provider == YAHOO_SOURCE:
        result.update(adjusted_closes=parsed.get("adjusted_closes"),
                      instrument_type=parsed.get("instrument_type"), exchange_timezone=parsed.get("exchange_timezone"))
    if cached:
        # Cache use is never silent: record the age (from the
        # original collection time, preserved through merges) and a
        # warning naming it. A stale fallback is named as expired,
        # distinct from a within-TTL hit.
        fetched_at = parsed.get("fetched_at")
        age = None
        if isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool):
            reference = time.time() if now_epoch is None else float(now_epoch)
            age = max(0.0, reference - float(fetched_at))
            result["cache_age_seconds"] = round(age, 1)
            result["cache_fetched_at"] = datetime.fromtimestamp(
                float(fetched_at), timezone.utc).isoformat()
        age_text = (f"약 {age / 3600:.1f}시간 전 수집" if age is not None and age >= 3600
                    else f"약 {age:.0f}초 전 수집" if age is not None
                    else "수집 시각 미확인")
        warning = (f"{symbol}: 공개 조회 실패로 만료된 가격 이력 캐시를 사용했습니다 "
                   f"({age_text}, 마지막 거래일 {result['as_of']}). 최신 세션이 아닐 수 있습니다."
                   if stale_fallback else
                   f"{symbol}: 가격 이력 캐시 사용 ({age_text}, 기본 TTL {CACHE_TTL_SECONDS}초, "
                   f"마지막 거래일 {result['as_of']}).")
        result["warnings"] = [warning]
        note = " · ".join(filter(None, (note, warning)))
    if note:
        result["reason"] = note
    return result


def _recent(series, today, days=FALLBACK_CACHE_DAYS):
    if series is None:
        return False
    age = (today - date.fromisoformat(series["dates"][-1])).days
    return 0 <= age <= days


# How far behind the last completed session a cached close may lag
# and still be used (as a disclosed partial reference) when every
# live channel fails. Matches the live completed-close window in
# price_history_sources.fetch_completed_close_quote.
COMPLETED_CLOSE_MAX_LAG_DAYS = 7


def cached_completed_close(symbol, yahoo_symbol=None, market=None, *,
                           asset_type=None, cache_dir=None, now=None):
    """Last completed daily close from the price-history cache, or None.

    Cache-only: this never touches the network, so the quote-refresh
    stage can fall back to a series the technical stage already
    collected (often minutes earlier) instead of re-probing Yahoo,
    Naver and Nasdaq live and failing the same way. Both cached
    ranges are read (the technical stage writes the long range, other
    paths the one-year range) and the candidate with the latest
    session, then the latest collection time, wins. Identity and
    currency get the same checks as a fresh series; a record fetched
    before its last session closed cannot contain that session's
    final bar and is rejected as inconsistent.

    The result names its provider, session date, currency, cache age
    and whether the close is *current* (the freshest obtainable, see
    ``market_sessions.completed_close_is_current``). A close lagging
    the last completed session by more than
    ``COMPLETED_CLOSE_MAX_LAG_DAYS`` calendar days is not returned at
    all: beyond that window it is not a valuation reference.
    """
    yahoo_sym = yahoo_symbol or symbol
    if not isinstance(symbol, str) or not _SYMBOL_RE.fullmatch(symbol) \
            or not _SYMBOL_RE.fullmatch(yahoo_sym or ""):
        return None
    directory = Path(cache_dir) if cache_dir is not None else default_cache_dir()
    now_epoch = time.time() if now is None else float(now)
    candidates = []
    for chart_range in (DEFAULT_CHART_RANGE, TOTAL_RETURN_CHART_RANGE):
        path = _cache_path(directory, yahoo_sym, chart_range)
        # The session-lag window below is the real guard; the TTL here
        # only bounds how old a record may be and still be considered.
        record = _read_cache(path, yahoo_sym, chart_range, 31 * 86400,
                             now_epoch, require_current=False, market=market)
        if record is None:
            continue
        try:
            _check_identity(record, symbol, yahoo_sym, market)
        except ValueError:
            continue
        provider = record["provider"]
        currency = record.get("currency")
        # Valuation needs the same listing evidence as a live close.
        # Unnamed or inferred-currency series are still readable for indicators.
        if (not currency or (provider == NAVER_US and not record['listing_identity_confirmed'])
                or (provider == YAHOO_SOURCE and not record.get('meta_symbol'))):
            continue
        zone = expected_exchange_timezone(provider, yahoo_sym, market)
        day = date.fromisoformat(record["dates"][-1])
        bound = last_completed_session(zone, now_epoch)
        if day > bound or (bound - day).days > COMPLETED_CLOSE_MAX_LAG_DAYS:
            continue
        fetched_at = float(record["fetched_at"])
        if fetched_at < session_close_epoch(zone, day) - SESSION_CLOSE_GRACE_SECONDS:
            continue  # collected before this session closed: not its final bar
        candidates.append((day, fetched_at, provider, zone, currency, record))
    if not candidates:
        return None
    day, fetched_at, provider, zone, currency, record = max(
        candidates, key=lambda row: (row[0], row[1]))
    from decimal import Decimal
    price = format(Decimal(str(record["closes"][-1])).normalize(), "f")
    display_provider = "Yahoo Finance" if provider == YAHOO_SOURCE else provider
    if provider == YAHOO_SOURCE:
        url = "https://finance.yahoo.com/quote/" + quote(yahoo_sym, safe="") + "/"
    elif provider == NAVER_KR:
        url = naver_kr_url(yahoo_sym)
    elif provider == NAVER_US:
        url = ("https://m.stock.naver.com/worldstock/stock/"
               + quote(symbol, safe="") + "/total")
    else:  # NASDAQ
        url = ("https://www.nasdaq.com/market-activity/"
               + ("etf/" if asset_type in ("fund", "etf") else "stocks/")
               + quote(yahoo_sym, safe="") + "/historical")
    at = datetime.fromtimestamp(
        session_close_epoch(zone, day) - SESSION_CLOSE_GRACE_SECONDS,
        timezone.utc)
    return {"provider": display_provider, "url": url,
            "observed_at": at.isoformat(), "session_date": day.isoformat(),
            "price": price, "currency": currency,
            "fresh": completed_close_is_current(day, zone, fetched_at, now_epoch),
            "fetched_at": datetime.fromtimestamp(fetched_at, timezone.utc).isoformat(),
            "cache_age_seconds": round(max(0.0, now_epoch - fetched_at), 1)}


def get_price_history(symbol: str, *, yahoo_symbol: str | None = None,
                      chart_range: str = DEFAULT_CHART_RANGE,
                      cache_dir=None, ttl: int = CACHE_TTL_SECONDS,
                      attempts: int = MAX_ATTEMPTS,
                      timeout: int = TIMEOUT_SECONDS,
                      fetch=None, sleep=None, asset_type=None, market=None, import_dir=None,
                      technical_fallback: bool = False, now=None) -> dict:
    """Use one price series per ticker. Record its source and last session.

    Only completed sessions are adopted as closes, from every provider:
    a still-open session's partial bar is excluded and named in
    ``partial_session_excluded``, and the cache is invalidated once a
    new session completes so the final close replaces it. ``now`` is
    epoch seconds, injectable for tests like ``fetch``/``sleep``.
    """
    yahoo_sym = yahoo_symbol or symbol
    attempts_used = 0
    try:
        if (not isinstance(symbol, str) or len(symbol) > 40 or not _SYMBOL_RE.fullmatch(symbol)
                or not _SYMBOL_RE.fullmatch(yahoo_sym or "")):
            return _missing(symbol, yahoo_sym, "잘못된 심볼", 0)
        directory = Path(cache_dir) if cache_dir is not None else default_cache_dir()
        path = _cache_path(directory, yahoo_sym, chart_range)
        now_epoch = time.time() if now is None else float(now)
        today = datetime.fromtimestamp(now_epoch, timezone.utc).date()
        cached = _read_cache(path, yahoo_sym, chart_range, ttl, now_epoch, market=market)
        if cached is not None and _recent(cached, today, STALE_SERIES_DAYS):
            try:
                _check_identity(cached, symbol, yahoo_sym, market)
            except ValueError:
                cached = None  # wrong instrument/currency in cache: refetch
            else:
                return _history(symbol, yahoo_sym, cached, cached['provider'], 0, chart_range,
                                cached=True, now_epoch=now_epoch)

        payload, attempts_used, error = _fetch_with_retry(
            fetch or _default_fetch, yahoo_sym, chart_range, timeout, attempts, sleep or time.sleep)
        if error is None:
            try:
                expected_zone = expected_exchange_timezone(YAHOO_SOURCE, yahoo_sym, market)
                parsed = parse_yahoo_chart(payload, expected_zone=expected_zone)
                _check_identity(parsed, symbol, yahoo_sym, market)
                zone_name = trusted_exchange_timezone(
                    parsed.get("exchange_timezone"), YAHOO_SOURCE, yahoo_sym, market)
                parsed["exchange_timezone"] = zone_name
                parsed, partial = truncate_incomplete(parsed, zone_name, now_epoch)
                if not parsed["dates"]:
                    raise ValueError('완료된 세션의 종가가 없습니다 (미완성 당일 봉만 있음)')
                if not _recent(parsed, today, STALE_SERIES_DAYS):
                    raise ValueError(f"오래된 가격 이력: 마지막 세션 {parsed['dates'][-1]}이(가) "
                                     f"{STALE_SERIES_DAYS}일보다 오래돼 현재 시리즈로 채택하지 않습니다.")
                parsed["partial_session_excluded"] = partial
                parsed["complete_through"] = complete_through_for(
                    parsed["dates"],
                    last_completed_session(zone_name, now_epoch).isoformat())
            except ValueError as exc:
                error = exc
            else:
                _write_cache(path, symbol, yahoo_sym, chart_range, parsed, now_epoch, YAHOO_SOURCE)
                return _history(symbol, yahoo_sym, parsed, YAHOO_SOURCE, attempts_used, chart_range)

        detail = str(error)[:200] or type(error).__name__
        providers = alternate_sources(symbol, yahoo_sym) if chart_range == DEFAULT_CHART_RANGE else ()
        for provider in providers:
            try:
                parsed = fetch_alternate(provider, symbol, yahoo_sym, market, asset_type, timeout,
                                         now=now_epoch)
                _check_identity(parsed, symbol, yahoo_sym, market)
                if not _recent(parsed, today, STALE_SERIES_DAYS):
                    raise ValueError('최근 거래일 자료 없음 (오래된 시리즈)')
                parsed["complete_through"] = complete_through_for(
                    parsed["dates"], last_completed_session(
                        PROVIDER_TIMEZONES[provider], now_epoch).isoformat())
            except NetworkError as exc:
                detail += f' · {provider}: ' + (f'HTTP {exc.status}' if exc.status else exc.category or '연결 실패')
            except ValueError as exc:
                detail += f' · {provider}: ' + str(exc)[:100]
            except Exception as exc:
                detail += f' · {provider}: ' + type(exc).__name__
            else:
                _write_cache(path, symbol, yahoo_sym, chart_range, parsed, now_epoch, provider)
                return _history(symbol, yahoo_sym, parsed, provider, attempts_used, chart_range,
                                note=f'Yahoo 조회 실패 ({detail}) · 대체 출처에서 수집했습니다.')

        if chart_range == DEFAULT_CHART_RANGE:
            imports = Path(import_dir) if import_dir is not None else _data_dir() / 'price_history_imports'
            file = imports / (symbol + '.csv')
            if file.is_file():
                try:
                    zone_name = _inferred_timezone(yahoo_sym, market)
                    parsed = read_import(file, last_completed_session(zone_name, now_epoch),
                                         current_session(zone_name, now_epoch))
                    parsed["complete_through"] = complete_through_for(
                        parsed["dates"],
                        last_completed_session(zone_name, now_epoch).isoformat())
                    _check_identity(parsed, symbol, yahoo_sym, market)
                    if not _recent(parsed, today, STALE_SERIES_DAYS):
                        raise ValueError(f'최근 {STALE_SERIES_DAYS}일 내 거래일 자료가 없습니다.')
                except (OSError, ValueError) as exc:
                    detail += ' · CSV: ' + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                else:
                    return _history(symbol, yahoo_sym, parsed, '사용자 CSV', attempts_used, chart_range,
                                    note='공개 조회 실패로 사용자가 저장한 종가를 사용했습니다.')

        cached = _read_cache(path, yahoo_sym, chart_range, FALLBACK_CACHE_DAYS * 86400, now_epoch,
                             require_current=False, market=market)
        if cached is not None:
            try:
                # The stale fallback gets the same identity check as
                # the fresh-cache read: a wrong instrument/currency
                # record is a miss, never a fallback series.
                _check_identity(cached, symbol, yahoo_sym, market)
            except ValueError:
                cached = None
        if _recent(cached, today):
            # Expired-cache fallback (local only; hosted never
            # substitutes an expired series -- see README): named
            # with its age, never as a fresh fetch.
            return _history(symbol, yahoo_sym, cached, cached['provider'], attempts_used, chart_range,
                            cached=True, now_epoch=now_epoch, stale_fallback=True,
                            note='공개 조회 실패로 최근에 저장한 종가를 사용했습니다.')
        if chart_range == TOTAL_RETURN_CHART_RANGE and technical_fallback:
            # This job already tried Yahoo for this ticker. Use the short
            # cache or alternate daily providers after an extended failure.
            def fetch_short(_ticker, _range, _timeout):
                raise PriceHistoryUnavailable(detail)

            fallback = get_price_history(
                symbol, yahoo_symbol=yahoo_sym, cache_dir=directory, ttl=ttl,
                attempts=attempts, timeout=timeout, fetch=fetch_short, sleep=sleep,
                asset_type=asset_type, market=market, import_dir=import_dir, now=now_epoch)
            fallback["attempts"] = attempts_used
            fallback["extended_history_reason"] = detail
            return fallback
        return _missing(symbol, yahoo_sym, detail, attempts_used)
    except Exception as exc:
        return _missing(symbol, yahoo_sym, str(exc)[:200] or type(exc).__name__, attempts_used)


def technical_price_window(history):
    """Use the trailing one year of raw daily observations for existing indicators."""
    if history.get("chart_range") != TOTAL_RETURN_CHART_RANGE:
        return history
    dates = history["dates"]
    last = date.fromisoformat(dates[-1])
    try:
        cutoff = last.replace(year=last.year - 1)
    except ValueError:  # February 29
        cutoff = last.replace(year=last.year - 1, day=28)
    start = bisect_left(dates, cutoff.isoformat())
    if start == 0:
        return history
    window = {**history, "dates": dates[start:], "closes": history["closes"][start:],
              "volumes": history["volumes"][start:] if history["volumes"] is not None else None,
              "adjusted_closes": history["adjusted_closes"][start:] if history.get("adjusted_closes") else None,
              "data_points": len(dates) - start}
    # The window's own adjusted completeness decides the basis the
    # indicators use; an early missing adjustment outside the window
    # must not keep the label raw, nor a gap inside it adjusted.
    if window.get("source") == YAHOO_SOURCE:
        window["price_basis"] = (PRICE_BASIS_ADJUSTED if _adjusted_complete(window)
                                 else PRICE_BASIS_RAW)
    return window


def get_price_histories(symbols, **kwargs) -> dict:
    """Fetch history for several symbols; a failure in one never blocks others."""
    results = {}
    for symbol in symbols or []:
        results[symbol] = get_price_history(symbol, **kwargs)
    return results
