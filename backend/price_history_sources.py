# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Independent sources for daily closes when Yahoo limits requests."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta
import math
import re
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from defusedxml import ElementTree

from common import NetworkError, request

NAVER_KR = '네이버페이 증권'
NAVER_US = '네이버페이 증권(미국)'
NASDAQ = 'Nasdaq'

_BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                  'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Accept': 'application/json',
}


def _number(value):
    try:
        result = float(str(value).strip().replace(',', '').removeprefix('$'))
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def _series(rows, date_format, through):
    sessions = {}
    for raw_day, raw_close, raw_volume in rows:
        try:
            day = datetime.strptime(str(raw_day).strip(), date_format).date()
        except ValueError:
            continue
        close = _number(raw_close)
        if day > through or close is None or close <= 0:
            continue
        volume = _number(raw_volume)
        sessions[day.isoformat()] = close, volume if volume is not None and volume >= 0 else None
    dates = sorted(sessions)
    if not dates:
        raise ValueError('유효한 일별 종가 없음')
    closes, volumes = zip(*(sessions[day] for day in dates))
    return {'dates': dates, 'closes': list(closes),
            'volumes': list(volumes) if None not in volumes else None}


def read_import(path, today):
    """Read a per-ticker CSV with date and close columns and optional volume."""
    with path.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.reader(stream)
        fields = [value.strip().lower() for value in next(reader, ())]
        if 'date' not in fields or 'close' not in fields:
            raise ValueError('CSV에 date 및 close 열이 필요합니다.')
        rows = (dict(zip(fields, row)) for row in reader)
        return _series(((row.get('date'), row.get('close'), row.get('volume'))
                        for row in rows), '%Y-%m-%d', today)


def fetch_naver(yahoo_symbol, timeout):
    ticker = yahoo_symbol.split('.')[0]
    url = 'https://fchart.stock.naver.com/sise.nhn?' + urlencode(
        dict(symbol=ticker, timeframe='day', count=270, requestType=0))
    payload = request(url, raw=True, timeout=timeout, attempts=1, max_bytes=750_000)
    try:
        xml = payload.decode('utf-8-sig')
    except UnicodeDecodeError:
        xml = payload.decode('cp949')
    root = ElementTree.fromstring(xml)
    chart = root if root.tag == 'chartdata' else root.find('.//chartdata')
    if chart is None or chart.get('symbol', ticker) != ticker:
        raise ValueError('종목이 일치하는 네이버 가격 이력이 없습니다.')
    rows = (item.get('data', '').split('|') for item in chart.findall('item'))
    today = datetime.now(ZoneInfo('Asia/Seoul')).date()
    return _series(((row[0], row[4], row[5]) for row in rows if len(row) >= 6),
                   '%Y%m%d', today)


def fetch_nasdaq(ticker, asset_type, timeout):
    today = datetime.now(ZoneInfo('America/New_York')).date()
    asset_classes = ('etf', 'stocks') if asset_type == 'fund' else ('stocks', 'etf')
    base = 'https://api.nasdaq.com/api/quote/' + quote(ticker, safe='') + '/historical?'
    headers = {**_BROWSER_HEADERS, 'Accept-Language': 'en-US,en;q=0.9',
               'Referer': 'https://www.nasdaq.com/'}
    for asset_class in asset_classes:
        url = base + urlencode(dict(assetclass=asset_class, limit=300,
                                    fromdate=(today - timedelta(days=370)).isoformat(),
                                    todate=today.isoformat()))
        try:
            reply = request(url, headers=headers, timeout=timeout, attempts=1, max_bytes=750_000)
        except NetworkError as exc:
            if exc.status not in (400, 404):
                raise
            continue
        data = reply.get('data') if isinstance(reply, dict) else None
        if not isinstance(data, dict) or data.get('symbol', ticker) != ticker:
            continue
        table = data.get('tradesTable')
        rows = table.get('rows') if isinstance(table, dict) else None
        if isinstance(rows, list) and rows:
            return _series(((row.get('date'), row.get('close'), row.get('volume'))
                            for row in rows if isinstance(row, dict)), '%m/%d/%Y', today)
    raise ValueError('종목이 일치하는 Nasdaq 가격 이력이 없습니다.')


def fetch_naver_us(symbol, market, timeout):
    """Read the overseas daily chart using Naver's listing-specific code."""
    ticker = re.sub(r'[.-]([A-Z])$', lambda match: match[1].lower(), symbol)
    # Some US ETFs use .K or a bare ticker even when the broker reports NASDAQ.
    if market == 'NASDAQ':
        candidates = (ticker + '.O', ticker, ticker + '.K')
    else:
        candidates = (ticker, ticker + '.K', ticker + '.O')
    now = datetime.now(ZoneInfo('America/New_York'))
    through = now.date() - timedelta(days=int(now.hour < 16))
    start = through - timedelta(days=370)
    recent_session = (through - timedelta(days=7)).isoformat()
    query = urlencode(dict(startDateTime=f'{start:%Y%m%d}0000', endDateTime=f'{through:%Y%m%d}2359'))
    headers = {**_BROWSER_HEADERS, 'Referer': 'https://m.stock.naver.com/'}
    for code in candidates:
        url = 'https://api.stock.naver.com/chart/foreign/item/' + quote(code, safe='') + '/day?' + query
        try:
            rows = request(url, headers=headers, timeout=timeout, attempts=1, max_bytes=750_000)
        except NetworkError as exc:
            if exc.status in (400, 404):
                continue
            raise
        if not isinstance(rows, list) or not rows:
            continue
        try:
            series = _series(((row.get('localDate'), row.get('closePrice'), row.get('accumulatedTradingVolume'))
                              for row in rows if isinstance(row, dict)), '%Y%m%d', through)
        except ValueError:
            continue
        if series['dates'][-1] >= recent_session:
            return series
    raise ValueError('네이버 해외 일봉에 해당 종목의 유효한 종가가 없습니다.')


def alternate_sources(symbol, yahoo_symbol):
    # Match the same listing. A custom Yahoo override for another listing
    # cannot be used to select data by the original portfolio ticker.
    if re.fullmatch(r'[0-9]{6}', symbol) and yahoo_symbol in (symbol + '.KS', symbol + '.KQ'):
        return (NAVER_KR,)
    if re.fullmatch(r'[A-Z]{1,6}(?:[.-][A-Z])?', symbol) and yahoo_symbol == symbol.replace('.', '-'):
        return (NAVER_US, NASDAQ)
    return ()


def fetch_alternate(provider, symbol, yahoo_symbol, market, asset_type, timeout):
    if provider == NAVER_KR:
        return fetch_naver(yahoo_symbol, timeout)
    if provider == NAVER_US:
        return fetch_naver_us(symbol, market, timeout)
    return fetch_nasdaq(yahoo_symbol, asset_type, timeout)
