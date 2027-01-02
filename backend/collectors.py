# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public evidence only. News content is untrusted input, never executable instructions."""
from __future__ import annotations
import calendar
import copy
import csv
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from threading import Lock, local
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, quote, urlsplit
from defusedxml import ElementTree as ET
from common import (NetworkError, evidence, plain, now, stamp, age_seconds, decimal,
                    freshness, provider_gate)
from common import request as _transport_request
from broker import fresh_completed_close_position, yahoo_symbol
from market_sessions import NEW_YORK, SEOUL, last_completed_session
from price_history import COMPLETED_CLOSE_MAX_LAG_DAYS, cached_completed_close
from price_history_sources import (NAVER_KR, NAVER_US, NASDAQ, fetch_naver_quote,
                                   reset_channel_circuits)

# Yahoo rejects the previous bare ``User-Agent: EquityLens/1.0`` far more
# aggressively than a normal browser request (2026-12-11 run: every Yahoo
# chart/RSS call failed, and a bare curl got HTTP 429 minutes later). The
# headers below identify a browser, not a person; SEC/DART keep using
# their own credentialled User-Agent in official_sources.py.
_BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
# Longest Retry-After wait a collector call will sleep through. The
# Yahoo worker subprocess is bounded by EQUITY_YAHOO_TIMEOUT (default
# 45s), so a single wait must stay well below that. A longer
# provider-specified Retry-After is NOT truncated to this cap: the
# retry is abandoned and the circuit breaker rests the provider for
# the full Retry-After (see common.request), so no request goes out
# before the provider-specified time.
_RATE_LIMIT_WAIT_CAP_SECONDS = 15.0

# Collectors run concurrently. The diagnostic belongs to the current request thread.
_request_state = local()


def request_error_label():
    """Short label for this thread's last request failure."""
    err = getattr(_request_state, 'error', None)
    if not isinstance(err, dict):
        return None
    status = err.get("status")
    kind = err.get("kind") or "request failed"
    if isinstance(status, int) and status:
        retry_after = err.get("retry_after")
        suffix = ("; Retry-After %g초" % retry_after
                  if isinstance(retry_after, (int, float)) and retry_after > 0 else "")
        if status == 429 and kind == "circuit_open":
            return "HTTP 429 (rate limit; 공급처 회로차단 중%s)" % suffix
        if status == 429:
            return "HTTP 429 (rate limit%s)" % suffix
        if kind == "redirect":
            return "HTTP %d (리다이렉트 미추종)" % status
        return "HTTP %d (%s%s)" % (status, kind, suffix)
    if kind == "timeout":
        return "timeout (응답 시간 초과)"
    if kind == "connection":
        return "connection (연결 실패)"
    return kind


class CollectionError(ValueError):
    """A collection failure whose cause label survives thread boundaries.

    ``request`` records its cause in thread-local state, which the
    bundle collectors (running on worker threads) used to lose: the
    main thread read its own empty label and reported a bare
    ``ValueError`` for RSS/FRED failures. Raising this instead carries
    the label (429 vs 400 vs timeout) with the exception itself.
    """

    def __init__(self, message, label=None):
        super().__init__(message)
        self.label = label or message


def request(url, *, raw=False, timeout=25, attempts=3, sleep=None, max_bytes=8_000_000,
            retry_rate_limit_without_header=True, headers=None):
    """Fetch JSON or raw bytes through the unified ``common.request``.

    Same policy as every other transport: no redirects (known
    limitation: a feed that answers 3xx fails as a redirect error
    instead of being followed, even to another public host),
    ``max_bytes`` cap, public hosts only (configured feed URLs cannot
    reach private addresses), provider spacing/circuit breaker,
    Retry-After-aware retries for 429/5xx. Returns None on final
    failure and records the
    distinguishable cause in thread-local state (see
    ``request_error_label()``); ``sleep`` is injectable for tests. No
    URL is ever logged (FRED URLs carry an API key in the query string).
    """
    _request_state.error = None
    try:
        result = _transport_request(
            url, headers={**_BROWSER_HEADERS, **(headers or {})},
            raw=raw, timeout=timeout,
            attempts=min(max(1, attempts), 3), max_bytes=max_bytes,
            public_only=True, sleep=sleep, max_retry_delay=_RATE_LIMIT_WAIT_CAP_SECONDS,
            retry_rate_limit_without_header=retry_rate_limit_without_header)
    except NetworkError as exc:
        _request_state.error = {"status": exc.status or None,
                                "kind": exc.category or "HTTPError",
                                "retry_after": exc.retry_after}
        return None
    except ValueError as exc:
        # Oversized response, undecodable JSON, or a blocked configured URL.
        _request_state.error = {"status": None, "kind": str(exc)[:80] or "ValueError"}
        return None
    _request_state.error = None
    return result


def news_time(value):
    result = stamp(value)
    if result:
        return result.isoformat()
    try:
        result = parsedate_to_datetime(value)
        return result.isoformat() if result.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def filter_evidence(items, lookback_hours, warnings=None):
    """Dedupe and apply the news lookback window.

    News without a parseable date cannot pass the lookback check: its
    age is unknown, so presenting it as current would be invented
    freshness. Such items are excluded and counted in ``warnings``
    (when supplied) instead of silently passing. Future-dated items
    are excluded the same way. Non-news evidence (indicators with an
    observation period, filings) keeps its own dating.
    """
    unique = {}
    dateless_news = future_dated = 0
    for item in items:
        age = age_seconds(item.get('observed_at'))
        if age is not None and age < -300:
            future_dated += 1
            continue
        if item['kind'] == 'news':
            if age is None:
                dateless_news += 1
                continue
            if age > lookback_hours * 3600:
                continue
        old = unique.get(item['id'])
        if old:
            item['symbols'] = sorted(set(old.get('symbols', []) + item.get('symbols', [])))
        unique[item['id']] = item
    if warnings is not None:
        if dateless_news:
            warnings.append(f'날짜를 확인할 수 없는 뉴스 {dateless_news}건은 룩백 기간 확인 불가로 제외했습니다.')
        if future_dated:
            warnings.append(f'미래 시각으로 표시된 자료 {future_dated}건은 시각 오류로 제외했습니다.')
    return sorted(unique.values(), key=lambda x: x.get('observed_at') or '', reverse=True)


def rss(provider, url, limit=12, timeout=25):
    payload = request(url, raw=True, timeout=timeout, attempts=1)
    if payload is None:
        raise CollectionError('empty RSS response', request_error_label())
    root = ET.fromstring(payload)
    rows = []
    for entry in root.iter():
        if entry.tag.split('}')[-1] not in ('item', 'entry'):
            continue
        values = {child.tag.split('}')[-1]: child for child in entry}
        def text(key):
            e = values.get(key)
            return ''.join(e.itertext()) if e is not None else ''
        link = text('link')
        if not link and values.get('link') is not None:
            link = values['link'].get('href', '')
        published = next((text(k) for k in ('pubDate', 'published', 'date', 'updated') if text(k)), '')
        try:
            rows.append(evidence(provider, text('title'), link, text('description') or text('summary'),
                                 news_time(published), content_scope='RSS 제목·요약; 원문 미확인'))
        except ValueError:
            continue
    return sorted(rows, key=lambda x: x.get('observed_at') or '', reverse=True)[:limit]


def _yahoo_fetch(symbol, news_count=8, *, news_only=False, emit=None):
    # One chart request replaces get_info's multiple cookie/fundamentals requests.
    # ``emit(items, warnings)`` snapshots progress after each stage so a
    # worker timeout in the parent can keep the quote already received
    # instead of discarding it with the still-running news fetch.
    results, errors = [], []
    if not news_only:
        try:
            url = 'https://query1.finance.yahoo.com/v8/finance/chart/' + quote(symbol, safe='') + '?interval=1d&range=5d'
            # attempts=2: one retry when Yahoo answers 429 with an
            # explicit Retry-After inside the wait cap. A headerless
            # 429 is not retried one second later: that re-hit almost
            # never succeeds, doubles the request count against a
            # rate-limited provider, and can extend the limit window;
            # the fallback channels take over instead.
            payload = request(url, timeout=12, attempts=2,
                              retry_rate_limit_without_header=False)
            rows = ((payload or {}).get('chart') or {}).get('result') or []
            info = rows[0]['meta'] if rows else {}
            # Identity: a response naming another instrument or the wrong
            # currency for a Korean listing is not this symbol's quote.
            # URL and currency alone do not establish listing identity.
            meta_symbol = info.get('symbol')
            if not isinstance(meta_symbol, str) or meta_symbol.upper() != str(symbol).upper():
                raise ValueError('chart symbol missing or mismatch')
            if symbol.endswith(('.KS', '.KQ')) and info.get('currency') not in (None, 'KRW'):
                raise ValueError('chart currency mismatch')
            price, at = info.get('regularMarketPrice'), news_time(info.get('regularMarketTime'))
            if price is None or decimal(price)<=0 or not info.get('currency') or not at:
                raise ValueError('no valid chart quote')
            # chartPreviousClose is the close before the chart window,
            # not the previous session's close: keep its own name.
            details = {'regularMarketPrice': price, 'chartPreviousClose': info.get('chartPreviousClose'),
                       'regularMarketVolume': info.get('regularMarketVolume'), 'currency': info['currency'],
                       'listing_symbol': meta_symbol}
            results.append(evidence('Yahoo Finance', f'{symbol} 시세',
                'https://finance.yahoo.com/quote/' + quote(symbol, safe='') + '/',
                json.dumps(details, ensure_ascii=False), at, kind='quote', symbols=[symbol],
                quality=freshness(at), content_scope='Yahoo 공개 chart 관측값; 실시간·제공 지속성 보장 없음'))
        except Exception as exc:
            label = getattr(exc, 'label', None) or request_error_label() or type(exc).__name__
            errors.append(f'{symbol}: Yahoo chart 시세 실패 ({label})')
        if emit is not None:
            emit(list(results), list(errors))
    if news_count > 0 and any('HTTP 429' in error for error in errors):
        # The chart call was just rate-limited: the RSS headline feed
        # is the same provider and non-essential next to the quote, so
        # it is skipped without a request instead of re-hitting Yahoo
        # inside its limit window. The gap stays named as a warning.
        errors.append(f'{symbol}: Yahoo RSS 뉴스 실패 (HTTP 429; 공급처 회로차단 중)')
        if emit is not None:
            emit(list(results), list(errors))
    elif news_count > 0:
        try:
            # RSS failure must not discard a quote already received.
            items = rss('Yahoo Finance', 'https://finance.yahoo.com/rss/headline?' + urlencode({'s': symbol}),
                        limit=news_count, timeout=12)
            for item in items:
                item['symbols'] = [symbol]
            results.extend(items)
        except Exception as exc:
            label = getattr(exc, 'label', None) or request_error_label() or type(exc).__name__
            errors.append(f'{symbol}: Yahoo RSS 뉴스 실패 ({label})')
        if emit is not None:
            emit(list(results), list(errors))
    return results, errors


_YAHOO_RESULT = "EQUITY_YAHOO_RESULT="
_YAHOO_CACHE = {}


_YAHOO_CACHE_MAX = 256


def _yahoo_cache_put(key, value):
    _YAHOO_CACHE[key] = value
    while len(_YAHOO_CACHE) > _YAHOO_CACHE_MAX:
        _YAHOO_CACHE.pop(next(iter(_YAHOO_CACHE)))


def reset_yahoo_cache():
    _YAHOO_CACHE.clear()
    reset_channel_circuits()
    reset_channel_cache()


def _parse_worker_output(stdout):
    """Last complete result snapshot a Yahoo worker printed, or None."""
    if not stdout:
        return None
    for line in reversed(stdout.splitlines()):
        marker = line.rfind(_YAHOO_RESULT)
        if marker < 0:
            continue
        try:
            payload = json.loads(line[marker + len(_YAHOO_RESULT):])
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        items, warnings = payload.get('sources'), payload.get('warnings')
        if (isinstance(items, list) and isinstance(warnings, list)
                and all(isinstance(x, dict) for x in items)
                and all(isinstance(x, str) for x in warnings)):
            return items, warnings
    return None


def _yahoo_worker(symbol, news_count=8, *, news_only=False):
    """Bound the entire Yahoo lookup in a separate, terminable process.

    Thread future timeouts alone cannot stop blocked network calls. Keep
    the worker independent of holdings and preserve the existing return
    shape. The worker prints a snapshot after the quote stage and after
    the news stage; on timeout the parent kills it and returns the
    latest snapshot, so a quote already received is not discarded just
    because the RSS stage hung.
    """
    timeout = 45.0
    try:
        timeout = float(os.getenv('EQUITY_YAHOO_TIMEOUT', '45'))
        if not 5 <= timeout <= 120:
            raise ValueError('invalid Yahoo timeout')
        count = int(news_count)
        if not 0 <= count <= 50:
            raise ValueError('invalid news count')
        worker = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '--yahoo-news-worker' if news_only else '--yahoo-worker', str(symbol), str(count)],
            cwd=Path(__file__).resolve().parent,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding='utf-8', errors='replace',
        )
        try:
            stdout, _stderr = worker.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            worker.kill()
            stdout, _stderr = worker.communicate()
            partial = _parse_worker_output(stdout)
            note = f'{symbol}: Yahoo 시세·뉴스 조회 {timeout:g}초 제한 초과'
            if partial is not None and partial[0]:
                items, warnings = partial
                return items, [*warnings, note + '; 이미 받은 부분 결과를 사용합니다.']
            if partial is not None:
                return [], [*partial[1], note + '; 해당 공개 자료 생략']
            return [], [note + '; 해당 공개 자료 생략']
        parsed = _parse_worker_output(stdout)
        if parsed is None:
            return [], [f'{symbol}: Yahoo 조회 결과 형식 오류; 해당 공개 자료 생략']
        items, warnings = parsed
        if worker.returncode != 0 and items:
            warnings = [*warnings, f'{symbol}: Yahoo 조회 작업이 비정상 종료해 부분 결과만 사용합니다.']
        elif worker.returncode != 0:
            return [], [f'{symbol}: Yahoo 조회 작업 실패; 해당 공개 자료 생략']
        return items, warnings
    except Exception as exc:
        return [], [f'{symbol}: Yahoo 조회 실패 ({type(exc).__name__}); 해당 공개 자료 생략']


def _naver_quote_evidence(symbol, market=None):
    quote_row = (fetch_naver_quote(symbol) if market is None
                 else fetch_naver_quote(symbol, market=market))
    if quote_row is None:
        return None
    at = quote_row['observed_at']
    return evidence(quote_row['provider'], f'{symbol} 시세', quote_row['url'],
                    {'regularMarketPrice': quote_row['price'], 'currency': quote_row['currency'], 'listing_symbol': symbol},
                    at, kind='quote', symbols=[symbol], quality=freshness(at), structured=True,
                    content_scope='네이버페이 증권 공개 일반장 가격 관측값')


def _try_naver_quote(symbol, market, items, warnings):
    """Append a same-listing Naver quote when ``items`` has none."""
    if any(item.get('kind') == 'quote' for item in items):
        return items, warnings
    try:
        alternate = _naver_quote_evidence(symbol, market)
    except NetworkError as exc:
        detail = (f'HTTP {exc.status} 후 공급처 회로차단 중'
                  if exc.category == 'channel_circuit' else
                  f'HTTP {exc.status}' if exc.status else exc.category or '연결 실패')
        return items, [*warnings, f'{symbol}: 네이버 대체 시세 실패 ({detail})']
    except ValueError:
        return items, [*warnings, f'{symbol}: 네이버 대체 시세의 응답·종목·통화·관측 시각 확인 실패']
    if alternate is None:
        return items, warnings
    if alternate.get('quality') == '최근 관측':
        # A named, current alternate quote fully covers the quote stage;
        # keep the original outage visible on its own evidence, not as
        # an unresolved missing-data warning. Never discard RSS errors
        # or ambiguous worker/transport failures.
        quote_failure = [warning for warning in warnings if
                         warning.startswith(f'{symbol}: Yahoo chart 시세 실패 (')
                         or warning.startswith(f'{symbol}: Yahoo 공급처 회로차단 중 (')]
        if quote_failure:
            alternate['fallback_reason'] = ' · '.join(quote_failure)
            alternate['content_scope'] += ' · 대체 경로: ' + alternate['fallback_reason']
            warnings = [warning for warning in warnings if warning not in quote_failure]
        return ([*items, alternate],
                [*warnings, f'{symbol}: Yahoo 시세 대체 확보 · {alternate["provider"]}'])
    return ([*items, alternate],
            [*warnings, f'{symbol}: Yahoo 시세 누락으로 {alternate["provider"]} 시세 사용'])


def _try_cached_close(symbol, market, asset_type, items, warnings):
    """Append the cached completed daily close when no quote arrived.

    The price-history cache already holds the last completed
    session's close for most positions (the technical stage collects
    it), so a Yahoo 429 plus a Naver 409 plus a Nasdaq timeout no
    longer means "no price" while that close sits on disk. A close
    that is current (the freshest obtainable; see
    ``market_sessions.completed_close_is_current``) fully covers the
    quote stage: the original outage stays visible on the evidence
    itself, and the note is informational, not a partial reason. An
    older close is still attached as a disclosed reference, but the
    failure warnings stay and the report remains partial. RSS/news
    failures are never discarded either way.
    """
    if any(item.get('kind') == 'quote' for item in items):
        return items, warnings
    base_symbol = symbol.split('.')[0] if symbol.endswith(('.KS', '.KQ')) else symbol
    try:
        close = cached_completed_close(base_symbol, symbol, market,
                                       asset_type=asset_type)
    except Exception:
        close = None  # a cache read must never break collection
    if close is None:
        return items, warnings
    item = evidence(close['provider'], f'{symbol} 시세', close['url'],
                    {'regularMarketPrice': close['price'],
                     'currency': close['currency'], 'listing_symbol': symbol},
                    close['observed_at'], kind='quote', symbols=[symbol],
                    quality='완료 일봉 종가 참고치', structured=True,
                    content_scope=('완료 일봉 종가; 시각은 정규장 마감 기준, '
                                   '실제 체결시각 미제공'))
    item.update(completed_close=True, session_date=close['session_date'],
                fresh=bool(close.get('fresh')),
                fetched_at=close.get('fetched_at'),
                cache_age_seconds=close.get('cache_age_seconds'))
    age = close.get('cache_age_seconds')
    age_text = f', 약 {age:.0f}초 전 수집한 가격 이력' if isinstance(age, (int, float)) else ''
    if close.get('fresh'):
        quote_failure = [warning for warning in warnings if
                         warning.startswith(f'{symbol}: Yahoo chart 시세 실패 (')
                         or warning.startswith(f'{symbol}: Yahoo 공급처 회로차단 중 (')
                         or warning.startswith(f'{symbol}: 네이버 대체 시세')]
        if quote_failure:
            item['fallback_reason'] = ' · '.join(quote_failure)
            item['content_scope'] += ' · 대체 경로: ' + item['fallback_reason']
            warnings = [warning for warning in warnings
                        if warning not in quote_failure]
        return ([*items, item],
                [*warnings,
                 f"{symbol}: 실시간 시세 대신 {close['provider']} · "
                 f"{close['session_date']} 완료 일봉 종가 사용 "
                 f"(통화 {close['currency']}{age_text}; 시각은 정규장 마감 기준, "
                 '실제 체결시각 미제공).'])
    return ([*items, item],
            [*warnings,
             f"{symbol}: 실시간 시세 누락으로 {close['provider']} · "
             f"{close['session_date']} 완료 일봉 종가 참고치 사용 "
             f"(통화 {close['currency']}{age_text}; 최신 완료 세션보다 오래된 종가입니다)."])


def yahoo(symbol, news_count=8, *, allow_naver=True, market=None, asset_type=None):
    """Collect Yahoo evidence, using a same-listing Naver quote if Yahoo has none.

    A cached Yahoo failure must not block the fallback for its whole
    300-second life: when the cache holds no quote, Naver is tried
    first, before the cached failure is returned. The same applies
    while the Yahoo circuit breaker is resting after a 429 — Naver is
    attempted immediately instead of queueing behind the cooldown.
    Worker starts are spaced by the process-wide provider gate (the
    worker subprocess has its own gate for its inner requests, so the
    parent spacing is what bounds symbol-level bursts).

    Cache entries are ``(yahoo_at, (items, warnings), quote_at)``:
    ``yahoo_at`` bounds the Yahoo/news (or negative-cache) TTL, while
    ``quote_at`` is when the quote itself was collected. A merged
    result (cached quote + fresh news, cached failure + fresh Naver
    quote) keeps the quote's original collection time, so the named
    cache age is the quote's age -- never reset to the merge time,
    which understated it, and never the older failure time, which
    overstated a fresh Naver quote's age.
    """
    import copy
    key = (str(symbol), int(news_count), allow_naver, market)

    def _unpack(entry):
        # Legacy two-tuples (tests, older entries): the quote, if
        # any, was collected when the entry was stored.
        if len(entry) > 2:
            return entry[0], entry[1], entry[2]
        return entry[0], entry[1], entry[0]

    def _has_quote(items):
        return any(item.get('kind') == 'quote' for item in items)

    def _cache_freshness(items, age_seconds):
        # A cached quote must not look freshly fetched: re-grade its
        # freshness from its own observed_at and name the cache age.
        # Only ever called when a quote is actually present: a
        # quote-less failure cache gets no quote-cache warning.
        for item in items:
            if item.get('kind') == 'quote' and item.get('observed_at') \
                    and not item.get('completed_close'):
                item['quality'] = freshness(item['observed_at'])
        return (f'{symbol}: 시세 캐시 사용 (약 {age_seconds:.0f}초 전 수집, TTL 300초); '
                '신선도는 각 시세 근거의 관측 시각(observed_at) 기준입니다.')

    cached = _YAHOO_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < 300:
        yahoo_at, payload, quote_at = _unpack(cached)
        items, warnings = copy.deepcopy(payload)
        if _has_quote(items) and quote_at is not None \
                and time.monotonic() - quote_at >= 300:
            pass  # quote itself expired inside a fresher merged entry: refetch below
        else:
            if allow_naver and not _has_quote(items):
                items, warnings = _try_naver_quote(symbol, market, items, warnings)
                fresh_naver = _has_quote(items)
                if not _has_quote(items):
                    items, warnings = _try_cached_close(
                        symbol, market, asset_type, items, warnings)
                warnings = list(dict.fromkeys(warnings))
                # Keep the original Yahoo-failure timestamp:
                # refreshing it on every fallback attempt would push
                # the 300s negative-cache expiry forward forever and
                # Yahoo would never be retried. A quote secured just
                # now records its own collection time.
                quote_at = time.monotonic() if _has_quote(items) else None
                _yahoo_cache_put(key, (yahoo_at, copy.deepcopy((items, warnings)),
                                     quote_at))
                if fresh_naver:
                    # Name it as what it is: newly collected, not
                    # a cache hit of the stated failure age.
                    return items, list(dict.fromkeys(
                        [*warnings,
                         f'{symbol}: 네이버 시세는 이번 조회에서 새로 수집했습니다 (캐시 아님).']))
                return items, warnings
            if not _has_quote(items):
                return items, warnings
            age = time.monotonic() - (quote_at if quote_at is not None else yahoo_at)
            # Freshness note is added to the returned copy only,
            # never stored, so it cannot accumulate across hits.
            return items, list(dict.fromkeys([*warnings, _cache_freshness(items, age)]))
    quote_key = (str(symbol), 0, allow_naver, market)
    quote_cached = _YAHOO_CACHE.get(quote_key)
    if news_count and quote_cached and time.monotonic() - quote_cached[0] < 300:
        _quote_yahoo_at, quote_payload, quote_at = _unpack(quote_cached)
        quote_items = copy.deepcopy(quote_payload[0])
        quote_age = (time.monotonic() - quote_at
                     if quote_at is not None else None)
        if not _has_quote(quote_items) or (quote_age is not None and quote_age < 300):
            news, warnings = _run_yahoo_worker(symbol, news_count, news_only=True)
            items = quote_items + news
            warnings = list(dict.fromkeys(quote_payload[1] + warnings))
            fresh_naver = False
            if allow_naver and not _has_quote(items):
                items, warnings = _try_naver_quote(symbol, market, items, warnings)
                fresh_naver = _has_quote(items)
                if not _has_quote(items):
                    items, warnings = _try_cached_close(
                        symbol, market, asset_type, items, warnings)
                if _has_quote(items) and quote_at is None:
                    quote_at = time.monotonic()
            result = items, list(dict.fromkeys(warnings))
            # Preserve the quote's original collection time in the
            # merged entry; storing "now" would reset its age to
            # zero on the next hit and understate it by up to the
            # full TTL. The news half's TTL runs from now.
            _yahoo_cache_put(key, (time.monotonic(), copy.deepcopy(result),
                                 quote_at if _has_quote(items) else None))
            if fresh_naver:
                return result[0], list(dict.fromkeys(
                    [*result[1],
                     f'{symbol}: 네이버 시세는 이번 조회에서 새로 수집했습니다 (캐시 아님).']))
            if not _has_quote(result[0]):
                return result
            return result[0], list(dict.fromkeys(
                [*result[1], _cache_freshness(result[0], quote_age)]))
    items, warnings = _run_yahoo_worker(symbol, news_count)
    if allow_naver:
        items, warnings = _try_naver_quote(symbol, market, items, warnings)
        items, warnings = _try_cached_close(symbol, market, asset_type,
                                            items, warnings)
    result = items, warnings
    now_mono = time.monotonic()
    _yahoo_cache_put(key, (now_mono, copy.deepcopy(result),
                         now_mono if _has_quote(items) else None))
    return result

def _run_yahoo_worker(symbol, news_count, *, news_only=False):
    """Gate-spaced worker run; a resting Yahoo circuit skips the worker."""
    remaining = provider_gate.cooldown_remaining('yahoo')
    def resting(reason):
        warnings = []
        if not news_only:
            warnings.append(f'{symbol}: Yahoo 공급처 회로차단 중 ({reason}); 대체 출처를 먼저 시도합니다.')
        if news_count:
            warnings.append(f'{symbol}: Yahoo RSS 뉴스 실패 ({reason}; 공급처 회로차단 중)')
        return [], warnings
    if remaining > 2.0:
        return resting(f'HTTP 429 후 약 {remaining:.0f}초 휴식')
    try:
        provider_gate.acquire('yahoo')
    except NetworkError:
        return resting('HTTP 429')
    items, warnings = _yahoo_worker(symbol, news_count, news_only=news_only)
    if any('HTTP 429' in warning for warning in warnings):
        # The worker subprocess saw the 429; rest Yahoo in this process
        # too, for the full provider Retry-After the worker reported
        # (its label carries it), not just the default rest — a shorter
        # parent rest would retry before the provider-specified time.
        waits = [float(value) for warning in warnings
                 for value in re.findall(r'Retry-After ([0-9]+(?:\.[0-9]+)?)초', warning)]
        provider_gate.note_rate_limited('yahoo', max(waits) if waits else None)
    elif any(item.get('kind') == 'quote' for item in items):
        provider_gate.note_success('yahoo')
    return items, warnings


def naver_matches_position(position, symbol):
    # An explicit Yahoo override may point to an alias whose identity we cannot verify at Naver.
    try:
        return yahoo_symbol(position) == symbol
    except ValueError:
        return False


def fred(series_id, key):
    """FRED API series, cached like every other macro channel.

    One attempt per call at a 10s timeout: the keyless CSV and
    Treasury channels sit behind this one, so a slow/rate-limited
    API must fail through quickly instead of burning three 25s
    attempts twice (metadata + observations) per series.  The cache
    key names only the series, never the API key."""
    def fetch():
        params = {'series_id': series_id, 'api_key': key, 'file_type': 'json'}
        metadata = request('https://api.stlouisfed.org/fred/series?' + urlencode(params),
                           timeout=10, attempts=1)
        if not isinstance(metadata, dict) or not metadata.get('seriess'):
            raise CollectionError('no FRED series metadata', request_error_label())
        observations = request('https://api.stlouisfed.org/fred/series/observations?' + urlencode({
            **params, 'sort_order': 'desc', 'limit': 40}), timeout=10, attempts=1)
        if not isinstance(observations, dict) or not isinstance(observations.get('observations'), list):
            raise CollectionError('invalid FRED observations response', request_error_label())
        return [fred_evidence(series_id, metadata['seriess'][0],
                              observations['observations'])]

    return _channel_cached(('fred_api', series_id), fetch)


# Staleness is judged from the observation period's END plus a
# publication grace, never from the period start: a quarterly GDP
# value for Q1 (period start Jan 1, end Mar 31, published late
# April) is still the latest normal value in mid-July, ~200 days
# after its start but ~110 after its end. The grace covers one
# publication cycle's normal lag for the frequency (monthly PCE is
# routinely ~60 days past period end just before the next release;
# quarterly GDP ~115). Beyond period end + grace the value must not
# be presented as current. ``last_updated`` is checked separately:
# no update for longer than one period plus the grace means no new
# release arrived even if the period itself looks recent.
# key -> (period months or None, period days or None, grace days)
_FRED_PERIODS = {
    'daily': (None, 1, 10),
    'weekly': (None, 7, 21),
    'biweekly': (None, 14, 35),
    'monthly': (1, None, 75),
    'quarterly': (3, None, 150),
    'semiannual': (6, None, 240),
    'annual': (12, None, 600),
}
_FRED_FREQUENCY_SHORT = {'D': 'daily', 'W': 'weekly', 'BW': 'biweekly',
                         'M': 'monthly', 'Q': 'quarterly',
                         'SA': 'semiannual', 'A': 'annual'}


def _fred_period(meta, period_start):
    """(period_end, grace_days, period_days) or None if unregistered.

    An unregistered frequency string yields None: freshness is then
    explicitly undecidable, never defaulted to "recent".
    """
    text = str(meta.get('frequency') or '').strip().lower()
    key = None
    # Order matters: "semiannual" contains "annual", "biweekly"
    # contains "weekly".
    for candidate in ('semiannual', 'biweekly', 'quarterly', 'monthly',
                      'weekly', 'annual', 'daily'):
        if candidate in text:
            key = candidate
            break
    if key is None:
        key = _FRED_FREQUENCY_SHORT.get(
            str(meta.get('frequency_short') or '').strip().upper())
    if key is None or period_start is None:
        return None
    months, days, grace = _FRED_PERIODS[key]
    if months:
        year = period_start.year + (period_start.month - 1 + months) // 12
        month = (period_start.month - 1 + months) % 12 + 1
        period_end = period_start.replace(
            year=year, month=month, day=1) - timedelta(days=1)
        period_days = (period_end - period_start).days + 1
    else:
        period_days = days
        period_end = period_start + timedelta(days=days - 1)
    return period_end, grace, period_days


def _fred_last_updated(value):
    """FRED ``last_updated`` as an aware ISO timestamp, or None.

    FRED renders it like ``2026-12-01 07:00:00-06`` (space, no colon
    in the offset) or as a bare date; a bare date is taken as UTC
    midnight and labelled date-precision by the caller. Unparseable
    values stay None rather than inventing an observed_at.
    """
    if not value:
        return None
    text = str(value).strip()
    match = re.fullmatch(r'(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})([+-]\d{2})(\d{2})?', text)
    if match:
        text = (f"{match.group(1)}T{match.group(2)}{match.group(3)}:"
                f"{match.group(4) or '00'}")
    elif re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        text = text + 'T00:00:00+00:00'
    else:
        text = text.replace(' ', 'T', 1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.tzinfo else None


def fred_evidence(series_id, meta, obs, *, now=None):
    """One FRED indicator source from metadata + observations.

    Shared by the local collector above and the hosted collector
    (hosted.market), which fetches the same two payloads through
    the shared cache/spacing layer with the account's own or the
    operator's key: the evidence shape and code calculations must
    not drift between the two paths. Raises ValueError when no
    usable observation exists; callers label that failure.
    """
    usable = [x for x in obs if x.get('value') not in (None, '.')][:3]
    if not usable:
        raise ValueError('no FRED observations')
    all_usable = [x for x in obs if x.get('value') not in (None, '.') ]
    computed = []
    if len(all_usable) >= 2:
        a, b = all_usable[:2]
        computed.append({'name': '직전 유효 관측 대비 수준 차이(원 단위)', 'value': str(decimal(a['value'])-decimal(b['value'])), 'periods': [a['date'], b['date']]})
    if series_id in ('CPIAUCSL', 'PCEPI', 'PCEPILFE'):
        current = all_usable[0]
        year_ago = str(int(current['date'][:4])-1) + current['date'][4:]
        previous = next((x for x in all_usable if x['date'] == year_ago), None)
        if previous and decimal(previous['value']) > 0:
            computed.append({'name': '지수 기준 전년 동월 대비 증감률(%)', 'value': str(((decimal(current['value'])/decimal(previous['value'])-1)*100).quantize(decimal('0.01'))), 'inputs': [current, previous], 'formula': '(current/prior-1)*100; 컨센서스 대비 서프라이즈 아님'})
    from evidence_grounding import FRED_LABELS
    # Freshness/revision diagnosis: observation period, series
    # last_updated (the observed_at), and the realtime vintage of the
    # latest value are three different dates and are kept distinct.
    reference = now or datetime.now(timezone.utc)
    if isinstance(reference, str):
        reference = datetime.fromisoformat(reference.replace('Z', '+00:00'))
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    latest = usable[0]
    try:
        period_start = datetime.fromisoformat(str(latest['date'])[:10]).date()
    except ValueError:
        period_start = None
    period_age = ((reference.date() - period_start).days
                  if period_start is not None else None)
    period = _fred_period(meta, period_start)
    if period is not None:
        period_end, threshold, period_days = period
        period_end_age = (reference.date() - period_end).days
    else:
        period_end, threshold, period_days, period_end_age = None, None, None, None
    updated_at = _fred_last_updated(meta.get('last_updated'))
    updated_age = None
    if updated_at is not None:
        updated_age = (reference - datetime.fromisoformat(updated_at)).days
    # stale is tri-state: True/False when a registered frequency
    # allows the period-end + grace judgement, None when it does
    # not -- an unknown frequency must never read as "recent".
    period_stale = (period_end_age > threshold
                    if period_end_age is not None else None)
    updated_stale = bool(
        updated_age is not None and threshold is not None
        and updated_age > period_days + threshold)
    stale = (True if period_stale or updated_stale
             else None if period_stale is None else False)
    warnings = []
    if period_stale:
        warnings.append(
            f"FRED {series_id}: 최신 관측 기간 {latest['date']}~{period_end.isoformat()}의 "
            f"종료 후 약 {period_end_age}일이 지나 {meta.get('frequency')} 주기 "
            f"발표 유예 기준({threshold}일)을 초과한 stale 자료입니다. "
            '현재 값으로 제시하지 마세요.')
    if updated_stale:
        warnings.append(
            f"FRED {series_id}: 시리즈 last_updated({meta.get('last_updated')}) 후 "
            f"약 {updated_age}일이 지나 발표 주기({period_days}일)+유예({threshold}일)를 "
            '초과했습니다. 새 발표가 반영되지 않은 stale 자료일 수 있습니다.')
    if threshold is None:
        warnings.append(
            f"FRED {series_id}: 발표 주기({meta.get('frequency')!r})가 등록된 주기가 아니어서 "
            '신선도를 판정할 수 없습니다. 최근 관측으로 단정하지 마세요.')
    if period_age is not None and period_age < 0:
        warnings.append(
            f"FRED {series_id}: 최신 관측 기간 {latest['date']}이(가) 미래로 표시돼 시각 오류 가능성이 있습니다.")
    if updated_age is not None and updated_age < 0:
        warnings.append(
            f"FRED {series_id}: 시리즈 last_updated({meta.get('last_updated')})가 미래로 표시돼 시각 오류 가능성이 있습니다.")
    # The keyless fredgraph.csv channel carries no series metadata:
    # no last_updated exists to interpret, and that absence is
    # disclosed in content_scope/details instead of a gap warning --
    # the observation period and its staleness judgement above are
    # the freshness evidence that channel can honestly offer.
    csv_channel = meta.get('channel') == 'fredgraph_csv'
    if updated_at is None and not csv_channel:
        warnings.append(
            f"FRED {series_id}: 시리즈 last_updated를 해석할 수 없어 발표·수정 시각을 확인할 수 없습니다.")
    revision = {
        'realtime_start': latest.get('realtime_start'),
        'realtime_end': latest.get('realtime_end'),
        'note': ('현재 조회 빈티지입니다. realtime_start는 이 값이 현재 형태로 알려진 '
                 '시작일이며, 최초 발표값과 다를 수 있는 수정치가 포함될 수 있습니다.'),
    }
    details = dict(series_id=series_id, canonical_label_ko=FRED_LABELS.get(series_id, meta['title']), units=meta.get('units'), frequency=meta.get('frequency'),
                   seasonal_adjustment=meta.get('seasonal_adjustment'),
                   channel=meta.get('channel') or 'fred_api',
                   last_updated=meta.get('last_updated'), observations=usable, code_calculations=computed,
                   freshness=dict(observation_period=latest['date'],
                                  observation_age_days=period_age,
                                  period_end=(period_end.isoformat()
                                              if period_end else None),
                                  period_end_age_days=period_end_age,
                                  stale_after_days=threshold, stale=stale,
                                  stale_basis='기간 종료일+발표 유예',
                                  last_updated_at=updated_at,
                                  last_updated_age_days=updated_age),
                   revision=revision, warnings=warnings,
                   note='date는 지표 대상 기간입니다. 발표 시각·컨센서스가 아닙니다. 수정치가 포함될 수 있습니다.')
    return evidence('FRED', meta['title'], 'https://fred.stlouisfed.org/series/' + series_id,
                    details,
                    updated_at or (usable[0]['date'] + 'T00:00:00+00:00'
                                   if csv_channel else None),
                    kind='indicator',structured=True,observation_period=usable[0]['date'],
                    quality=('오래된 관측(stale)' if stale else
                             '신선도 판정 불가' if stale is None else
                             '시각 미확인' if updated_at is None and not csv_channel
                             else '최근 관측'),
                    warnings=warnings,
                    content_scope=('FRED fredgraph.csv 공개 CSV(키 없음); 과거 빈티지 아님; '
                                   'observed_at은 관측 기간 시작일이며 발표·수정 시각은 '
                                   '이 채널이 제공하지 않음'
                                   if csv_channel else
                                   '공식 시계열 최신 조회; 과거 빈티지 아님; observed_at은 시리즈 last_updated'))


# --- Diversified collection channels (macro / news) -----------------------
# Every datum below is collected through an ordered channel chain: the
# first channel that delivers usable evidence wins, a failure moves to
# the next channel instead of going straight to a partial report, and
# only an all-channel failure becomes a gap warning. A fallback success
# is recorded on the evidence itself (``fallback_reason`` /
# ``content_scope``, naming the failed channel and its cause) plus one
# informational "대체 채널 확보" note that diagnostics does not count as
# a gap -- the data was obtained, from a named source, at a named
# observation time. Key-bearing channels stay optional (BYOK): every
# chain works with no key at all. Public endpoints are paced/cached so
# diversification cannot turn into a request burst: FRED/Treasury/GDELT
# successes are cached in-process for 30 minutes, GDELT starts are
# spaced >=5.5s process-wide (its published 1-request-per-5-seconds
# limit), and each channel is attempted once per datum (the transport's
# own Retry-After-aware retry and 429 circuit still apply underneath).
# Every chain also runs under a time budget: a chain checks its
# deadline before each channel, the macro bundle shares one overall
# deadline across its chains, and alternate-URL lists are capped, so
# worst-case collection latency is bounded instead of summing every
# channel's timeout for every datum.

_CHANNEL_CACHE = {}
_CHANNEL_CACHE_LOCK = Lock()
_CHANNEL_CACHE_TTL = 1800.0
_CHANNEL_CACHE_MAX = 256
_CHANNEL_LOCKS = {}
_CHANNEL_REST = {}
MACRO_BUNDLE_BUDGET_SECONDS = 120.0
FEED_CHAIN_BUDGET_SECONDS = 45.0
SYMBOL_CHAIN_BUDGET_SECONDS = 90.0
NEWS_FALLBACK_BUDGET_SECONDS = 60.0
ALTERNATE_URLS_MAX = 2


def _deadline(budget_seconds):
    return time.monotonic() + budget_seconds


def _remaining(deadline):
    return None if deadline is None else deadline - time.monotonic()


def _check_deadline(deadline, name):
    if deadline is not None and time.monotonic() >= deadline:
        raise CollectionError(f'{name}: collection time budget exceeded',
                              '수집 시간 예산 초과')
# Official public downloads identify the actual client library, not
# the browser headers Yahoo requires: FRED's bot management
# slow-lanes browser-shaped and unknown custom user agents from some
# networks (observed 2026-12-30: fredgraph.csv timed out at 12-20s
# with browser/EquityLens user agents, answered in ~1-4s as the
# stdlib urllib client it actually is, and via curl).
_OFFICIAL_HEADERS = {
    'User-Agent': f'Python-urllib/{sys.version_info.major}.{sys.version_info.minor}',
    'Accept': '*/*',
}


def _channel_cached(key, fetch):
    """In-process success cache for public macro/news channels.

    Failures are never cached: a later report (or the bundle retry)
    may succeed once a provider's rate-limit rest has passed, while a
    cached success keeps repeat reports from re-hitting the provider.
    """
    with _CHANNEL_CACHE_LOCK:
        lock = _CHANNEL_LOCKS.setdefault(key, Lock())
    # Serialise same-key fetches: a series requested both as a macro
    # symbol and as a FRED series must not be downloaded twice.
    with lock:
        with _CHANNEL_CACHE_LOCK:
            hit = _CHANNEL_CACHE.get(key)
            if hit and time.monotonic() - hit[0] < _CHANNEL_CACHE_TTL:
                return copy.deepcopy(hit[1])
        value = fetch()
        with _CHANNEL_CACHE_LOCK:
            moment = time.monotonic()
            for stale in [k for k, (at, _v) in _CHANNEL_CACHE.items()
                          if moment - at >= _CHANNEL_CACHE_TTL]:
                del _CHANNEL_CACHE[stale]
            _CHANNEL_CACHE[key] = (moment, copy.deepcopy(value))
            while len(_CHANNEL_CACHE) > _CHANNEL_CACHE_MAX:
                _CHANNEL_CACHE.pop(next(iter(_CHANNEL_CACHE)))
            if len(_CHANNEL_LOCKS) > 2 * _CHANNEL_CACHE_MAX:
                for stale in [k for k in _CHANNEL_LOCKS
                              if k not in _CHANNEL_CACHE]:
                    del _CHANNEL_LOCKS[stale]
        return value


def _channel_cache_peek(key):
    """Cached success for ``key`` without fetching, or None.

    Checked before a channel's rest circuit: a series already in
    cache must not fail just because another series rested the
    channel after it was cached."""
    with _CHANNEL_CACHE_LOCK:
        hit = _CHANNEL_CACHE.get(key)
        if hit and time.monotonic() - hit[0] < _CHANNEL_CACHE_TTL:
            return copy.deepcopy(hit[1])
    return None


def reset_channel_cache():
    with _CHANNEL_CACHE_LOCK:
        _CHANNEL_CACHE.clear()
        _CHANNEL_REST.clear()
    with _GDELT_LOCK:
        _GDELT_LAST_START[0] = 0.0


# Series metadata for the keyless fredgraph.csv channel, which returns
# observations only (no title/units/frequency). Only series registered
# here can use that channel: inventing a frequency for an unknown
# series would fabricate its freshness judgement. Titles/units mirror
# the FRED series pages; the Korean label lives in
# evidence_grounding.FRED_LABELS.
FRED_SERIES_META = {
    'DGS2': ('Market Yield on U.S. Treasury Securities at 2-Year Constant Maturity, Quoted on an Investment Basis', 'Percent', 'Daily', 'Not Seasonally Adjusted'),
    'DGS5': ('Market Yield on U.S. Treasury Securities at 5-Year Constant Maturity, Quoted on an Investment Basis', 'Percent', 'Daily', 'Not Seasonally Adjusted'),
    'DGS10': ('Market Yield on U.S. Treasury Securities at 10-Year Constant Maturity, Quoted on an Investment Basis', 'Percent', 'Daily', 'Not Seasonally Adjusted'),
    'DGS30': ('Market Yield on U.S. Treasury Securities at 30-Year Constant Maturity, Quoted on an Investment Basis', 'Percent', 'Daily', 'Not Seasonally Adjusted'),
    'FEDFUNDS': ('Federal Funds Effective Rate', 'Percent', 'Monthly', 'Not Seasonally Adjusted'),
    'CPIAUCSL': ('Consumer Price Index for All Urban Consumers: All Items in U.S. City Average', 'Index 1982-1984=100', 'Monthly', 'Seasonally Adjusted'),
    'PCEPILFE': ('Personal Consumption Expenditures Excluding Food and Energy (Chain-Type Price Index)', 'Index 2017=100', 'Monthly', 'Seasonally Adjusted'),
    'UNRATE': ('Unemployment Rate', 'Percent', 'Monthly', 'Seasonally Adjusted'),
    'GDPC1': ('Real Gross Domestic Product', 'Billions of Chained 2017 Dollars', 'Quarterly', 'Seasonally Adjusted Annual Rate'),
    'T10YIE': ('10-Year Breakeven Inflation Rate', 'Percent', 'Daily', 'Not Seasonally Adjusted'),
    'BAMLH0A0HYM2': ('ICE BofA US High Yield Index Option-Adjusted Spread', 'Percent', 'Daily', 'Not Seasonally Adjusted'),
    'SP500': ('S&P 500', 'Index', 'Daily', 'Not Seasonally Adjusted'),
    'VIXCLS': ('CBOE Volatility Index: VIX', 'Index', 'Daily', 'Not Seasonally Adjusted'),
    'DCOILWTICO': ('Crude Oil Prices: West Texas Intermediate (WTI) - Cushing, Oklahoma', 'Dollars per Barrel', 'Daily', 'Not Seasonally Adjusted'),
    'DEXKOUS': ('South Korean Won to One U.S. Dollar Spot Exchange Rate', 'South Korean Won to One U.S. Dollar', 'Daily', 'Not Seasonally Adjusted'),
    'DTWEXBGS': ('Nominal Broad U.S. Dollar Index', 'Index Jan 2006=100', 'Daily', 'Not Seasonally Adjusted'),
    'NIKKEI225': ('Nikkei Stock Average, Nikkei 225', 'Index', 'Daily', 'Not Seasonally Adjusted'),
}

# Macro quote symbols and the official daily series that can stand in
# for them. These are substitutes, not the same instrument: the note
# travels on the evidence so a spot price is never read as a futures
# price, nor the broad dollar index as ICE DXY.
MACRO_SYMBOL_FRED = {
    '^GSPC': ('SP500', 'S&P 500 일별 종가 지수; 장중 시세 아님'),
    '^VIX': ('VIXCLS', 'VIX 일별 종가; 장중 시세 아님'),
    '^TNX': ('DGS10', '미국 10년물 국채금리 일별 관측'),
    'CL=F': ('DCOILWTICO', 'WTI 현물가격(Cushing) 일별 관측; 선물(CL=F) 가격 아님'),
    'KRW=X': ('DEXKOUS', 'FRED 일별 원/달러 환율; 장중 환율 아님'),
    'DX-Y.NYB': ('DTWEXBGS', '연준 광의 달러지수(명목·무역가중); ICE 달러인덱스(DXY)와 구성 다름'),
    '^N225': ('NIKKEI225', '닛케이225 일별 종가; 장중 시세 아님'),
}

# U.S. Treasury daily par yield curve: an independent publisher of the
# same constant-maturity yields FRED redistributes as DGS*.
_TREASURY_FIELDS = {'DGS2': ('BC_2YEAR', '2년'), 'DGS5': ('BC_5YEAR', '5년'),
                    'DGS10': ('BC_10YEAR', '10년'), 'DGS30': ('BC_30YEAR', '30년')}


def fred_csv(series_id):
    """One FRED series from the keyless fredgraph.csv public download.

    Verified live 2026-12-30 for every registered series above. The
    ``cosd`` bound keeps the payload small while retaining >13 months
    for year-over-year calculations on monthly series.
    """
    if series_id not in FRED_SERIES_META:
        raise CollectionError('unregistered FRED series for csv channel',
                              'fredgraph.csv 채널에 등록되지 않은 시리즈')

    def fetch():
        start = (datetime.now(timezone.utc).date() - timedelta(days=550)).isoformat()
        payload = request('https://fred.stlouisfed.org/graph/fredgraph.csv?'
                          + urlencode({'id': series_id, 'cosd': start}),
                          raw=True, timeout=12, attempts=1,
                          headers=_OFFICIAL_HEADERS)
        if payload is None:
            raise CollectionError('empty fredgraph.csv response', request_error_label())
        try:
            rows = list(csv.reader(io.StringIO(payload.decode('utf-8'))))
        except (UnicodeDecodeError, csv.Error):
            raise CollectionError('invalid fredgraph.csv response', 'CSV 형식 오류') from None
        if not rows or len(rows[0]) < 2 or rows[0][1].strip() != series_id:
            raise CollectionError('fredgraph.csv series mismatch', 'CSV 시리즈 불일치')
        # fredgraph.csv leaves holiday values empty where the API
        # writes '.': normalise so downstream usable-value checks
        # (which know the API spelling) cannot choke on ''.
        observations = [{'date': row[0].strip(),
                         'value': row[1].strip() or '.'}
                        for row in rows[1:]
                        if len(row) >= 2 and re.fullmatch(r'\d{4}-\d{2}-\d{2}', row[0].strip())]
        observations.sort(key=lambda row: row['date'], reverse=True)
        title, units, frequency, seasonal = FRED_SERIES_META[series_id]
        meta = {'title': title, 'units': units, 'frequency': frequency,
                'seasonal_adjustment': seasonal, 'last_updated': None,
                'channel': 'fredgraph_csv'}
        return [fred_evidence(series_id, meta, observations[:60])]

    # Channel rest circuit: one timeout/429 rests fredgraph.csv for
    # two minutes so the remaining series fail fast to their next
    # channel instead of each burning a full timeout in sequence
    # (observed 2026-12-30: seven series timing out one by one made
    # the macro bundle take three minutes).  A cached success is
    # served before the rest check, and a fresh success clears the
    # rest so one recovered series reopens the channel.
    cached = _channel_cache_peek(('fred_csv', series_id))
    if cached is not None:
        return cached
    with _CHANNEL_CACHE_LOCK:
        resting = _CHANNEL_REST.get('fredgraph_csv', 0.0) - time.monotonic()
    if resting > 0:
        raise CollectionError('fredgraph.csv channel resting',
                              f'fredgraph.csv 채널 휴식 중 (직전 timeout/429, 약 {resting:.0f}초)')
    try:
        items = _channel_cached(('fred_csv', series_id), fetch)
    except CollectionError as exc:
        if 'timeout' in str(exc.label) or '429' in str(exc.label):
            with _CHANNEL_CACHE_LOCK:
                _CHANNEL_REST['fredgraph_csv'] = time.monotonic() + 120.0
        raise
    with _CHANNEL_CACHE_LOCK:
        _CHANNEL_REST.pop('fredgraph_csv', None)
    return items


def treasury_par_yield(series_id):
    """Latest U.S. Treasury daily par yield for a DGS* maturity.

    Verified live 2026-12-30 (yield.xml, current month). The par yield
    is the Treasury's own publication; FRED DGS is the same constant-
    maturity concept redistributed, so values should match to the
    published precision but the publisher and vintage differ and are
    named on the evidence.
    """
    field, label = _TREASURY_FIELDS[series_id]

    def fetch_xml():
        # One download serves every maturity: the XML carries all
        # fields, so DGS2/5/10/30 must not each re-download it.
        payload = request('https://home.treasury.gov/sites/default/files/interest-rates/yield.xml',
                          raw=True, timeout=12, attempts=1,
                          headers=_OFFICIAL_HEADERS)
        if payload is None:
            raise CollectionError('empty Treasury yield response', request_error_label())
        try:
            root = ET.fromstring(payload)
        except Exception:
            raise CollectionError('invalid Treasury yield response', 'XML 형식 오류') from None
        table = []
        for entry in root.iter():
            if entry.tag.split('}')[-1] != 'G_NEW_DATE':
                continue
            table.append({child.tag.split('}')[-1]: (child.text or '').strip()
                          for child in entry.iter()})
        if not table:
            raise CollectionError('no Treasury par yield rows', '파 수익률 행 없음')
        return table

    def fetch():
        rows = []
        for values in _channel_cached(('treasury_xml',), fetch_xml):
            raw_date, value = values.get('NEW_DATE', ''), values.get(field, '')
            try:
                day = datetime.strptime(raw_date, '%m-%d-%Y').date()
                decimal(value)
            except ValueError:
                continue
            rows.append((day, value))
        if not rows:
            raise CollectionError('no Treasury par yield rows', '파 수익률 행 없음')
        rows.sort(reverse=True)
        latest_day, latest_value = rows[0]
        age_days = (datetime.now(timezone.utc).date() - latest_day).days
        warnings = []
        if age_days > 10:
            warnings.append(
                f'미국 재무부 {label} 파 수익률: 최신 관측 {latest_day.isoformat()} 후 '
                f'약 {age_days}일이 지난 stale 자료입니다. 현재 값으로 제시하지 마세요.')
        details = {
            'series_id': 'UST_PAR_' + series_id.removeprefix('DGS') + 'Y',
            'canonical_label_ko': f'미국 {label}물 국채 파 수익률(재무부)',
            'units': 'Percent', 'frequency': 'Daily', 'channel': 'treasury_par_yield',
            'observations': [{'date': day.isoformat(), 'value': value}
                             for day, value in rows[:3]],
            'note': '미국 재무부 Daily Treasury Par Yield Curve Rates; FRED DGS와 같은 '
                    '만기 개념의 원발표처이며 발표 빈티지가 다를 수 있습니다.',
            'warnings': warnings,
        }
        return [evidence('U.S. Treasury', f'Daily Treasury Par Yield Curve Rates {label}',
                         'https://home.treasury.gov/resource-center/data-chart-center/interest-rates',
                         details, latest_day.isoformat() + 'T00:00:00+00:00',
                         kind='indicator', structured=True,
                         observation_period=latest_day.isoformat(),
                         quality='오래된 관측(stale)' if warnings else '최근 관측',
                         warnings=warnings,
                         content_scope='미국 재무부 공식 파 수익률 일별 발표; observed_at은 '
                                       '수익률 기준일이며 발표 시각 아님')]

    return _channel_cached(('treasury', series_id), fetch)


def _chain_failure(name, failures):
    detail = ' · '.join(f'{channel} {label}' for channel, label in failures)
    return CollectionError(f'{name}: all channels failed', detail)


def _fallback_note(name, channel):
    return f'{name}: 대체 채널 확보 · {channel}'


def _annotate_fallback(items, failures):
    reason = ' · '.join(f'{channel} 확보 못함 ({label})' for channel, label in failures)
    for item in items:
        item['fallback_reason'] = reason
        item['content_scope'] = (item.get('content_scope') or '') + ' · 대체 경로: ' + reason
    return items


def fred_series_chain(series_id, key=None, *, deadline=None):
    """(items, warnings) for one macro series across its channels.

    Order: FRED API (only when a BYOK key is configured) ->
    fredgraph.csv (keyless, registered series) -> U.S. Treasury par
    yield (DGS maturities). Raises CollectionError naming every
    channel's cause only when all of them fail.  ``deadline`` (a
    monotonic timestamp) bounds the chain: channels not yet started
    when it passes are recorded as budget-exceeded failures instead
    of extending collection latency.
    """
    failures = []
    if key:
        try:
            _check_deadline(deadline, series_id)
            return fred(series_id, key), []
        except Exception as exc:
            failures.append(('FRED API', getattr(exc, 'label', None)
                             or request_error_label() or type(exc).__name__))
    try:
        _check_deadline(deadline, series_id)
        items = fred_csv(series_id)
        if failures:
            return (_annotate_fallback(items, failures),
                    [_fallback_note(series_id, 'FRED fredgraph.csv(키 없는 공개 CSV)')])
        return items, []
    except Exception as exc:
        failures.append(('FRED fredgraph.csv', getattr(exc, 'label', None)
                         or request_error_label() or type(exc).__name__))
    if series_id in _TREASURY_FIELDS:
        try:
            _check_deadline(deadline, series_id)
            items = treasury_par_yield(series_id)
            return (_annotate_fallback(items, failures),
                    [_fallback_note(series_id, '미국 재무부 파 수익률')])
        except Exception as exc:
            failures.append(('미국 재무부 파 수익률', getattr(exc, 'label', None)
                             or request_error_label() or type(exc).__name__))
    raise _chain_failure(series_id, failures)


_GDELT_LOCK = Lock()
_GDELT_LAST_START = [0.0]
_GDELT_MIN_INTERVAL = 5.5  # published limit: 1 request / 5 seconds


def gdelt_news(query, limit=8, *, timespan='2d', symbols=None, require_terms=(),
               deadline=None):
    """Recent article titles/domains from the keyless GDELT DOC 2.0 API.

    Auxiliary channel only: titles and domains, never article bodies.
    ``seendate`` is when GDELT saw the article, labelled as such.
    ``require_terms`` keeps only titles naming the subject, so a
    loosely related article cannot silently stand in for symbol news.
    Live check 2026-12-30 from this network returned HTTP 429 (shared
    egress already over the limit), so success against the real API
    is unverified here; pacing, caching and fail-to-next-channel are
    what keep that from becoming a burst or a hard failure.
    """
    def fetch():
        with _GDELT_LOCK:
            start = max(time.monotonic(),
                        _GDELT_LAST_START[0] + _GDELT_MIN_INTERVAL)
            wait = start - time.monotonic()
            # The pacing queue itself must not overrun the caller's
            # budget: fail fast (gap stays named) instead of sleeping
            # past the deadline, and do not reserve a start slot.
            if deadline is not None and wait > max(0.0, _remaining(deadline)):
                raise CollectionError('GDELT pacing exceeds time budget',
                                      '수집 시간 예산 초과')
            _GDELT_LAST_START[0] = start
        if wait > 0:
            time.sleep(wait)
        remaining = _remaining(deadline)
        payload = request('https://api.gdeltproject.org/api/v2/doc/doc?' + urlencode({
            'query': query, 'mode': 'artlist', 'format': 'json',
            'maxrecords': max(1, min(int(limit) * 3, 75)),
            'timespan': timespan, 'sort': 'datedesc'}),
            timeout=15 if remaining is None else max(1.0, min(15.0, remaining)),
            attempts=1, headers=_OFFICIAL_HEADERS)
        if payload is None:
            raise CollectionError('empty GDELT response', request_error_label())
        articles = payload.get('articles') if isinstance(payload, dict) else None
        if not isinstance(articles, list):
            raise CollectionError('invalid GDELT response', 'GDELT 응답 형식 오류')
        terms = [str(term).casefold() for term in require_terms if str(term).strip()]
        rows = []
        for article in articles:
            if not isinstance(article, dict):
                continue
            title = str(article.get('title') or '').strip()
            url = str(article.get('url') or '').strip()
            seen = str(article.get('seendate') or '').strip()
            try:
                observed = datetime.strptime(seen, '%Y%m%dT%H%M%SZ').replace(
                    tzinfo=timezone.utc).isoformat()
            except ValueError:
                continue
            if not title or not url:
                continue
            if terms and not any(term in title.casefold() for term in terms):
                continue
            try:
                rows.append(evidence(
                    'GDELT', title, url,
                    f"{article.get('domain') or ''} · {article.get('language') or ''} · "
                    'GDELT 제목·도메인만 수집; 원문 미확인',
                    observed, symbols=list(symbols or []),
                    content_scope='GDELT DOC 제목·도메인; observed_at은 GDELT 수집 '
                                  '시각(seendate)이며 기사 발행 시각과 다를 수 있음; 원문 미확인'))
            except ValueError:
                continue
            if len(rows) >= limit:
                break
        if not rows:
            raise CollectionError('no relevant GDELT articles', '관련 기사 없음')
        return rows

    key = ('gdelt', query, timespan, int(limit),
           tuple(symbols or ()), tuple(require_terms))
    cached = _channel_cache_peek(key)
    if cached is not None:
        return cached
    # One timeout/429 rests GDELT for two minutes, like fredgraph:
    # remaining symbols fail fast with the cause named instead of
    # queueing behind the pacing interval one by one.  A success
    # clears the rest.
    with _CHANNEL_CACHE_LOCK:
        resting = _CHANNEL_REST.get('gdelt', 0.0) - time.monotonic()
    if resting > 0:
        raise CollectionError('GDELT channel resting',
                              f'GDELT 채널 휴식 중 (직전 timeout/429, 약 {resting:.0f}초)')
    _check_deadline(deadline, 'GDELT')
    try:
        items = _channel_cached(key, fetch)
    except CollectionError as exc:
        if 'timeout' in str(exc.label) or '429' in str(exc.label):
            with _CHANNEL_CACHE_LOCK:
                _CHANNEL_REST['gdelt'] = time.monotonic() + 120.0
        raise
    with _CHANNEL_CACHE_LOCK:
        _CHANNEL_REST.pop('gdelt', None)
    return items


# Alternate official feeds for the configured macro feeds, verified
# live 2026-12-30. The alternate is a different board of the same
# publisher, named as such on the evidence provider.
FEED_ALTERNATES = {
    'https://www.federalreserve.gov/feeds/press_monetary.xml':
        [('Federal Reserve 전체 보도자료', 'https://www.federalreserve.gov/feeds/press_all.xml')],
    'https://www.ecb.europa.eu/rss/press.html':
        [('ECB 통계 보도자료', 'https://www.ecb.europa.eu/rss/statpress.html')],
    'https://www.boj.or.jp/en/rss/whatsnew.xml':
        [('Bank of Japan 일본어 피드', 'https://www.boj.or.jp/rss/whatsnew.xml')],
    'https://www.bok.or.kr/portal/bbs/P0000559/news.rss?menuNo=200690':
        [('Bank of Korea 통계', 'https://www.bok.or.kr/portal/bbs/B0000501/news.rss?menuNo=201264')],
    'https://www.bok.or.kr/portal/bbs/B0000501/news.rss?menuNo=201264':
        [('Bank of Korea 정책', 'https://www.bok.or.kr/portal/bbs/P0000559/news.rss?menuNo=200690')],
}


def macro_feed_chain(feed, *, deadline=None):
    """(items, warnings) for one official macro feed across channels.

    Order: configured RSS -> alternate official RSS (config
    ``alternate_urls`` first, capped, then the known same-publisher
    board) -> GDELT title search. An empty feed counts as a failure:
    silently extending zero items used to hide a dead feed entirely.
    The chain runs under ``deadline`` (default budget
    ``FEED_CHAIN_BUDGET_SECONDS``); each request's timeout is also
    capped by the remaining budget.
    """
    if deadline is None:
        deadline = _deadline(FEED_CHAIN_BUDGET_SECONDS)
    name = feed['name']
    channels = [(name, feed['url'])]
    for url in list(feed.get('alternate_urls') or [])[:ALTERNATE_URLS_MAX]:
        channels.append((name + ' 대체 피드', url))
    channels.extend(FEED_ALTERNATES.get(feed['url'], []))
    failures = []
    for provider, url in channels:
        try:
            _check_deadline(deadline, name)
            remaining = _remaining(deadline)
            items = rss(provider, url,
                        timeout=25 if remaining is None
                        else max(1.0, min(25.0, remaining)))
            if not items:
                raise CollectionError('empty RSS feed', '빈 피드')
            if failures:
                return (_annotate_fallback(items, failures),
                        [_fallback_note(name, provider + ' RSS')])
            return items, []
        except Exception as exc:
            failures.append((provider + ' RSS', getattr(exc, 'label', None)
                             or request_error_label() or type(exc).__name__))
    try:
        items = gdelt_news(feed.get('gdelt_query') or f'"{name}"', limit=8,
                           deadline=deadline)
        return (_annotate_fallback(items, failures),
                [_fallback_note(name, 'GDELT 뉴스 제목')])
    except Exception as exc:
        failures.append(('GDELT', getattr(exc, 'label', None)
                         or request_error_label() or type(exc).__name__))
    raise _chain_failure(name, failures)


def macro_symbol_chain(symbol, key=None, news_count=4, *, deadline=None):
    """(items, warnings) for one macro market symbol across channels.

    Order: official daily series (FRED chain) -> Yahoo chart/RSS.
    The macro bundle's job for a symbol is the indicator level; news
    arrives through the official feeds, so a Yahoo quote that lands
    without its RSS half still completes this channel, with the RSS
    cause kept on the evidence instead of as an unresolved gap.
    The chain runs under ``deadline`` (default budget
    ``SYMBOL_CHAIN_BUDGET_SECONDS``).
    """
    if deadline is None:
        deadline = _deadline(SYMBOL_CHAIN_BUDGET_SECONDS)
    failures = []
    mapped = MACRO_SYMBOL_FRED.get(symbol)
    if mapped:
        series_id, note = mapped
        try:
            items, warnings = fred_series_chain(series_id, key,
                                                deadline=deadline)
            for item in items:
                item['substitute_for'] = symbol
                item['content_scope'] = (item.get('content_scope') or '') + \
                    f' · {symbol} 대체 지표: {note}'
            return items, warnings
        except Exception as exc:
            failures.append((f'FRED {series_id}',
                             getattr(exc, 'label', None) or type(exc).__name__))
    try:
        _check_deadline(deadline, symbol)
    except CollectionError as exc:
        failures.append(('Yahoo Finance', exc.label))
        raise _chain_failure(symbol, failures) from None
    items, warnings = yahoo(symbol, news_count)
    if any(item.get('kind') == 'quote' for item in items):
        if failures or warnings:
            _annotate_fallback(items, failures + [('Yahoo 뉴스', warning)
                                                  for warning in warnings])
            return items, [_fallback_note(symbol, 'Yahoo Finance 시세')]
        return items, []
    failures.append(('Yahoo Finance', ' · '.join(warnings) or '시세 없음'))
    if items:  # news without the indicator: keep it, gap stays visible
        return items, [f'{symbol}: 거시 지표 수집 실패 ('
                       + ' · '.join(f'{c} {label}' for c, label in failures) + ')']
    raise _chain_failure(symbol, failures)



def _labeled(fn, *args, **kwargs):
    """Run a collector on a worker thread, preserving its failure label.

    The label is captured in the thread that made the request; reading
    thread-local state after ``future.result()`` in the main thread
    would report the main thread's (empty) label instead.
    """
    try:
        return fn(*args, **kwargs), None
    except Exception as exc:
        label = getattr(exc, 'label', None) or request_error_label() or type(exc).__name__
        return None, label


def _symbol_news_fallback(sources, warnings, failures, lookback_hours):
    """GDELT title search for symbols whose Yahoo RSS news failed.

    SEC 8-K / DART major filings are already collected as primary
    evidence by collect_official; this auxiliary channel only covers
    the news-title gap Yahoo RSS left. A relevant GDELT result
    resolves that symbol's RSS warning (cause kept on the evidence);
    no result keeps the warning, now naming both channels. Calls are
    capped per bundle and paced inside gdelt_news, so a Yahoo outage
    across many symbols cannot become a GDELT burst.
    """
    import math
    timespan = f"{max(1, min(7, math.ceil(lookback_hours / 24)))}d"
    # Sequential by GDELT pacing, so the whole fallback shares one
    # budget; symbols past it keep their RSS gap warning with the
    # budget cause named instead of queueing indefinitely.
    deadline = _deadline(NEWS_FALLBACK_BUDGET_SECONDS)
    for position_symbol, yahoo_sym, name, warning in failures[:8]:
        clean_name = re.sub(r'\s+', ' ', str(name or '')).strip()
        query = f'"{clean_name}"' if clean_name else f'"{yahoo_sym}"'
        terms = [term for term in (yahoo_sym if re.fullmatch(r'[A-Za-z][A-Za-z.\-]{1,9}', str(yahoo_sym)) else '',
                                   clean_name.split(' ')[0] if clean_name else '')
                 if len(term) >= 2]
        try:
            items = gdelt_news(query, limit=6, timespan=timespan,
                               symbols=[position_symbol], require_terms=terms,
                               deadline=deadline)
        except Exception as exc:
            label = getattr(exc, 'label', None) or request_error_label() or type(exc).__name__
            warnings = [warning + f' · GDELT 대체도 확보 못함 ({label})'
                        if existing == warning else existing
                        for existing in warnings]
            continue
        _annotate_fallback(items, [('Yahoo RSS 뉴스', warning)])
        sources.extend(items)
        warnings = [existing for existing in warnings if existing != warning]
        warnings.append(_fallback_note(position_symbol,
                                       f'GDELT 뉴스 제목 {len(items)}건'))
    return warnings


def portfolio_bundle(snapshot, config):
    valuation_warnings = list(snapshot['warnings'])
    sources, warnings = [], list(valuation_warnings)
    jobs = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for p in snapshot['positions']:
            # An unverified/manual valuation is not external quote evidence.
            # A source string alone must not fabricate a Toss provider or URL.
            recorded = str(p.get('price_source') or '')
            base = recorded.removesuffix(' · 저장 수량 기준')
            close_reference = re.fullmatch(
                r'(네이버페이 증권(?:\(미국\))?|Nasdaq|Yahoo Finance) · ([0-9]{4}-[0-9]{2}-[0-9]{2}) 완료 일봉 종가 참고치',
                base)
            provider = close_reference.group(1) if close_reference else base
            public_hosts = {'Yahoo Finance': {'finance.yahoo.com'},
                            NAVER_KR: {'m.stock.naver.com', 'fchart.stock.naver.com'},
                            NAVER_US: {'m.stock.naver.com'}, NASDAQ: {'www.nasdaq.com'}}
            source_url = p.get('price_url')
            if base in ('Toss REST', 'Toss WebSocket'):
                provider = 'Toss Securities · 관측 시각 기준'
                source_url = ('https://openapi.tossinvest.com/api/v1/prices?symbols=' + quote(p['symbol'])
                              if base == 'Toss REST' else 'https://openapi.tossinvest.com/')
            elif (provider not in public_hosts or (provider == NASDAQ and not close_reference)
                  or not isinstance(source_url, str)):
                source_url = None
            else:
                try:
                    if urlsplit(source_url).hostname not in public_hosts[provider]:
                        source_url = None
                except ValueError:
                    source_url = None
            if source_url and stamp(p.get('price_at')) and decimal(p.get('price')) > 0:
                try:
                    mapped = yahoo_symbol(p, config.get('yahoo_overrides'))
                    listing = mapped if naver_matches_position(p, mapped) else None
                except ValueError:
                    listing = None
                quote_source = evidence(provider, p['symbol'] + ' 시세', source_url,
                                        {'regularMarketPrice': p['price'], 'currency': p['currency'],
                                         'listing_symbol': listing, 'source_note': recorded},
                                        p.get('price_at'), kind='quote', symbols=[p['symbol']],
                                        structured=True,
                                        quality=p['price_quality'],
                                        content_scope=('완료 일봉 종가; 시각은 정규장 마감 참고 기준, 실제 체결시각 미제공'
                                                       if close_reference else '저장 시세 관측값'))
                if close_reference:
                    session_date = close_reference.group(2)
                    quote_source.update(completed_close=True, session_date=session_date,
                                        fresh=session_date == p.get('price_session_date')
                                        and fresh_completed_close_position(p))
                    zone = p.get('price_session_zone')
                    if (p.get('price_refresh_status') == 'completed_close'
                            and p.get('price_close_cached') is True
                            and session_date == p.get('price_session_date')
                            and zone in (NEW_YORK, SEOUL) and stamp(p.get('price_close_fetched_at'))):
                        close_at = stamp(session_date + 'T00:00:00+00:00')
                        bound = last_completed_session(zone)
                        if (not quote_source['fresh'] and close_at and close_at.weekday() < 5
                                and 0 <= (bound - close_at.date()).days <= COMPLETED_CLOSE_MAX_LAG_DAYS):
                            quote_source['valuation_reference'] = True
                            quote_source['content_scope'] += ' · 확인된 캐시 종가로 평가한 참고치'
                elif p.get('price_refresh_status') == 'failed':
                    quote_source['fresh'] = False
                sources.append(quote_source)
            try:
                symbol = yahoo_symbol(p, config.get('yahoo_overrides'))
                jobs[pool.submit(_labeled, yahoo, symbol, allow_naver=naver_matches_position(p, symbol), market=p.get('market'), asset_type=p.get('asset_type'))] = (symbol, p['symbol'], p.get('name'))
            except ValueError:
                warnings.append(p['symbol'] + ': Yahoo 심볼 매핑을 설정해야 합니다.')
        news_failures = []
        for future in as_completed(jobs):
            value, label = future.result()
            if value is None:
                warnings.append(jobs[future][0] + ': 수집 실패 (' + label + ')')
                continue
            items, errs = value
            for item in items:
                item['symbols'] = sorted(set(item.get('symbols', []) + [jobs[future][1]]))
            sources.extend(items)
            warnings.extend(errs)
            for err in errs:
                if ': Yahoo RSS 뉴스 실패' in err:
                    news_failures.append((jobs[future][1], jobs[future][0],
                                          jobs[future][2], err))
    if news_failures:
        warnings = _symbol_news_fallback(sources, warnings, news_failures,
                                         config['news_lookback_hours'])
    from official_sources import collect_official
    official = collect_official(snapshot, config)
    sources.extend(official['sources'])
    warnings.extend(official['warnings'])
    return dict(sources=filter_evidence(sources, config['news_lookback_hours'], warnings), warnings=warnings,
                dossiers=official['dossiers'], valuation_warnings=valuation_warnings,
                research_settings=config.get('research', {}),
                collected_at=now(), coverage='SEC·DART 공시 재무/본문 발췌, 코드 계산, 시세 및 뉴스 요약; 누락은 종목별 표시')


def macro_bundle(config):
    # This function has no snapshot, account, positions or Agent 1 input.
    # Each feed/symbol/series runs its own channel chain (official RSS
    # -> alternate official RSS -> GDELT; FRED API if a BYOK key is set
    # -> keyless fredgraph.csv -> Treasury par yield; official daily
    # series -> Yahoo). No key is required: without FRED_API_KEY the
    # quantitative indicators still arrive through the public CSV, so
    # a missing key alone no longer makes every report partial. Only
    # an all-channel failure for a datum becomes a gap warning, naming
    # each channel's cause.
    sources, warnings, jobs = [], [], {}
    key = os.environ.get('FRED_API_KEY') or None
    # One overall bundle deadline shared by every chain, so a slow
    # provider cannot stretch the bundle by summing chain budgets.
    bundle_deadline = _deadline(MACRO_BUNDLE_BUDGET_SECONDS)
    with ThreadPoolExecutor(max_workers=6) as pool:
        for feed in config['macro_feeds']:
            jobs[pool.submit(_labeled, macro_feed_chain, feed,
                             deadline=min(bundle_deadline,
                                          _deadline(FEED_CHAIN_BUDGET_SECONDS)))] = feed['name']
        for symbol in config['macro_symbols']:
            # FX/futures symbols (KRW=X, CL=F) have no per-symbol
            # headline feed worth a Yahoo request; indices keep theirs.
            # The skip applies to the Yahoo fallback leg of the chain.
            jobs[pool.submit(_labeled, macro_symbol_chain, symbol, key,
                             0 if '=' in symbol else 4,
                             deadline=min(bundle_deadline,
                                          _deadline(SYMBOL_CHAIN_BUDGET_SECONDS)))] = symbol
        for series in config['fred_series']:
            jobs[pool.submit(_labeled, fred_series_chain, series, key,
                             deadline=bundle_deadline)] = series
        for future in as_completed(jobs):
            name = jobs[future]
            value, label = future.result()
            if value is None:
                warnings.append(name + ': 수집 실패 (' + label + ')')
                continue
            items, errs = value
            sources.extend(items)
            warnings.extend(errs)
            for source in items:
                warnings.extend(source.get('warnings') or [])
    return dict(sources=filter_evidence(sources, config['news_lookback_hours'], warnings),
                warnings=list(dict.fromkeys(warnings)),
                collected_at=now(), coverage='미국·유로존·한국·일본 공식 피드 및 글로벌 시장 지표. 모든 국가를 망라하지 않음. 채널별 대체 경로는 각 근거의 출처·기준시각에 표시.')



if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] in ('--yahoo-worker', '--yahoo-news-worker'):
        def emit(items, warnings):
            print(_YAHOO_RESULT + json.dumps({'sources': items, 'warnings': warnings}, ensure_ascii=False), flush=True)
        try:
            items, warnings = _yahoo_fetch(sys.argv[2], int(sys.argv[3]), news_only=sys.argv[1] == '--yahoo-news-worker', emit=emit)
            emit(items, warnings)
        except Exception as exc:
            print(_YAHOO_RESULT + json.dumps({'sources': [], 'warnings': [type(exc).__name__]}), flush=True)
    else:
        raise SystemExit('Run app.py or research_tools.py instead.')
