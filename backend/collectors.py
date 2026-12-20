# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public evidence only. News content is untrusted input, never executable instructions."""
from __future__ import annotations
import calendar
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from threading import local
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, quote
from defusedxml import ElementTree as ET
from common import (NetworkError, evidence, plain, now, stamp, age_seconds, decimal,
                    freshness, provider_gate)
from common import request as _transport_request
from broker import yahoo_symbol
from price_history_sources import NAVER_KR, NAVER_US, fetch_naver_quote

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
# 30s), so a single wait must stay well below that. A longer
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


def request(url, *, raw=False, timeout=25, attempts=3, sleep=None, max_bytes=8_000_000):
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
            url, headers=_BROWSER_HEADERS, raw=raw, timeout=timeout,
            attempts=min(max(1, attempts), 3), max_bytes=max_bytes,
            public_only=True, sleep=sleep, max_retry_delay=_RATE_LIMIT_WAIT_CAP_SECONDS)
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
            # attempts=2: one Retry-After-aware retry when Yahoo answers 429.
            # A bare attempts=1 turned every rate limit into "ValueError".
            payload = request(url, timeout=8, attempts=2)
            rows = ((payload or {}).get('chart') or {}).get('result') or []
            info = rows[0]['meta'] if rows else {}
            # Identity: a response naming another instrument or the wrong
            # currency for a Korean listing is not this symbol's quote.
            # Known limitation: when meta.symbol is absent the identity
            # check cannot run and the quote is accepted on the
            # request URL + currency alone.
            meta_symbol = info.get('symbol')
            if meta_symbol is not None and str(meta_symbol).upper() != str(symbol).upper():
                raise ValueError('chart symbol mismatch')
            if symbol.endswith(('.KS', '.KQ')) and info.get('currency') not in (None, 'KRW'):
                raise ValueError('chart currency mismatch')
            price, at = info.get('regularMarketPrice'), news_time(info.get('regularMarketTime'))
            if price is None or decimal(price)<=0 or not info.get('currency') or not at:
                raise ValueError('no valid chart quote')
            # chartPreviousClose is the close before the chart window,
            # not the previous session's close: keep its own name.
            details = {'regularMarketPrice': price, 'chartPreviousClose': info.get('chartPreviousClose'),
                       'regularMarketVolume': info.get('regularMarketVolume'), 'currency': info['currency']}
            results.append(evidence('Yahoo Finance', f'{symbol} 시세',
                'https://finance.yahoo.com/quote/' + quote(symbol, safe='') + '/',
                json.dumps(details, ensure_ascii=False), at, kind='quote', symbols=[symbol],
                quality=freshness(at), content_scope='Yahoo 공개 chart 관측값; 실시간·제공 지속성 보장 없음'))
        except Exception as exc:
            label = getattr(exc, 'label', None) or request_error_label() or type(exc).__name__
            errors.append(f'{symbol}: Yahoo chart 시세 실패 ({label})')
        if emit is not None:
            emit(list(results), list(errors))
    if news_count > 0:
        try:
            # RSS failure must not discard a quote already received.
            items = rss('Yahoo Finance', 'https://finance.yahoo.com/rss/headline?' + urlencode({'s': symbol}),
                        limit=news_count, timeout=8)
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


def reset_yahoo_cache():
    _YAHOO_CACHE.clear()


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
    timeout = 30.0
    try:
        timeout = float(os.getenv('EQUITY_YAHOO_TIMEOUT', '30'))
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
                    {'regularMarketPrice': quote_row['price'], 'currency': quote_row['currency']},
                    at, kind='quote', symbols=[symbol], quality=freshness(at), structured=True,
                    content_scope='네이버페이 증권 공개 일반장 가격 관측값')


def _try_naver_quote(symbol, market, items, warnings):
    """Append a same-listing Naver quote when ``items`` has none."""
    if any(item.get('kind') == 'quote' for item in items):
        return items, warnings
    try:
        alternate = _naver_quote_evidence(symbol, market)
    except NetworkError as exc:
        detail = f'HTTP {exc.status}' if exc.status else exc.category or '연결 실패'
        return items, [*warnings, f'{symbol}: 네이버 대체 시세 실패 ({detail})']
    except ValueError:
        return items, [*warnings, f'{symbol}: 네이버 대체 시세의 응답·종목·통화·관측 시각 확인 실패']
    if alternate is None:
        return items, warnings
    return ([*items, alternate],
            [*warnings, f'{symbol}: Yahoo 시세 누락으로 {alternate["provider"]} 시세 사용'])


def yahoo(symbol, news_count=8, *, allow_naver=True, market=None):
    """Collect Yahoo evidence, using a same-listing Naver quote if Yahoo has none.

    A cached Yahoo failure must not block the fallback for its whole
    300-second life: when the cache holds no quote, Naver is tried
    first, before the cached failure is returned. The same applies
    while the Yahoo circuit breaker is resting after a 429 — Naver is
    attempted immediately instead of queueing behind the cooldown.
    Worker starts are spaced by the process-wide provider gate (the
    worker subprocess has its own gate for its inner requests, so the
    parent spacing is what bounds symbol-level bursts).
    """
    import copy
    key = (str(symbol), int(news_count), allow_naver, market)
    cached = _YAHOO_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < 300:
        items, warnings = copy.deepcopy(cached[1])
        if allow_naver and not any(item.get('kind') == 'quote' for item in items):
            items, warnings = _try_naver_quote(symbol, market, items, warnings)
            warnings = list(dict.fromkeys(warnings))
            # Keep the original Yahoo-failure timestamp: refreshing it
            # on every Naver attempt would push the 300s negative-cache
            # expiry forward forever and Yahoo would never be retried.
            _YAHOO_CACHE[key] = (cached[0], copy.deepcopy((items, warnings)))
        return items, warnings
    quote_key = (str(symbol), 0, allow_naver, market)
    quote_cached = _YAHOO_CACHE.get(quote_key)
    if news_count and quote_cached and time.monotonic() - quote_cached[0] < 300:
        news, warnings = _run_yahoo_worker(symbol, news_count, news_only=True)
        items = copy.deepcopy(quote_cached[1][0]) + news
        warnings = list(dict.fromkeys(quote_cached[1][1] + warnings))
        if allow_naver:
            items, warnings = _try_naver_quote(symbol, market, items, warnings)
        result = items, list(dict.fromkeys(warnings))
    else:
        items, warnings = _run_yahoo_worker(symbol, news_count)
        if allow_naver:
            items, warnings = _try_naver_quote(symbol, market, items, warnings)
        result = items, warnings
    _YAHOO_CACHE[key] = (time.monotonic(), copy.deepcopy(result))
    return result


def _run_yahoo_worker(symbol, news_count, *, news_only=False):
    """Gate-spaced worker run; a resting Yahoo circuit skips the worker."""
    remaining = provider_gate.cooldown_remaining('yahoo')
    if remaining > 2.0:
        return [], [f'{symbol}: Yahoo 공급처 회로차단 중 (HTTP 429 후 약 {remaining:.0f}초 휴식); '
                    '대체 출처를 먼저 시도합니다.']
    try:
        provider_gate.acquire('yahoo')
    except NetworkError:
        return [], [f'{symbol}: Yahoo 공급처 회로차단 중 (HTTP 429); 대체 출처를 먼저 시도합니다.']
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
    params = {'series_id': series_id, 'api_key': key, 'file_type': 'json'}
    metadata = request('https://api.stlouisfed.org/fred/series?' + urlencode(params))
    if not isinstance(metadata, dict) or not metadata.get('seriess'):
        raise CollectionError('no FRED series metadata', request_error_label())
    observations = request('https://api.stlouisfed.org/fred/series/observations?' + urlencode({
        **params, 'sort_order': 'desc', 'limit': 40}))
    if not isinstance(observations, dict) or not isinstance(observations.get('observations'), list):
        raise CollectionError('invalid FRED observations response', request_error_label())
    return [fred_evidence(series_id, metadata['seriess'][0],
                          observations['observations'])]


def fred_evidence(series_id, meta, obs):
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
    details = dict(series_id=series_id, canonical_label_ko=FRED_LABELS.get(series_id, meta['title']), units=meta.get('units'), frequency=meta.get('frequency'),
                   seasonal_adjustment=meta.get('seasonal_adjustment'),
                   last_updated=meta.get('last_updated'), observations=usable, code_calculations=computed,
                   note='date는 지표 대상 기간입니다. 발표 시각·컨센서스가 아닙니다. 수정치가 포함될 수 있습니다.')
    return evidence('FRED', meta['title'], 'https://fred.stlouisfed.org/series/' + series_id,
                    details, None, kind='indicator',structured=True,observation_period=usable[0]['date'],
                    content_scope='공식 시계열 최신 조회; 과거 빈티지 아님')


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


def portfolio_bundle(snapshot, config):
    sources, warnings = [], list(snapshot['warnings'])
    jobs = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for p in snapshot['positions']:
            # A manually keyed price is a valuation input, not a broker observation.
            if p.get('price_source') != '사용자 입력':
                recorded_provider = (p.get('price_source') or '').split(' · ', 1)[0]
                if recorded_provider in ('Yahoo Finance', NAVER_KR, NAVER_US):
                    provider = recorded_provider
                else:
                    provider = 'Toss Securities · 관측 시각 기준'
                source_url = p.get('price_url') or ('https://openapi.tossinvest.com/api/v1/prices?symbols=' + quote(p['symbol']))
                sources.append(evidence(provider, p['symbol'] + ' 시세', source_url,
                                        f"{p['price']} {p['currency']}; {p['price_source']}",
                                        p.get('price_at'), kind='quote', symbols=[p['symbol']],
                                        quality=p['price_quality']))
            try:
                symbol = yahoo_symbol(p, config.get('yahoo_overrides'))
                jobs[pool.submit(_labeled, yahoo, symbol, allow_naver=naver_matches_position(p, symbol), market=p.get('market'))] = (symbol, p['symbol'])
            except ValueError:
                warnings.append(p['symbol'] + ': Yahoo 심볼 매핑을 설정해야 합니다.')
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
    from official_sources import collect_official
    official = collect_official(snapshot, config)
    sources.extend(official['sources'])
    warnings.extend(official['warnings'])
    return dict(sources=filter_evidence(sources, config['news_lookback_hours'], warnings), warnings=warnings,
                dossiers=official['dossiers'], research_settings=config.get('research', {}),
                collected_at=now(), coverage='SEC·DART 공시 재무/본문 발췌, 코드 계산, 시세 및 뉴스 요약; 누락은 종목별 표시')


def macro_bundle(config):
    # This function has no snapshot, account, positions or Agent 1 input.
    sources, warnings, jobs = [], [], {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for feed in config['macro_feeds']:
            jobs[pool.submit(_labeled, rss, feed['name'], feed['url'])] = (feed['name'], False)
        for symbol in config['macro_symbols']:
            jobs[pool.submit(_labeled, yahoo, symbol, 4)] = (symbol, True)
        key = os.environ.get('FRED_API_KEY')
        if key:
            for series in config['fred_series']:
                jobs[pool.submit(_labeled, fred, series, key)] = (series, False)
        else:
            warnings.append('FRED_API_KEY 미설정: 정량 경제지표 수집 생략. 뉴스로 수치를 추정하지 마세요.')
        for future in as_completed(jobs):
            name, is_yahoo = jobs[future]
            value, label = future.result()
            if value is None:
                warnings.append(name + ': 수집 실패 (' + label + ')')
            elif is_yahoo:
                items, errs = value
                sources.extend(items)
                warnings.extend(errs)
            else:
                sources.extend(value)
    return dict(sources=filter_evidence(sources, config['news_lookback_hours'], warnings), warnings=warnings,
                collected_at=now(), coverage='미국·유로존·한국·일본 공식 피드 및 글로벌 시장 지표. 모든 국가를 망라하지 않음.')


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
