# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Toss Securities REST 1.2.17 / WebSocket 1.2.2, checked 2026-09-16.
Only explicitly listed read operations are exposed; no order API exists here.
"""
from __future__ import annotations
import asyncio
import copy
import json
import os
import random
import threading
import time
from decimal import Decimal
from common import request, NetworkError, now, decimal, stamp, age_seconds, freshness
from market_sessions import completed_close_is_current

BASE = 'https://openapi.tossinvest.com'
READ_PATHS = {'/api/v1/accounts', '/api/v1/holdings', '/api/v1/stocks',
              '/api/v1/prices', '/api/v1/exchange-rate'}


class Toss:
    def __init__(self):
        self.client_id = os.environ.get('TOSS_CLIENT_ID', '')
        self.secret = os.environ.get('TOSS_CLIENT_SECRET', '')
        if not self.client_id or not self.secret:
            raise ValueError('TOSS_CLIENT_ID / TOSS_CLIENT_SECRET 설정이 필요합니다.')
        self.account = os.environ.get('TOSS_ACCOUNT_SEQ', '')
        self._token = ''
        self._expires = 0
        self._lock = threading.RLock()
        self._last_request = 0

    def token(self, renew=False):
        with self._lock:
            if renew or time.monotonic() >= self._expires - 60:
                body = request(BASE + '/oauth2/token', form=True, body={
                    'grant_type': 'client_credentials', 'client_id': self.client_id,
                    'client_secret': self.secret})
                if not isinstance(body, dict) or not body.get('access_token'):
                    raise ValueError('토큰 응답이 올바르지 않습니다.')
                self._token = body['access_token']
                self._expires = time.monotonic() + int(body['expires_in'])
            return self._token

    def get(self, path, params=None, account=False):
        from urllib.parse import urlencode
        if path not in READ_PATHS:
            raise ValueError('Unsupported read operation')
        with self._lock:
            for attempt in range(2):
                token = self.token()
                time.sleep(max(0, .4 - (time.monotonic() - self._last_request)))
                headers = {'Authorization': 'Bearer ' + token}
                if account:
                    headers['X-Tossinvest-Account'] = str(self.account)
                try:
                    body = request(BASE + path + ('?' + urlencode(params) if params else ''), headers=headers)
                    if not isinstance(body, dict) or 'result' not in body:
                        raise ValueError('API 응답에 result가 없습니다.')
                    return body['result']
                except NetworkError as exc:
                    if exc.status == 401 and attempt == 0:
                        self.token(renew=True)
                    else:
                        raise
                finally:
                    self._last_request = time.monotonic()

    def snapshot(self):
        if not self.account:
            account_result = self.get('/api/v1/accounts')
            if not isinstance(account_result, list):
                raise ValueError('계좌 응답이 올바르지 않습니다.')
            accounts = [x for x in account_result if x['accountType'] == 'BROKERAGE']
            if len(accounts) != 1:
                raise ValueError('복수 계좌 또는 중개 계좌 없음: TOSS_ACCOUNT_SEQ를 직접 지정하세요.')
            self.account = str(accounts[0]['accountSeq'])
        holdings = self.get('/api/v1/holdings', account=True)
        if not isinstance(holdings, dict) or not isinstance(holdings.get('items'), list):
            raise ValueError('보유 종목 응답이 올바르지 않습니다.')
        if not holdings['items']:
            return dict(as_of=now(), positions=[], fx=None, broker_equity_value_krw='0',
                        scope='국내·미국 보유 주식만; 현금·채권·옵션 제외')
        symbols = [x['symbol'] for x in holdings['items']]
        meta, prices = {}, {}
        for start in range(0, len(symbols), 100):
            params = {'symbols': ','.join(symbols[start:start + 100])}
            stock_items = self.get('/api/v1/stocks', params)
            price_items = self.get('/api/v1/prices', params)
            if not isinstance(stock_items, list) or not isinstance(price_items, list):
                raise ValueError('주식 정보 응답이 올바르지 않습니다.')
            meta.update({x['symbol']: x for x in stock_items})
            prices.update({x['symbol']: x for x in price_items})
        fx = None
        if any(x['currency'] == 'USD' for x in holdings['items']):
            fx = self.get('/api/v1/exchange-rate', {'baseCurrency': 'USD', 'quoteCurrency': 'KRW'})
            if isinstance(fx, dict):
                fx = {**fx, 'source': 'Toss REST USD/KRW'}
        rows = []
        for item in holdings['items']:
            symbol = item['symbol']
            m, p = meta.get(symbol, {}), prices.get(symbol, {})
            rows.append(dict(symbol=symbol, name=item['name'], market=m.get('market', 'UNKNOWN'),
                             currency=item['currency'], quantity=item['quantity'],
                             average_price=item['averagePurchasePrice'],
                             price=p['lastPrice'] if p.get('lastPrice') is not None else item['lastPrice'],
                             price_at=p.get('timestamp'), price_source='Toss REST',
                             broker_value=item['marketValue']['amount']))
        # Account identifiers and credentials never enter the persisted snapshot.
        return dict(as_of=now(), positions=rows, fx=fx,
                    broker_equity_value_krw=holdings['marketValue']['amount']['krw'],
                    scope='국내·미국 보유 주식만; 현금·채권·옵션 제외')


def yahoo_symbol(position, overrides=None):
    symbol = position['symbol']
    if overrides and symbol in overrides:
        return overrides[symbol]
    market = position['market']
    if market == 'KOSPI':
        return symbol + '.KS'
    if market == 'KOSDAQ':
        return symbol + '.KQ'
    if market in ('NYSE', 'NASDAQ', 'AMEX'):
        return symbol.replace('.', '-')
    raise ValueError('Yahoo symbol mapping required')


MARKET_QUOTE_SOURCES = frozenset(('Toss REST', 'Toss WebSocket', 'Yahoo Finance',
                                  '네이버페이 증권', '네이버페이 증권(미국)'))
MARKET_FX_SOURCES = frozenset(('Toss REST USD/KRW', 'Yahoo Finance USD/KRW; 매매 체결환율 아님'))


def verified_market_quote(position):
    source = str(position.get('price_source') or '').removesuffix(' · 저장 수량 기준')
    at = stamp(position.get('price_at'))
    age = age_seconds(position.get('price_at'))
    return (source in MARKET_QUOTE_SOURCES
            and position.get('price_refresh_status') not in ('failed', 'completed_close')
            and position.get('price_quality') not in ('수량·가격 미확인',)
            and at is not None and age is not None and 0 <= age <= 900
            and decimal(position.get('price')) > 0)


def verified_market_fx(fx, refresh_status=None):
    if not isinstance(fx, dict) or refresh_status == 'failed':
        return False
    start, end, current = stamp(fx.get('validFrom')), stamp(fx.get('validUntil')), stamp(now())
    try:
        return (fx.get('source') in MARKET_FX_SOURCES and decimal(fx.get('midRate')) > 0
                and start is not None and end is not None and start <= current <= end)
    except ValueError:
        return False


def _fresh_completed_close(session_date, zone, fetched_at, prompt=True):
    """Re-judge a stored completed close at valuation time.

    A close that was current when collected stops being current once
    a newer session completes, so the stored session date, zone and
    collection time are re-evaluated instead of trusting a stored
    boolean. Legacy rows without those fields are never fresh.
    """
    fetched = stamp(fetched_at)
    if not session_date or not zone or fetched is None:
        return False
    return completed_close_is_current(
        session_date, zone, fetched.timestamp(), time.time(),
        prompt_publication=bool(prompt))


def fresh_completed_close_position(position):
    return (position.get('price_refresh_status') == 'completed_close'
            and _fresh_completed_close(
                position.get('price_session_date'),
                position.get('price_session_zone'),
                position.get('price_close_fetched_at')))


def fresh_completed_close_fx(fx, refresh_status=None):
    return (isinstance(fx, dict) and refresh_status == 'completed_close'
            and _fresh_completed_close(
                fx.get('session_date'), fx.get('session_zone'),
                fx.get('close_fetched_at'),
                fx.get('prompt_publication', True)))


def value_snapshot(snapshot):
    result = copy.deepcopy(snapshot)
    if not stamp(result.get('as_of')):raise ValueError('invalid holdings timestamp')
    rows=result.get('positions')
    if not isinstance(rows,list) or any(not isinstance(p,dict) for p in rows):raise ValueError('invalid positions')
    symbols=[p.get('symbol') for p in rows]
    if any(not isinstance(s,str) or not s for s in symbols) or len(set(symbols))!=len(symbols):
        raise ValueError('duplicate or missing position symbol')
    warnings = list(result.get('snapshot_warnings', []))
    total = Decimal(0)
    fx = result.get('fx')
    usdkrw = decimal(fx['midRate']) if fx else None
    if usdkrw is not None and usdkrw <= 0:
        raise ValueError('invalid FX rate')
    fx_fresh_close = fresh_completed_close_fx(fx, result.get('fx_refresh_status'))
    if fx:
        if fx_fresh_close:
            warnings.append(f"USD/KRW {fx['session_date']} 완료 기준환율 기준 환산 ({fx.get('source')})")
        elif not verified_market_fx(fx, result.get('fx_refresh_status')):
            warnings.append('환율 갱신 실패·수기 입력·출처 또는 유효기간 미확인; 원화 환산은 참고치입니다.')
    fx_reference = any(p.get('currency') == 'USD' for p in rows) and not verified_market_fx(
        fx, result.get('fx_refresh_status'))
    for p in result['positions']:
        qty, price = decimal(p['quantity']), decimal(p['price'])
        if qty < 0 or price < 0:
            raise ValueError('negative long-only position')
        age_quality = freshness(p.get('price_at'))
        source = str(p.get('price_source') or '')
        if source == '사용자 입력':
            quality = '수기 입력 가격 · 시장 시세 미검증'
        elif p.get('price_refresh_status') == 'completed_close' or '완료 일봉 종가 참고치' in source:
            quality = '완료 일봉 종가 참고치'
        elif p.get('price_refresh_status') == 'failed':
            quality = '시세 갱신 실패 · 저장 가격 참고치'
        elif source.removesuffix(' · 저장 수량 기준') not in MARKET_QUOTE_SOURCES:
            quality = '가상 시세' if source == '가상' else '시장 시세 출처 미검증'
        elif price <= 0:
            quality = '유효한 시세 미확인'
        elif stamp(p.get('price_at')) and stamp(p['price_at']) > stamp(now()):
            quality = '미래 시각 오류'
        else:
            quality = age_quality
        if p.get('price_refresh_status') == 'failed' and source == '사용자 입력':
            quality += ' · 갱신 실패'
        p['price_quality'] = quality
        if fresh_completed_close_position(p):
            warnings.append(f"{p['symbol']}: {p['price_session_date']} 완료 일봉 종가 기준 평가 ({source.removesuffix(' · 저장 수량 기준')})")
        elif p['price_quality'] != '최근 관측':
            warnings.append(f"{p['symbol']}: {p['price_quality']}")
        rate = Decimal(1) if p['currency'] == 'KRW' else usdkrw if p['currency'] == 'USD' else None
        if rate is None:
            raise ValueError('missing/unsupported FX: cannot calculate complete equity weights')
        value = qty * price * rate
        p['value_krw'] = str(value)
        total += value
    for p in result['positions']:
        p['weight_pct'] = float(decimal(p['value_krw']) / total * 100) if total > 0 else 0
    result['valuation_status'] = ('recent_market_quotes' if rows and not fx_reference
                                  and all(verified_market_quote(p) for p in rows)
                                  else 'reference_only')
    if result['valuation_status'] == 'reference_only' and rows:
        # A valuation built only from verified quotes and current
        # completed closes/references is disclosed as such; it is
        # not a collection gap. Anything else keeps the reference
        # warning that diagnostics classifies as partial.
        covered = all(verified_market_quote(p)
                      or fresh_completed_close_position(p) for p in rows)
        fx_covered = (not any(p['currency'] == 'USD' for p in rows)
                      or verified_market_fx(fx, result.get('fx_refresh_status'))
                      or fx_fresh_close)
        if covered and fx_covered:
            warnings.append('표시 평가금액은 완료 일봉 종가·기준환율로 계산했습니다 (실시간 시세 아님).')
        else:
            warnings.append('표시 평가금액은 최신 시장 시세·환율을 모두 검증한 금액이 아닌 참고치입니다.')
    result['calculated_equity_value_krw'] = str(total)
    result['warnings'] = list(dict.fromkeys(warnings))
    result['valuation_at'] = now()
    return result


def analysis_positions(snapshot):
    # Allowlist, not a denylist: never forward monetary amounts, quantities or cost basis.
    return [{k: p[k] for k in ('symbol', 'name', 'market', 'currency', 'weight_pct', 'price_quality')}
            for p in snapshot['positions']]


class LiveQuotes:
    def __init__(self, broker):
        self.broker = broker
        self._lock = threading.Lock()
        self.targets, self.prices = {}, {}
        self.status = '대기'
        self.stop = threading.Event()
        self.thread = None

    def update_targets(self, snapshot):
        with self._lock:
            self.targets = {p['symbol']: ('kr' if p['currency'] == 'KRW' else 'us')
                            for p in snapshot['positions']}

    def overlay(self, snapshot):
        result = copy.deepcopy(snapshot)
        with self._lock:
            prices, status = copy.deepcopy(self.prices), self.status
        for p in result['positions']:
            tick = prices.get(p['symbol'])
            tick_time = stamp(tick['timestamp']) if tick else None
            rest_time = stamp(p.get('price_at'))
            if tick and tick_time and (age_seconds(tick['timestamp']) or 0) >= -300 and (not rest_time or tick_time >= rest_time):
                p.update(price=tick['price'], price_at=tick['timestamp'], price_source='Toss WebSocket',
                         price_refresh_status='quote')
        result['stream_status'] = status
        return result

    def start(self):
        # Fail early if the optional dependency isn't installed.
        from websockets.asyncio.client import connect  # noqa: F401
        self.thread = threading.Thread(target=lambda: asyncio.run(self._run()), daemon=True)
        self.thread.start()

    async def _run(self):
        from websockets.asyncio.client import connect
        delay = 1
        rejected = set()  # Persist invalid subscription targets across reconnects.
        while not self.stop.is_set():
            try:
                token = await asyncio.to_thread(self.broker.token)
                async with connect('wss://openapi-ws.tossinvest.com/ws/v1',
                                   additional_headers={'Authorization': 'Bearer ' + token},
                                   ping_interval=30, ping_timeout=30, open_timeout=20) as ws:
                    sent, ping_at, declared_at = None, time.monotonic(), 0
                    while not self.stop.is_set():
                        with self._lock:
                            targets = dict(self.targets)
                        if len(targets) > 100:
                            raise ValueError('WS supports at most 100 symbols in this prototype')
                        if targets != sent and time.monotonic() - declared_at > 1:
                            declaration = [{'type': 'trade:' + market,
                                            'codes': [s for s, m in targets.items()
                                                      if m == market and f'trade:{m}:{s}' not in rejected]}
                                           for market in ('kr', 'us')]
                            await ws.send(json.dumps([d for d in declaration if d['codes']]))
                            sent, declared_at = targets, time.monotonic()
                        if time.monotonic() - ping_at >= 60:
                            await ws.send('PING')
                            ping_at = time.monotonic()
                        try:
                            frame=await asyncio.wait_for(ws.recv(),timeout=2)
                        except asyncio.TimeoutError:
                            continue
                        if frame in ('PING',b'PING'):
                            await ws.send('PONG')
                            continue
                        if frame in ('PONG',b'PONG'):continue
                        try:message=json.loads(frame)
                        except (ValueError,TypeError):continue
                        if not isinstance(message,dict):continue
                        if message.get('type') == 'subscriptions':
                            denied=message.get('rejected')
                            denied=denied if isinstance(denied,list) else []
                            rejected.update(x['target'] for x in denied if isinstance(x,dict) and isinstance(x.get('target'),str))
                            delay = 1
                            with self._lock:
                                self.status = f"연결됨; 거부된 구독 {len(rejected)}건"
                        elif message.get('type') == 'error':
                            raise NetworkError()
                        elif message.get('type') == 'message' and isinstance(message.get('topic'),str) and message['topic'].startswith('trade:'):
                            parts=message['topic'].split(':',2)
                            if len(parts)!=3:continue
                            _, market, symbol = parts
                            tick = message.get('data')
                            if not isinstance(tick,dict):continue
                            if targets.get(symbol) != market or not stamp(tick.get('timestamp')):
                                continue
                            expected_currency = 'KRW' if market == 'kr' else 'USD'
                            try:valid_price=decimal(tick.get('price'))>0
                            except ValueError:valid_price=False
                            if tick.get('currency') != expected_currency or not valid_price:
                                continue
                            if (age_seconds(tick['timestamp']) or 0) < -300:
                                continue
                            with self._lock:
                                old = self.prices.get(symbol)
                                tick_stamp = stamp(tick['timestamp'])
                                old_stamp = stamp(old['timestamp']) if old else None
                                if (not old or
                                        (tick_stamp is not None and
                                         (old_stamp is None or tick_stamp >= old_stamp))):
                                    self.prices[symbol] = tick
            except Exception as exc:
                # Exception strings may contain headers; expose only class and status.
                status_code = getattr(getattr(exc, 'response', None), 'status_code', None)
                if status_code == 401:
                    try:
                        await asyncio.to_thread(self.broker.token, True)
                    except Exception:
                        pass
                with self._lock:
                    self.status = '연결 끊김; 재시도 중 (' + type(exc).__name__ + ')'
                await asyncio.sleep(min(delay, 30) + random.random())
                delay = min(delay * 2, 30)

