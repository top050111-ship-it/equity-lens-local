# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dated, source-linked inputs for issuer valuation and downside review."""
from __future__ import annotations

import re
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from broker import yahoo_symbol
from common import decimal, evidence, stamp
from evidence_grounding import source_json
from market_sessions import NEW_YORK, SEOUL

_PRICE_PROVIDERS = {
    'Yahoo Finance', '네이버페이 증권', '네이버페이 증권(미국)', 'Nasdaq', 'Toss Securities · 관측 시각 기준',
}


def _latest_price(position, sources, cutoff):
    try:
        ticker = yahoo_symbol(position)
    except ValueError:
        return None
    candidates = []
    for source in sources:
        if source.get('kind') != 'quote' or source.get('provider') not in _PRICE_PROVIDERS:
            continue
        observed = stamp(source.get('observed_at'))
        if not observed or not cutoff - timedelta(days=7) <= observed <= cutoff:
            continue
        if source.get('completed_close') is True:
            if source.get('fresh') is not True and source.get('valuation_reference') is not True:
                continue
        elif (source.get('fresh') is False or source.get('quality') != '최근 관측'
              or cutoff - observed > timedelta(minutes=15)):
            continue
        data = source_json(source)
        if data.get('listing_symbol') != ticker or data.get('currency') != position['currency']:
            continue
        try:
            price = decimal(data.get('regularMarketPrice'))
        except ValueError:
            continue
        if price > 0:
            candidates.append((observed, price, source))
    if not candidates:
        return None
    latest = max(item[0] for item in candidates)
    at_latest = [item for item in candidates if item[0] == latest]
    return at_latest[0] if len({item[1] for item in at_latest}) == 1 else None


def _annual_eps(dossier, sources, currency, price_day):
    candidates = []
    for row in dossier.get('records', []):
        provider = row.get('provider')
        if (row.get('metric') != 'basic_eps' or row.get('basis') != 'annual' or row.get('unit') != currency + '/shares'
                or provider not in ('SEC', 'DART')
                or row.get('scope') not in ('CFS', 'consolidated') or row.get('registration_statement')
                or (provider == 'SEC' and row.get('form') not in ('10-K', '10-K/A'))):
            continue
        source = sources.get(row.get('evidence_id'))
        if (not source or source.get('kind') != 'financial' or source.get('primary') is not True
                or source.get('provider') != provider):
            continue
        try:
            end, filed = date.fromisoformat(row['end']), date.fromisoformat(row['filed'])
            amount = decimal(row['value'])
        except (KeyError, ValueError, TypeError):
            continue
        # Filing dates do not prove intraday availability on the quote date.
        if price_day - timedelta(days=550) <= end <= filed < price_day:
            candidates.append((end, filed, amount, row, source))
    if not candidates:
        return None
    newest = max(item[:2] for item in candidates)
    current = [item for item in candidates if item[:2] == newest]
    return current[0] if len({item[2] for item in current}) == 1 else None


def _valuation(position, dossier, sources, cutoff):
    result = {'text': '', 'evidence_ids': []}
    if dossier.get('asset_type') == 'fund':
        result['text'] = 'ETF 가격과 순자산가치의 괴리율은 동일 거래일의 주당 NAV와 시장 가격이 필요합니다.'
        return result, None
    if dossier.get('eps_listing_confirmed') is not True:
        result['text'] = '공시 주당이익과 보유 상장 종목의 주식 종류 일치 여부를 확인하지 못했습니다.'
        return result, None
    latest = _latest_price(position, sources.values(), cutoff)
    if latest is None:
        result['text'] = '종목·통화·관측 시각이 확인된 시장 가격이 필요합니다.'
        return result, None
    observed, price, quote = latest
    zone = SEOUL if position['market'] in ('KOSPI', 'KOSDAQ') else NEW_YORK
    price_day = observed.astimezone(ZoneInfo(zone)).date()
    eps = _annual_eps(dossier, sources, position['currency'], price_day)
    if eps is None:
        result['text'] = '가격 관측일 전에 공시된 같은 통화의 최근 연결 연간 기본주당이익을 확인하지 못했습니다.'
        return result, None
    end, filed, amount, row, filing = eps
    if amount <= 0:
        result['text'] = f'{end} 연간 기본주당이익 {amount} {row["unit"]} · 주당이익이 양수일 때 PER를 산출합니다.'
        result['evidence_ids'] = [filing['id']]
        return result, None
    try:
        multiple = (price / amount).quantize(decimal('0.01'))
    except ArithmeticError:
        result['text'] = '시장 가격과 주당이익의 단위를 재확인해야 합니다.'
        return result, None
    label = '보고 연간 기본 EPS 기준 PER 참고치'
    inputs = [quote['id'], filing['id']]
    data = dict(name='reported_annual_pe', label=label, value=str(multiple), unit='배',
                start=row['start'], end=str(end), basis='annual', scope=row['scope'],
                formula='관측 시장 가격 / 보고 연간 기본주당이익',
                inputs=[{'metric': 'market_price', 'value': str(price), 'unit': position['currency'],
                         'observed_at': observed.isoformat(), 'evidence_id': quote['id']},
                        {'metric': 'basic_eps', 'value': str(amount), 'unit': row['unit'],
                         'start': row['start'], 'end': str(end), 'filed': str(filed), 'evidence_id': filing['id']}])
    source = evidence('EQUITY LENS · Decimal 계산', f"{position['symbol']} {label}", filing['url'],
                      data, observed.isoformat(), kind='calculation', structured=True,
                      symbols=[position['symbol']], primary=False, period_end=str(end),
                      input_evidence_ids=inputs, content_scope='공시 기본 EPS와 관측 시장 가격을 코드로 계산한 단순 배수')
    result['text'] = (f'{label} {multiple}배 · 가격 {price} {position["currency"]} ({price_day}) · '
                      f'EPS {amount} {row["unit"]} ({end} 결산). 주식분할 등 결산 후 주당 기준 변경을 확인해야 합니다.')
    result['evidence_ids'] = [source['id'], *inputs]
    return result, source


def risk_excerpt(source):
    return (source.get('primary') is True and source.get('kind') in ('filing_excerpt', 'fund_document')
            and re.search(r' · (?:fund_)?risk · 문자 \d+$', source.get('title', '')) is not None)


def _risk(dossier, sources):
    excerpts = sorted((source for source in sources.values() if risk_excerpt(source)),
                      key=lambda source: source.get('observed_at') or '', reverse=True)
    texts, ids = [], []
    if excerpts:
        texts.append('공식 공시의 위험요인 발췌를 확인했습니다.')
        ids.append(excerpts[0]['id'])
    if dossier.get('asset_type') != 'fund':
        for name, label in (('current_ratio', '유동비율'), ('fcf_ppe_proxy', '영업CF−유형자산 취득 참고치')):
            candidates = [row for row in dossier.get('metrics', []) if row.get('name') == name
                          and row.get('evidence_id') in sources and row.get('scope') in ('CFS', 'consolidated')]
            if not candidates:
                continue
            row = max(candidates, key=lambda item: (item['end'], item['start']))
            texts.append(f'{label} {row["value"]} {row["unit"]} ({row["start"] or "시점"}~{row["end"]})')
            ids.append(row['evidence_id'])
    return {'text': ' · '.join(texts) or '종목별 위험요인 또는 유동성과 현금흐름을 판단할 공식 근거가 부족합니다.',
            'evidence_ids': ids}


def add_issuer_inputs(positions, portfolio, report_at):
    """Attach inputs to stock dossiers without changing the collected bundles."""
    cutoff = stamp(report_at)
    if cutoff is None:
        return portfolio
    sources = {source['id']: source for source in portfolio['sources']}
    dossiers = dict(portfolio.get('dossiers') or {})
    added = []
    for position in positions:
        symbol = position['symbol']
        dossier = dossiers.get(symbol)
        if dossier is None:
            continue
        scoped = {key: source for key, source in sources.items() if symbol in source.get('symbols', [])}
        valuation, calculation = _valuation(position, dossier, scoped, cutoff)
        inputs = {'valuation': valuation, 'risk': _risk(dossier, scoped)}
        updated = {**dossier, 'issuer_inputs': inputs}
        if calculation:
            added.append(calculation)
            updated['source_ids'] = list(dict.fromkeys([*dossier.get('source_ids', []), calculation['id']]))
        dossiers[symbol] = updated
    return {**portfolio, 'dossiers': dossiers, 'sources': [*portfolio['sources'], *added]}
