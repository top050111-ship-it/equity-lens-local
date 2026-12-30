# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Report-only diagnostics. Never pass the snapshot or these results to a model."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from common import decimal, stamp
from broker import MARKET_FX_SOURCES

ONE = Decimal(1)
HUNDRED = Decimal(100)


class Unavailable(ValueError):
    """A user-facing reason for withholding diagnostics."""


def _positions(snapshot, report_at):
    """Require a complete equity denominator, including holdings without a dossier."""
    positions = snapshot.get('positions') or []
    if not positions:
        raise Unavailable('보유 종목이 없습니다.')
    for field in ('as_of', 'valuation_at'):
        at = stamp(snapshot.get(field))
        if (field == 'as_of' or field in snapshot) and (not at or at > report_at):
            raise Unavailable('보고서 작성 시점의 보유·평가 기준일을 확인할 수 없습니다.')
    if snapshot.get('basis', 'priced') not in ('weight', 'value', 'priced'):
        raise Unavailable('입력 기준을 확인할 수 없습니다.')
    weight_only = snapshot.get('basis') == 'weight'
    total = HUNDRED if weight_only else decimal(snapshot.get('calculated_equity_value_krw'))
    if total <= 0:
        raise Unavailable('양의 주식 평가액을 확인할 수 없습니다.')
    rows = []
    seen = set()
    for position in positions:
        if not isinstance(position, dict):
            raise Unavailable('보유 내역을 확인할 수 없습니다.')
        symbol = position.get('symbol')
        if not symbol or symbol in seen or position.get('currency') not in ('KRW', 'USD'):
            raise Unavailable('중복 종목 또는 종목·통화 정보 오류가 있습니다.')
        market = position.get('market')
        if ((market in ('KOSPI', 'KOSDAQ') and position['currency'] != 'KRW')
                or (market in ('NASDAQ', 'NYSE', 'AMEX') and position['currency'] != 'USD')):
            raise Unavailable('상장 시장과 거래 통화가 일치하지 않습니다.')
        seen.add(symbol)
        value = decimal(position.get('weight_pct' if weight_only else 'value_krw'))
        if value == 0 and decimal(position.get('quantity')) == 0:
            continue
        kind = str(position.get('asset_type') or 'auto').lower()
        if value <= 0 or kind not in {'auto', 'company', 'fund', 'equity', 'stock', 'etf'}:
            raise Unavailable('평가 누락 또는 주식·ETF 이외의 자산이 있습니다.')
        if snapshot.get('basis', 'priced') == 'priced':
            if any(decimal(position[key]) <= 0 for key in ('quantity', 'price') if key in position):
                raise Unavailable('보유 수량 또는 시세가 유효하지 않습니다.')
            if 'quantity' in position and 'price' in position:
                rate = decimal((snapshot.get('fx') or {}).get('midRate')) if position['currency'] == 'USD' else ONE
                if decimal(position['quantity']) * decimal(position['price']) * rate != value:
                    raise Unavailable('수량·시세·환율로 계산한 금액과 종목 평가액이 일치하지 않습니다.')
        price_at = stamp(position.get('price_at'))
        if price_at and price_at > report_at:
            raise Unavailable('보고서 작성 이후의 시세가 포함되어 있습니다.')
        if not weight_only and position.get('weight_pct') is not None:
            if abs(value / total * HUNDRED - decimal(position['weight_pct'])) > Decimal('0.000001'):
                raise Unavailable('종목별 비중과 원화 평가액이 일치하지 않습니다.')
        rows.append((position, value))
    # Hosted weight inputs are validated as decimals, then stored as floats.
    tolerance = Decimal('1e-10') if weight_only else Decimal()
    if abs(sum(v for _, v in rows) - total) > tolerance:
        raise Unavailable('종목별 합계가 전체 주식 평가 기준과 일치하지 않습니다.')
    return [(p, v / total) for p, v in sorted(rows, key=lambda pair: (-pair[1], pair[0]['symbol']))]


def _monitor(company, source_ids):
    """Prefer a reviewed downside check, otherwise the first sourced monitor."""
    if company.get('status') != 'ok':
        return None
    for item in sorted(company.get('insights', []), key=lambda row: row.get('topic') != 'risk'):
        ids = item.get('evidence_ids')
        if item.get('monitor') and ids and set(ids) <= source_ids:
            return {'text': item['monitor'], 'evidence_ids': ids}
    return None


def _review(result, snapshot):
    deep = result['research_v2']
    if deep.get('replay', {}).get('full_portfolio') is False:
        raise Unavailable('선택 종목만 재분석한 보고서에는 전체 포트폴리오 지표를 표시하지 않습니다.')
    report_at = stamp(result.get('created_at'))
    if not report_at:
        raise Unavailable('보고서 작성 시각을 확인할 수 없습니다.')
    rows = _positions(snapshot, report_at)
    basis = snapshot.get('basis') or 'priced'
    notes = []
    if basis == 'weight':
        notes.append('직접 입력한 비중 기준입니다. 원화 평가액과 시세는 검증하지 않았습니다.')
    elif basis == 'value':
        notes.append('직접 입력한 원화 평가액 기준입니다. 시세·환율을 별도로 검증하지 않았습니다.')
    if snapshot.get('total_portfolio_value_krw') is not None:
        notes.append('별도 총자산 금액은 분모에서 제외했습니다.')
    if deep.get('link_repair') or deep.get('replay'):
        notes.append('저장한 근거를 재사용했습니다. 아래 비중은 이번에 불러온 보유 내역 기준입니다.')
    usd = sum((w for p, w in rows if p['currency'] == 'USD'), Decimal())
    if usd and basis == 'priced':
        fx = snapshot.get('fx') or {}
        if fx and decimal(fx.get('midRate')) <= 0:
            raise Unavailable('환율을 확인할 수 없습니다.')
        fx_at = stamp(fx.get('validFrom'))
        expires = stamp(fx.get('validUntil'))
        if fx_at and fx_at > report_at:
            raise Unavailable('보고서 작성 이후의 환율이 포함되어 있습니다.')
        if (fx.get('source') not in MARKET_FX_SOURCES or snapshot.get('fx_refresh_status') == 'failed'
                or not fx_at or not expires or expires < report_at):
            notes.append('환율 관측 시각·유효기간 미확인 또는 만료로 원화 비중은 참고치입니다.')

    companies = {c['symbol']: c for c in deep.get('companies', [])}
    sources = {s['id'] for s in result.get('sources', [])}
    technical = result.get('technical_analysis') or {}
    if isinstance(technical, list):
        technical = {t['symbol']: t for t in technical if t.get('symbol')}
    weights = defaultdict(Decimal)
    topics = defaultdict(lambda: defaultdict(Decimal))
    holdings = []
    for p, w in rows:
        symbol = p['symbol']
        company = companies.get(symbol, {})
        verified = company.get('status') == 'ok' and bool(company.get('insights'))
        linked = company.get('macro_status') == 'ok' and bool(company.get('macro_links'))
        indicators = technical.get(symbol) or {}
        has_technical = indicators.get('status') in ('ok', 'completed')
        for key, present in [('issuer', verified), ('macro_link', linked),
                             ('both', verified and linked), ('technical', has_technical)]:
            if present:
                weights[key] += w
        if basis == 'priced':
            observed = stamp(p.get('price_at'))
            if not observed or (report_at - observed).total_seconds() > 900:
                weights['old_quote'] += w
        checklist = company.get('coverage') or []
        # Count each topic once per holding, conservatively retaining conflicting gaps.
        for label in {row['label'] for row in checklist}:
            topics[label]['eligible'] += w
            if any(row['status'] != '검토 통과' for row in checklist if row['label'] == label):
                topics[label]['gap'] += w
        if not checklist:
            weights['unknown_topics'] += w
        holdings.append({
            'symbol': symbol, 'currency': p['currency'], 'weight_pct': float(w * HUNDRED),
            'issuer': verified, 'macro_link': linked, 'technical': has_technical,
            'isolated_loss_pct': float(-10 * w),
            'monitor': _monitor(company, sources),
        })
    if weights['old_quote']:
        notes.append(f"시세가 작성 시각보다 15분 넘게 오래됐거나 시각이 없는 비중 {weights['old_quote']:.2%} "
                     '(휴장·수기 입력 포함).')
    if weights['unknown_topics']:
        notes.append(f"검토 목록이 없는 {weights['unknown_topics']:.2%}는 주제별 집계에서 제외했습니다.")
    if result.get('preliminary'):
        notes.append('기술적 분석은 진행 중입니다.')
    concentration = sum(w * w for _, w in rows)
    return {
        'status': 'ok', 'basis': basis, 'as_of': stamp(snapshot['as_of']).isoformat(),
        'holdings': holdings, 'notes': notes, 'usd_pct': float(usd * HUNDRED),
        'top_three_pct': float(sum(w for _, w in rows[:3]) * HUNDRED),
        'hhi': float(concentration), 'effective_holdings': float(ONE / concentration),
        'coverage_pct': {key: float(weights[key] * HUNDRED)
                         for key in ('issuer', 'macro_link', 'both', 'technical')},
        'topic_gaps': sorted([
            {'label': label, 'eligible_pct': float(t['eligible'] * HUNDRED), 'gap_pct': float(t['gap'] * HUNDRED)}
            for label, t in topics.items() if t['gap']
        ], key=lambda row: (-row['gap_pct'], row['label'])),
        'usd_shocks': [
            {'price_pct': price, 'fx_pct': fx,
             'portfolio_pct': float(usd * (price + fx + Decimal(price * fx) / HUNDRED))}
            for price, fx in ((0, -5), (0, 5), (-10, -5), (-10, 5))
        ] if usd else [],
    }


def portfolio_review(result, snapshot):
    """Unavailable diagnostics must never block a partial or legacy report."""
    try:
        return _review(result, snapshot)
    except Unavailable as exc:
        return {'status': 'unavailable', 'reason': str(exc)}
    except (ValueError, ArithmeticError, KeyError, TypeError):
        return {'status': 'unavailable', 'reason': '비중 또는 평가액을 확인할 수 없습니다.'}


def attach_portfolio_review(result, snapshot):
    deep = result.get('research_v2')
    if deep is not None:
        deep['portfolio_review'] = portfolio_review(result, snapshot)
