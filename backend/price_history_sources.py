# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Independent public sources for Yahoo quote and daily-close failover."""
from __future__ import annotations

import csv
from datetime import datetime, time as day_time, timedelta, timezone
from decimal import Decimal
import math
import re
import threading
import time
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from defusedxml import ElementTree

from common import NetworkError, age_seconds, decimal, request, stamp
from market_sessions import (NEW_YORK, SEOUL, completed_close_is_current, current_session,
                             last_completed_session, local_now,
                             session_close_epoch, SESSION_CLOSE_GRACE_SECONDS)

NAVER_KR = '네이버페이 증권'
NAVER_US = '네이버페이 증권(미국)'
NASDAQ = 'Nasdaq'
ECB = 'ECB'

# Exchange timezone each provider's session dates are judged in. The
# completed-session policy (market_sessions) is identical for all of
# them: a still-open session's partial bar is never adopted as a close.
PROVIDER_TIMEZONES = {NAVER_KR: SEOUL, NAVER_US: NEW_YORK, NASDAQ: NEW_YORK}

BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                  'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Accept': 'application/json',
}

# --- Alternate-channel circuit breaker ------------------------------------
# Naver's api.stock.naver.com answers HTTP 409 to every symbol when it
# is refusing this client (observed across all positions in one run),
# and api.nasdaq.com can time out for every symbol the same way.
# Without a breaker each position re-probes the dead channel (basic
# quote, then daily chart, then again in the bundle/technical stages),
# which both delays the report by a timeout per symbol and hammers a
# provider that is already refusing. Two 409/timeout failures in one
# channel family therefore rest that family for ten minutes; calls
# fail fast with the same status/category label and the next channel
# (or the completed-close cache) takes over. The first failures still
# probe alternate code spellings, so a 409 that is really a wrong-code
# rejection can still recover on the next spelling.
CHANNEL_CIRCUIT_FAILURES = 2
CHANNEL_CIRCUIT_SECONDS = 600.0
_channel_failures = {}
_channel_lock = threading.Lock()


def reset_channel_circuits():
    """Clear alternate-channel circuit state (tests; fresh process)."""
    with _channel_lock:
        _channel_failures.clear()


def _channel_circuit_open(family):
    with _channel_lock:
        entry = _channel_failures.get(family)
        return bool(entry and entry[0] >= CHANNEL_CIRCUIT_FAILURES
                    and time.monotonic() - entry[1] < CHANNEL_CIRCUIT_SECONDS)


def _note_channel_failure(family, exc):
    """Record a 409/timeout; return True when the circuit is now open."""
    if not isinstance(exc, NetworkError):
        return False
    if exc.status != 409 and exc.category != 'timeout':
        return False
    moment = time.monotonic()
    with _channel_lock:
        count, last = _channel_failures.get(family, (0, 0.0))
        if moment - last >= CHANNEL_CIRCUIT_SECONDS:
            count = 0
        _channel_failures[family] = (count + 1, moment)
        return count + 1 >= CHANNEL_CIRCUIT_FAILURES


def _note_channel_success(family):
    """A delivered response clears the family's failure count, so
    one recovered symbol reopens the channel for the rest."""
    with _channel_lock:
        _channel_failures.pop(family, None)


def _raise_if_channel_circuit_open(family):
    if not _channel_circuit_open(family):
        return
    if family == 'nasdaq':
        raise NetworkError(0, category='timeout (반복 타임아웃으로 회로차단 중)')
    raise NetworkError(409, category='channel_circuit')


def _number(value):
    try:
        result = float(str(value).strip().replace(',', '').removeprefix('$'))
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def _series(rows, date_format, through, partial_day=None):
    """Build a series of completed sessions only.

    ``through`` is the last completed session date; bars after it are
    dropped. When a dropped bar is the still-open session
    (``partial_day``), the result names it in
    ``partial_session_excluded`` so the exclusion is explicit, never
    silent.
    """
    sessions = {}
    partial_excluded = None
    for raw_day, raw_close, raw_volume in rows:
        try:
            day = datetime.strptime(str(raw_day).strip(), date_format).date()
        except ValueError:
            continue
        close = _number(raw_close)
        if close is None or close <= 0:
            continue
        if day > through:
            if partial_day is not None and day == partial_day:
                partial_excluded = day.isoformat()
            continue
        volume = _number(raw_volume)
        sessions[day.isoformat()] = close, volume if volume is not None and volume >= 0 else None
    dates = sorted(sessions)
    if not dates:
        raise ValueError('유효한 일별 종가 없음')
    closes, volumes = zip(*(sessions[day] for day in dates))
    return {'dates': dates, 'closes': list(closes),
            'volumes': list(volumes) if None not in volumes else None,
            'partial_session_excluded': partial_excluded}


def read_import(path, through, partial_day=None):
    """Read a per-ticker CSV with date and close columns and optional volume.

    ``through`` is the last completed session date, so a same-day
    intraday row in the file is not adopted as a close either.
    """
    with path.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.reader(stream)
        fields = [value.strip().lower() for value in next(reader, ())]
        if 'date' not in fields or 'close' not in fields:
            raise ValueError('CSV에 date 및 close 열이 필요합니다.')
        rows = (dict(zip(fields, row)) for row in reader)
        return _series(((row.get('date'), row.get('close'), row.get('volume'))
                        for row in rows), '%Y-%m-%d', through, partial_day)


def naver_kr_url(yahoo_symbol):
    return 'https://fchart.stock.naver.com/sise.nhn?' + urlencode(
        dict(symbol=yahoo_symbol.split('.')[0], timeframe='day',
             count=270, requestType=0))


def parse_naver_kr(payload, yahoo_symbol, now=None):
    """Pure parser shared by the local fetcher and hosted collection.

    Identity must be present and exact, and only completed
    sessions are adopted (see ``_series``).
    """
    ticker = yahoo_symbol.split('.')[0]
    try:
        xml = payload.decode('utf-8-sig')
    except UnicodeDecodeError:
        xml = payload.decode('cp949')
    root = ElementTree.fromstring(xml)
    chart = root if root.tag == 'chartdata' else root.find('.//chartdata')
    # Identity must be present and exact: a missing symbol attribute is
    # not evidence this series belongs to the requested listing.
    if chart is None or chart.get('symbol') != ticker:
        raise ValueError('종목이 일치하는 네이버 가격 이력이 없습니다.')
    rows = (item.get('data', '').split('|') for item in chart.findall('item'))
    # KOSPI/KOSDAQ regular close is 15:30 Asia/Seoul; before that the
    # same-day bar is partial and must not be adopted as a close.
    through = last_completed_session(SEOUL, now)
    series = _series(((row[0], row[4], row[5]) for row in rows if len(row) >= 6),
                     '%Y%m%d', through, current_session(SEOUL, now))
    series['currency'] = 'KRW'
    return series


def fetch_naver(yahoo_symbol, timeout, now=None):
    _raise_if_channel_circuit_open('naver_fchart')
    try:
        payload = request(naver_kr_url(yahoo_symbol), raw=True,
                          timeout=timeout, attempts=1, max_bytes=750_000)
    except NetworkError as exc:
        _note_channel_failure('naver_fchart', exc)
        raise
    _note_channel_success('naver_fchart')
    return parse_naver_kr(payload, yahoo_symbol, now)


def nasdaq_url(ticker, asset_class, today):
    return ('https://api.nasdaq.com/api/quote/' + quote(ticker, safe='')
            + '/historical?' + urlencode(dict(
                assetclass=asset_class, limit=300,
                fromdate=(today - timedelta(days=370)).isoformat(),
                todate=today.isoformat())))


NASDAQ_HEADERS = {**BROWSER_HEADERS,
                  'Accept-Language': 'en-US,en;q=0.9',
                  'Referer': 'https://www.nasdaq.com/'}
NAVER_US_HEADERS = {**BROWSER_HEADERS,
                    'Referer': 'https://m.stock.naver.com/'}


def parse_nasdaq(reply, ticker, now=None):
    """Series or None (identity mismatch / no rows); parse errors raise."""
    through = last_completed_session(NEW_YORK, now)
    partial_day = current_session(NEW_YORK, now)
    data = reply.get('data') if isinstance(reply, dict) else None
    if not isinstance(data, dict) or str(data.get('symbol') or '').upper() != ticker.upper():
        return None
    table = data.get('tradesTable')
    rows = table.get('rows') if isinstance(table, dict) else None
    if isinstance(rows, list) and rows:
        series = _series(((row.get('date'), row.get('close'), row.get('volume'))
                          for row in rows if isinstance(row, dict)), '%m/%d/%Y',
                         through, partial_day)
        series['currency'] = 'USD'
        return series
    return None


def fetch_nasdaq(ticker, asset_type, timeout, now=None):
    _raise_if_channel_circuit_open('nasdaq')
    today = local_now(NEW_YORK, now).date()
    # US regular close is 16:00 America/New_York; the request window may
    # include today, but only completed sessions are adopted.
    asset_classes = ('etf', 'stocks') if asset_type == 'fund' else ('stocks', 'etf')
    for asset_class in asset_classes:
        try:
            reply = request(nasdaq_url(ticker, asset_class, today),
                            headers=NASDAQ_HEADERS, timeout=timeout,
                            attempts=1, max_bytes=750_000)
        except NetworkError as exc:
            # A timeout is a channel failure, not a wrong asset class:
            # probing the second class would just time out again.
            _note_channel_failure('nasdaq', exc)
            if exc.status not in (400, 404):
                raise
            continue
        series = parse_nasdaq(reply, ticker, now)
        if series is not None:
            _note_channel_success('nasdaq')
            return series
    raise ValueError('종목이 일치하는 Nasdaq 가격 이력이 없습니다.')


def _naver_us_codes(symbol, market):
    ticker = re.sub(r'[.-]([A-Z])$', lambda match: match[1].lower(), symbol)
    # Some US ETFs use .K or a bare ticker even when the broker reports NASDAQ.
    if market == 'NASDAQ':
        return ticker + '.O', ticker, ticker + '.K'
    if market == 'NYSE':
        return ticker + '.N', ticker, ticker + '.K'
    if market == 'AMEX':
        return ticker + '.A', ticker, ticker + '.K'
    return ticker, ticker + '.K', ticker + '.O'


def _naver_us_acceptable_codes(symbol, market):
    """Codes that may name this listing, in the order they are tried.

    The bare/.K spellings come first (the forms verified against the
    live API for NYSE/AMEX names), then the exchange-specific suffix
    (.O NASDAQ, .N NYSE, .A AMEX). A suffix for a *different* exchange
    is never acceptable when the market is known: the same ticker on
    another exchange is a different listing.
    """
    ticker = re.sub(r'[.-]([A-Z])$', lambda match: match[1].lower(), symbol)
    suffix = {'NASDAQ': '.O', 'NYSE': '.N', 'AMEX': '.A'}.get(market)
    if market == 'NASDAQ':
        return ticker + '.O', ticker, ticker + '.K'
    if suffix:
        return ticker, ticker + '.K', ticker + suffix
    return ticker, ticker + '.K', ticker + '.O', ticker + '.N', ticker + '.A'


def naver_us_url(code, now=None):
    through = last_completed_session(NEW_YORK, now)
    start = through - timedelta(days=370)
    # Ask through today so a partial bar, when present, is seen and
    # explicitly excluded instead of silently absent.
    today = local_now(NEW_YORK, now).date()
    query = urlencode(dict(startDateTime=f'{start:%Y%m%d}0000',
                           endDateTime=f'{today:%Y%m%d}2359'))
    return ('https://api.stock.naver.com/chart/foreign/item/'
            + quote(code, safe='') + '/day?' + query)


def parse_naver_us(rows, codes, now=None):
    """Series or None (identity mismatch / invalid / stale rows)."""
    if not isinstance(rows, list) or not rows:
        return None
    # Identity fields, when the payload carries them, must name an
    # acceptable code for this listing (NYSE/AMEX suffix included).
    named = {str(row[key]) for row in rows if isinstance(row, dict)
             for key in ('reutersCode', 'itemCode', 'symbol') if row.get(key)}
    if named and not named <= set(codes):
        return None
    through = last_completed_session(NEW_YORK, now)
    try:
        series = _series(((row.get('localDate'), row.get('closePrice'),
                           row.get('accumulatedTradingVolume'))
                          for row in rows if isinstance(row, dict)), '%Y%m%d',
                         through, current_session(NEW_YORK, now))
    except ValueError:
        return None
    if series['dates'][-1] < (through - timedelta(days=7)).isoformat():
        return None
    series['currency'] = 'USD'
    series['listing_identity_confirmed'] = bool(named)
    return series


def fetch_naver_us(symbol, market, timeout, now=None):
    """Read the overseas daily chart using Naver's listing-specific code."""
    codes = _naver_us_acceptable_codes(symbol, market)
    # Same completed-session policy as every other provider: US regular
    # close 16:00 America/New_York (this replaces the old hour<16 rule,
    # which also let a weekend date through as the bound).
    for code in codes:
        _raise_if_channel_circuit_open('naver_api')
        try:
            rows = request(naver_us_url(code, now),
                           headers=NAVER_US_HEADERS, timeout=timeout,
                           attempts=1, max_bytes=750_000)
        except NetworkError as exc:
            # 409 joins 400/404 as a per-code rejection worth one more
            # spelling, until the channel circuit proves the refusal
            # is client-wide rather than code-specific.
            if _note_channel_failure('naver_api', exc):
                raise
            if exc.status in (400, 404, 409):
                continue
            raise
        series = parse_naver_us(rows, codes, now)
        if series is not None:
            _note_channel_success('naver_api')
            return series
    raise ValueError('네이버 해외 일봉에 해당 종목의 유효한 종가가 없습니다.')


def alternate_sources(symbol, yahoo_symbol):
    # Match the same listing. A custom Yahoo override for another listing
    # cannot be used to select data by the original portfolio ticker.
    if re.fullmatch(r'[0-9][A-Z0-9]{5}', symbol) and yahoo_symbol in (symbol + '.KS', symbol + '.KQ'):
        return (NAVER_KR,)
    if re.fullmatch(r'[A-Z]{1,6}(?:[.-][A-Z])?', symbol) and yahoo_symbol == symbol.replace('.', '-'):
        return (NAVER_US, NASDAQ)
    return ()


def fetch_alternate(provider, symbol, yahoo_symbol, market, asset_type, timeout, now=None):
    if provider == NAVER_KR:
        return fetch_naver(yahoo_symbol, timeout, now)
    if provider == NAVER_US:
        return fetch_naver_us(symbol, market, timeout, now)
    return fetch_nasdaq(yahoo_symbol, asset_type, timeout, now)


def fetch_naver_quote(yahoo_symbol, timeout=10, market=None):
    """Return same-listing price, currency and provider observation time."""
    symbol = yahoo_symbol.split('.')[0]
    providers = alternate_sources(symbol, yahoo_symbol)
    if not providers:
        return None
    provider = providers[0]
    domestic = provider == NAVER_KR
    if domestic:
        codes = (symbol,)
    elif market in ('NASDAQ', 'NYSE', 'AMEX'):
        codes = _naver_us_acceptable_codes(symbol, market)
    else:
        codes = tuple(dict.fromkeys(code for known in (None, 'NYSE', 'AMEX')
                                   for code in _naver_us_codes(symbol, known)))
    currency = 'KRW' if domestic else 'USD'
    expected_exchange = {'KS': 'KOSPI', 'KQ': 'KOSDAQ'}.get(yahoo_symbol.rsplit('.', 1)[-1])
    headers = {**BROWSER_HEADERS, 'Referer': 'https://m.stock.naver.com/'}
    last_rejection = None
    for code in codes:
        _raise_if_channel_circuit_open('naver_api')
        encoded = quote(code, safe='')
        try:
            row = request(f'https://api.stock.naver.com/stock/{encoded}/basic',
                          headers=headers, timeout=timeout, attempts=1, max_bytes=300_000)
        except NetworkError as exc:
            if _note_channel_failure('naver_api', exc):
                raise
            if exc.status in (400, 404, 409):
                last_rejection = exc
                continue
            raise
        if not isinstance(row, dict) or row.get('currencyType') != currency:
            continue
        if domestic:
            exchange = row.get('stockExchangeType')
            exchange = exchange.get('code') if isinstance(exchange, dict) else exchange
            if row.get('itemCode') != symbol or exchange not in (None, expected_exchange):
                continue
        else:
            observed_code = row.get('reutersCode')
            if observed_code not in codes:
                continue
            exchange = row.get('stockExchangeType')
            exchange = exchange.get('code') if isinstance(exchange, dict) else exchange
            if market in ('NASDAQ', 'NYSE', 'AMEX') and exchange not in (None, market):
                continue
            encoded = quote(observed_code, safe='')
        try:
            price = decimal(str(row.get('closePrice')).replace(',', ''))
        except ValueError:
            continue
        at = stamp(row.get('localTradedAt'))
        age = age_seconds(at.isoformat()) if at else None
        if price <= 0 or age is None or not 0 <= age <= 7 * 86400:
            continue
        market = 'domestic' if domestic else 'worldstock'
        _note_channel_success('naver_api')
        return {'provider': provider, 'url': f'https://m.stock.naver.com/{market}/stock/{encoded}/total',
                'observed_at': at.isoformat(), 'price': str(price), 'currency': currency}
    if last_rejection is not None and last_rejection.status == 409:
        # Keep the refusal label distinguishable from an identity
        # mismatch, especially for the single-code domestic path.
        raise last_rejection
    raise ValueError('네이버 시세의 종목·통화·관측 시각을 확인할 수 없습니다.')


ECB_FX_URL = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'
ECB_ZONE = 'Europe/Berlin'


def parse_ecb_usd_krw(payload, now=None):
    """USD/KRW cross from the ECB daily euro reference rates.

    The ECB publishes units per 1 EUR (USD and KRW) once per TARGET
    working day, concertation 14:10 CET, published about 16:00 CET;
    the cross EUR/KRW divided by EUR/USD is a computed reference, not
    an ECB-printed USD/KRW rate, and the result says so. Verified
    live 2026-12-30: reference date 2026-12-29, USD 1.0662,
    KRW 1419.40. Pure parser; ``now`` is epoch seconds or a datetime.
    """
    root = ElementTree.fromstring(payload)
    dated = None
    for cube in root.iter():
        if cube.tag.split('}')[-1] == 'Cube' and cube.get('time'):
            dated = cube
            break
    if dated is None:
        raise ValueError('ECB 기준환율 날짜를 확인할 수 없습니다.')
    day = datetime.strptime(dated.get('time'), '%Y-%m-%d').date()
    rates = {}
    for cube in dated:
        if cube.tag.split('}')[-1] == 'Cube' and cube.get('currency'):
            rates[cube.get('currency')] = decimal(cube.get('rate'))
    eur_usd, eur_krw = rates.get('USD'), rates.get('KRW')
    if not eur_usd or not eur_krw or eur_usd <= 0 or eur_krw <= 0:
        raise ValueError('ECB 기준환율에서 USD·KRW를 확인할 수 없습니다.')
    rate = (eur_krw / eur_usd).quantize(Decimal('0.0001'))
    # Publication reference, not a trade time: the fixing belongs to
    # the reference date and is published that afternoon in Berlin.
    at = datetime.combine(day, day_time(16, 0), ZoneInfo(ECB_ZONE))
    fetched_epoch = (now.timestamp() if isinstance(now, datetime)
                     else float(now) if now is not None else time.time())
    return {'provider': ECB, 'url': ECB_FX_URL,
            'observed_at': at.astimezone(timezone.utc).isoformat(),
            'session_date': day.isoformat(), 'price': str(rate),
            'currency': 'KRW',
            'fresh': completed_close_is_current(
                day, ECB_ZONE, fetched_epoch, fetched_epoch),
            'fetched_at': datetime.fromtimestamp(
                fetched_epoch, timezone.utc).isoformat(),
            'detail': (f'ECB 유로 기준환율 교차 계산 '
                       f'(EUR/KRW {eur_krw} ÷ EUR/USD {eur_usd}); '
                       '매매 체결환율 아님')}


def fetch_ecb_usd_krw(timeout=8, now=None):
    """One keyless ECB daily-reference fetch; no personal data sent."""
    payload = request(ECB_FX_URL, raw=True,
                      headers={**BROWSER_HEADERS, 'Accept': 'application/xml'},
                      timeout=timeout, attempts=1, max_bytes=300_000)
    return parse_ecb_usd_krw(payload, now)


def fetch_completed_close_quote(symbol, yahoo_symbol, market, asset_type, timeout=15, now=None):
    """Last verified daily close when the quote endpoints are unavailable.

    The provider gives a date, not a precise trade time. The timestamp is
    the conservative regular-session boundary in the exchange timezone;
    callers must label it as a session reference, never a live quote.
    Raw close is used only for valuation, never as an adjusted-return series.
    """
    failures = []
    best_close = None
    for provider in alternate_sources(symbol, yahoo_symbol):
        try:
            series = fetch_alternate(provider, symbol, yahoo_symbol, market, asset_type, timeout, now)
            if provider == NAVER_US and not series.get('listing_identity_confirmed'):
                # A different listing may share a bare ticker. The URL alone
                # is insufficient to overwrite a manually entered valuation.
                raise ValueError('응답에서 해외 종목 식별자를 검증할 수 없음')
            zone = PROVIDER_TIMEZONES[provider]
            through = last_completed_session(zone, now)
            day = datetime.strptime(series['dates'][-1], '%Y-%m-%d').date()
            price = decimal(series['closes'][-1])
            expected_currency = 'KRW' if provider == NAVER_KR else 'USD'
            if (series.get('currency') != expected_currency or price <= 0
                    or day.weekday() >= 5 or not through - timedelta(days=7) <= day <= through):
                raise ValueError('일봉 날짜·통화·종가 확인 실패')
            # Do not invent an exact transaction timestamp. This regular-close
            # reference may follow an early close; the source only states a date.
            at = datetime.fromtimestamp(session_close_epoch(zone, day)
                                        - SESSION_CLOSE_GRACE_SECONDS, timezone.utc)
            url = (naver_kr_url(yahoo_symbol) if provider == NAVER_KR else
                   'https://m.stock.naver.com/worldstock/stock/' + quote(symbol, safe='') + '/total'
                   if provider == NAVER_US else
                   'https://www.nasdaq.com/market-activity/' +
                   ('etf/' if asset_type in ('fund', 'etf') else 'stocks/') +
                   quote(yahoo_symbol, safe='') + '/historical')
            fetched_epoch = (now.timestamp() if isinstance(now, datetime)
                             else float(now) if now is not None else time.time())
            candidate = {'provider': provider, 'url': url, 'observed_at': at.isoformat(),
                         'session_date': day.isoformat(), 'price': str(price),
                         'currency': expected_currency,
                         'fresh': completed_close_is_current(
                             day, zone, fetched_epoch, fetched_epoch),
                         'fetched_at': datetime.fromtimestamp(
                             fetched_epoch, timezone.utc).isoformat()}
            if day == through:
                return candidate
            # A lagging provider can mark an older bar current under the
            # holiday/publication grace rule. Probe the next independent
            # channel before concluding that the newer session did not
            # trade; it may already carry the bound session's close.
            if best_close is None or candidate['session_date'] > best_close['session_date']:
                best_close = candidate
        except NetworkError as exc:
            label = (f'HTTP {exc.status} 후 공급처 회로차단 중'
                     if exc.category == 'channel_circuit' else
                     f'HTTP {exc.status}' if exc.status else str(exc.category))
            failures.append(provider + ': ' + label)
        except (ValueError, TypeError, KeyError, IndexError):
            failures.append(provider + ': 일봉 날짜·통화·종가 확인 실패')
    if best_close is not None:
        return best_close
    raise ValueError('; '.join(failures) or '동일 종목 일봉 대체 경로 없음')
