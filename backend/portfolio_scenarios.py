# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Monthly buy-and-hold paths and return distributions for a valued snapshot."""
from __future__ import annotations

import math
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta, timezone
from decimal import Decimal
from random import Random
from statistics import stdev

from common import decimal, stamp
from price_history import FX_SYMBOL, YAHOO_SOURCE
from market_sessions import LONDON_FX, last_completed_session

HORIZONS = (12, 60, 120)
TRAILING_MONTHS = (1, 3, 6, 12, 36, 60, 120)
RETURN_TOLERANCE = 1e-12  # Ignore roundoff on equal highs, recoveries and flat returns.
BASE_CURRENCY = 'KRW'
MONTH_END_LAG_DAYS = 7
YAHOO_FX_DATE_POLICY = 'london_full_day_v1'
LISTED_MARKETS = {'KOSPI', 'KOSDAQ', 'NYSE', 'NASDAQ', 'AMEX'}
ASSUMPTIONS = (
    '과거 롤링은 오늘의 보유 종목과 평가금액 비중을 과거 각 시작점에 적용한 가상 결과입니다. '
    '서로 겹치는 구간은 독립 표본이 아닙니다.',
    '몬테카를로는 관측된 월별 수익률 패턴이 반복된다는 가정으로 종목 전체의 연속 월 블록을 복원 추출합니다. '
    '두 방법은 같은 과거 자료를 사용하며 경로 수를 늘려도 관측 이력은 늘어나지 않습니다.',
    '각 구간·경로의 시작에만 현재 비중을 적용합니다. 이후 리밸런싱 없이 종목별 성과에 따라 비중이 변합니다. '
    '배당은 조정종가에 반영합니다. USD 종목은 조정종가에 같은 월말 기준 USD/KRW를 곱해 원화로 환산합니다. '
    'Yahoo USD/KRW는 런던 관측일이 모두 지난 뒤 2분의 유예를 적용해 완료 일봉만 사용하며, 월말 마지막 평일이 아직 완료되지 않으면 해당 월의 계산을 보류합니다. '
    '세금·거래비용·추가 입출금은 미반영입니다.',
    '손실은 기간 말 평가액이 시작 평가액보다 낮은 경우입니다. '
    '저장·수기 포트폴리오의 평가에는 이전에 관측되거나 입력한 가격이 쓰일 수 있습니다.',
)


@dataclass(frozen=True)
class ScenarioSettings:
    block_months: int = 3
    paths: int = 4000
    seed: int = 2026
    min_rolling_windows: int = 24
    min_bootstrap_months: tuple[int, int, int] = (36, 60, 144)

    def __post_init__(self):
        if len(self.min_bootstrap_months) != len(HORIZONS) or min(
                self.block_months, self.paths, self.min_rolling_windows, *self.min_bootstrap_months) <= 0:
            raise ValueError('scenario settings must have positive counts for each horizon')


DEFAULT_SETTINGS = ScenarioSettings()


def _amount(value):
    try:
        return decimal(value)
    except ValueError:
        return None


def position_history_issue(position):
    """Check the recorded valuation and instrument before requesting market data."""
    kind = str(position.get('asset_type') or 'auto').lower()
    if kind == 'cash':
        return '현금 수익 이력이 확인되지 않습니다.'
    if (position.get('market') not in LISTED_MARKETS
            or kind not in {'auto', 'company', 'fund', 'equity', 'stock', 'etf'}):
        return '지원하는 상장 주식·ETF로 확인되지 않습니다.'
    if position.get('currency') not in (BASE_CURRENCY, 'USD'):
        return '기준 통화로 환산할 환율 경로가 없습니다.'
    value = _amount(position.get('value_krw'))
    if value is None or value <= 0:
        return '양의 원화 평가금액을 확인할 수 없습니다.'
    return None


def _month(day):
    return day.year * 12 + day.month - 1


def _month_label(month):
    year, index = divmod(month, 12)
    return f'{year:04d}-{index + 1:02d}'


def _month_end_levels(history, key, cutoff, *, completed_through=None):
    """Use the last dated session in each completed month, without filling gaps."""
    dates, values = history.get('dates'), history.get(key)
    if not isinstance(dates, list) or not isinstance(values, list) or len(dates) != len(values):
        return {}
    last = {}
    for text, value in zip(dates, values):
        try:
            day = date.fromisoformat(text)
        except (TypeError, ValueError):
            continue
        if day >= cutoff or (completed_through is not None and day > completed_through):
            continue
        month = _month(day)
        if month not in last or day >= last[month][0]:
            last[month] = (day, value)
    return {month: (day.isoformat(), value) for month, (day, value) in last.items()
            if monthrange(day.year, day.month)[1] - day.day <= MONTH_END_LAG_DAYS
            and isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0}


def _price_levels(history, cutoff, *, symbol, currency, fx=False, trusted_source=YAHOO_SOURCE, report_at=None):
    if history.get('status') != 'ok':
        return {}, history.get('reason') or '가격 이력 공급 응답을 확보할 수 없습니다.'
    if history.get('source') != trusted_source:
        detail = history.get('extended_history_reason')
        reason = 'USD/KRW 출처를 검증할 수 없습니다.' if fx else '배당·분할 조정종가를 검증할 수 없는 출처입니다.'
        return {}, reason + (f' 장기 조회 실패 ({detail}).' if detail else '')
    if history.get('symbol', symbol) != symbol:
        return {}, '요청한 종목 또는 환율과 가격 이력의 심볼이 일치하지 않습니다.'
    instruments = ('CURRENCY',) if fx else ('EQUITY', 'ETF')
    if history.get('currency_inferred'):
        return {}, '공급처가 거래 통화를 제공하지 않아 추정 통화로 수익률을 계산하지 않았습니다.'
    if history.get('currency') != currency or history.get('instrument_type') not in instruments:
        return {}, 'Yahoo 응답의 거래 통화 또는 상품 유형이 일치하지 않거나 확인되지 않습니다.'
    if not history.get('exchange_timezone'):
        return {}, '거래 시계열의 날짜 기준 시간대를 확인할 수 없습니다.'
    # The FX collector uses London calendar dates, and only complete
    # days are eligible at the report's OWN timestamp. A collection may
    # finish after that timestamp, even across the midnight grace.
    fx_bound = None
    unfinished_fx_month = False
    levels_cutoff = cutoff
    if fx and trusted_source == YAHOO_SOURCE:
        if history.get('exchange_timezone') != LONDON_FX or report_at is None:
            return {}, 'USD/KRW 런던 기준 관측일 또는 보고서 기준 시각을 확인할 수 없습니다.'
        fx_bound = last_completed_session(LONDON_FX, report_at)
        # The previous UTC month may have ended while its final London
        # weekday candle is still inside its publication grace. Do NOT
        # substitute an earlier observation within the seven-day lag
        # for that month: its endpoint has not had time to complete.
        # After that weekday can be complete, the normal holiday/data
        # lag policy applies. A weekend month-end needs only Friday.
        last_weekday = cutoff - timedelta(days=1)
        while last_weekday.weekday() >= 5:
            last_weekday -= timedelta(days=1)
        if fx_bound < last_weekday:
            unfinished_fx_month = True
            levels_cutoff = last_weekday.replace(day=1)
    key = 'closes' if fx else 'adjusted_closes'
    if not history.get(key):
        return {}, 'USD/KRW 종가가 없습니다.' if fx else 'Yahoo 배당·분할 조정종가가 없습니다.'
    levels = _month_end_levels(history, key, levels_cutoff, completed_through=fx_bound)
    if unfinished_fx_month:
        return levels, '마지막 완료월의 마지막 평일 USD/KRW 일봉이 아직 런던 기준으로 완료되지 않았습니다.'
    return levels, None if levels else '기준일 이전 완료월의 유효한 월말 관측이 없습니다.'


def _source_summary(symbol, history, levels, reason):
    months = sorted(levels)
    return {'symbol': symbol, 'ticker': history.get('yahoo_symbol') or symbol,
            'source': history.get('source'), 'cached': bool(history.get('cached')),
            'first_date': levels[months[0]][0] if months else None,
            'last_date': levels[months[-1]][0] if months else None, 'reason': reason}


def _missing_months(months, levels):
    return ', '.join(_month_label(month) for month in months if month not in levels)


def _compound_columns(rows):
    return tuple(math.prod(column) for column in zip(*rows))


def _drawdown(path, start, weights, levels_by_asset):
    """First deepest trough, measured from the latest equal high before it."""
    peak = 0
    high = path[0]
    worst = 0.0
    episode = None
    for index, value in enumerate(path[1:], 1):
        if value >= high or math.isclose(value, high, rel_tol=RETURN_TOLERANCE):
            high = max(high, value)
            peak = index
            continue
        decline = value / path[peak] - 1
        if decline < worst - RETURN_TOLERANCE:
            worst = decline
            episode = peak, index
    if episode is None:
        return {'max_drawdown': 0.0, 'peak_month': None, 'trough_month': None}

    peak, trough = episode
    recovery = next((_month_label(start + i) for i in range(trough + 1, len(path))
                     if path[i] >= path[peak] or math.isclose(path[i], path[peak], rel_tol=RETURN_TOLERANCE)), None)
    holdings = []
    for symbol, levels in levels_by_asset.items():
        # All prices already include FX. Use the weight that drifted to the
        # portfolio peak, and the same pair of months for every holding.
        peak_level = levels[start + peak]
        peak_weight = weights[symbol] * (peak_level / levels[start]) / path[peak]
        krw_return = levels[start + trough] / peak_level - 1
        if not math.isfinite(krw_return):
            raise ArithmeticError('non-finite drawdown attribution')
        holdings.append({'symbol': symbol, 'peak_weight': peak_weight, 'krw_return': krw_return,
                         'contribution': peak_weight * krw_return})
    if abs(math.fsum(h['contribution'] for h in holdings) - worst) > RETURN_TOLERANCE:
        raise ArithmeticError('inconsistent drawdown attribution')
    return {'max_drawdown': worst, 'peak_month': _month_label(start + peak),
            'trough_month': _month_label(start + trough),
            'drawdown': {'recovery_month': recovery, 'holdings': holdings}}


def _historical_window(months, end, weights, levels_by_asset, usd_levels, fx_levels):
    """Hypothetical trailing path, using the latest portfolio weights only at inception.

    Returns, weights and contributions are fractions. Each holding's cumulative
    KRW return splits into local return + FX return + their interaction.
    """
    start = end - months
    # Price each asset relative to its own starting level. Applying the same
    # weights to successive one-month returns would rebalance every month.
    path = [math.fsum(weights[symbol] * (levels[month] / levels[start])
                      for symbol, levels in levels_by_asset.items())
            for month in range(start, end + 1)]
    if any(not math.isfinite(value) or value <= 0 for value in path):
        raise ArithmeticError('invalid historical portfolio value')
    returns = [value / previous - 1 for previous, value in zip(path, path[1:])]
    worst = returns.index(min(returns))
    holdings = []
    for symbol, levels in levels_by_asset.items():
        krw = levels[end] / levels[start] - 1
        if symbol in usd_levels:
            local = usd_levels[symbol][end][1] / usd_levels[symbol][start][1] - 1
            fx = fx_levels[end][1] / fx_levels[start][1] - 1
        else:
            local, fx = krw, 0.0
        if not all(math.isfinite(rate) for rate in (krw, local, fx, local * fx)):
            raise ArithmeticError('non-finite currency attribution')
        holdings.append({'symbol': symbol, 'currency': 'USD' if symbol in usd_levels else BASE_CURRENCY,
                         'weight': weights[symbol], 'local_return': local, 'fx_return': fx,
                         'krw_return': krw, 'contribution': weights[symbol] * krw})
    volatility = stdev(returns) * math.sqrt(12) if months >= 12 else None
    if volatility is not None and not math.isfinite(volatility):
        raise ArithmeticError('non-finite historical volatility')
    return {
        'months': months, 'start': _month_label(start), 'end': _month_label(end),
        'cumulative_return': math.fsum(h['contribution'] for h in holdings),
        'annualized_volatility': volatility,
        **_drawdown(path, start, weights, levels_by_asset),
        'worst_month': _month_label(start + worst + 1), 'worst_month_return': returns[worst],
        'local_contribution': math.fsum(h['weight'] * h['local_return'] for h in holdings),
        'fx_contribution': math.fsum(h['weight'] * h['fx_return'] for h in holdings),
        'interaction_contribution': math.fsum(h['weight'] * h['local_return'] * h['fx_return'] for h in holdings),
        'holdings': holdings,
    }


def _rolling_factors(rows, months):
    for start in range(len(rows) - months + 1):
        yield _compound_columns(rows[start:start + months])


def _bootstrap_factors(rows, months, settings):
    """A draw selects one contiguous block of the panel for every asset."""
    block = settings.block_months
    available = len(rows) - block + 1
    blocks = [_compound_columns(rows[start:start + block]) for start in range(available)]
    full_blocks, remainder = divmod(months, block)
    prefixes = [_compound_columns(rows[start:start + remainder]) for start in range(available)] if remainder else []
    rng = Random(settings.seed)
    for _ in range(settings.paths):
        factors = [blocks[rng.randrange(available)] for _ in range(full_blocks)]
        if remainder:
            factors.append(prefixes[rng.randrange(available)])
        yield _compound_columns(factors)


def _percentile(ordered, probability):
    rank = (len(ordered) - 1) * probability
    lower = math.floor(rank)
    return ordered[lower] + (ordered[math.ceil(rank)] - ordered[lower]) * (rank - lower)


def _distribution(factors, weights, months):
    gains = [math.fsum(weight * (v - 1) for v, weight in zip(row, weights)) for row in factors]
    if any(not math.isfinite(value) for value in gains):
        raise ArithmeticError('non-finite terminal portfolio value')
    # Compounding a sequence and its inverse can leave a tiny floating-point
    # residual on an otherwise flat path.
    gains = [0.0 if abs(value) <= RETURN_TOLERANCE else value for value in gains]
    returns = gains if months == 12 else [
        math.expm1(math.log1p(v) * (12 / months)) if v > -1 else -1.0 for v in gains]
    ordered = sorted(returns)
    return {'status': 'ok', 'sample_count': len(ordered),
            'median': _percentile(ordered, 0.5), 'p10': _percentile(ordered, 0.1),
            'p90': _percentile(ordered, 0.9), 'loss_frequency': sum(v < 0 for v in gains) / len(gains)}


def _unavailable(status, reason=None, count=0):
    return {'status': status, 'sample_count': count, 'reason': reason}


def _horizon(months, rolling, monte_carlo):
    return {'months': months, 'return_basis': 'cumulative' if months == 12 else 'cagr',
            'rolling': rolling, 'monte_carlo': monte_carlo}


def scenario_report(snapshot, report_as_of, *, status='unavailable', reason=None, settings=DEFAULT_SETTINGS):
    report_at = stamp(report_as_of)
    cutoff = report_at.astimezone(timezone.utc).date().replace(day=1) if report_at else None
    holdings_at = stamp(snapshot.get('as_of'))
    valuation_at = stamp(snapshot.get('valuation_at'))
    explicit_total = snapshot.get('total_portfolio_value_krw') is not None
    return {
        'version': 1, 'status': status, 'reason': reason,
        'snapshot_as_of': holdings_at.isoformat() if holdings_at else None,
        'valuation_at': valuation_at.isoformat() if valuation_at else None,
        'report_as_of': report_at.isoformat() if report_at else None, 'currency': BASE_CURRENCY,
        'coverage_pct': None,
        'coverage_scope': ('스냅샷에 명시된 전체 평가금액' if explicit_total else '스냅샷에 기록된 종목 전체 평가금액'),
        'last_completed_month': _month_label(_month(cutoff) - 1) if cutoff else None,
        'history_months': 0, 'history_start': None, 'history_end': None, 'history_limit': None,
        'price_sources': [], 'fx_source': None, 'historical_risk': [],
        'assumptions': list(ASSUMPTIONS),
        'settings': {'block_months': settings.block_months, 'paths': settings.paths,
                     'seed': settings.seed, 'min_rolling_windows': settings.min_rolling_windows,
                     'min_bootstrap_months': list(settings.min_bootstrap_months),
                     'month_end_lag_days': MONTH_END_LAG_DAYS,
                     'yahoo_fx_date_policy': YAHOO_FX_DATE_POLICY},
        'horizons': [_horizon(n, _unavailable('unavailable'), _unavailable('unavailable')) for n in HORIZONS],
    }


def _calculate_horizons(rows, weights, settings):
    history = len(rows)
    horizons = []
    for months, bootstrap_minimum in zip(HORIZONS, settings.min_bootstrap_months):
        windows = max(0, history - months + 1)
        if history < months:
            rolling = _unavailable('insufficient_history', f'연속 공통 이력 {history}개월 / 필요 {months}개월')
        elif windows < settings.min_rolling_windows:
            rolling = _unavailable('insufficient_windows',
                                   f'유효 구간 {windows}개 / 최소 {settings.min_rolling_windows}개', windows)
        else:
            rolling = _distribution(_rolling_factors(rows, months), weights, months)

        minimum = max(bootstrap_minimum, settings.block_months)
        if history < minimum:
            monte_carlo = _unavailable('insufficient_history', f'연속 공통 이력 {history}개월 / 최소 {minimum}개월')
        else:
            try:
                monte_carlo = _distribution(_bootstrap_factors(rows, months, settings), weights, months)
            except ArithmeticError:
                monte_carlo = _unavailable('unavailable', '모의 경로의 수익률이 계산 가능한 범위를 벗어났습니다.')
            else:
                if months > 12:
                    monte_carlo['note'] = f'관측 {history}개월의 블록 반복 가정 · 장기 시장 변화 미반영'
        horizons.append(_horizon(months, rolling, monte_carlo))
    return horizons


def calculate_scenarios(snapshot, price_histories, fx_history, report_as_of, settings=DEFAULT_SETTINGS, *,
                        trusted_source=YAHOO_SOURCE):
    """Compute both methods from the same latest contiguous common history."""
    result = scenario_report(snapshot, report_as_of, settings=settings)
    report_at = stamp(result['report_as_of'])
    holdings_at = stamp(result['snapshot_as_of'])
    valuation_at = stamp(result['valuation_at'])
    if not report_at or not holdings_at or not valuation_at or max(holdings_at, valuation_at) > report_at:
        return {**result, 'reason': '보고서 기준일 이전의 보유·평가 기준 시각을 확인할 수 없습니다.'}

    positions = sorted(snapshot.get('positions', []), key=lambda row: row['symbol'])
    if len({row['symbol'] for row in positions}) != len(positions):
        return {**result, 'reason': '보유 종목 코드가 중복되어 비중을 확인할 수 없습니다.'}
    equity = _amount(snapshot.get('calculated_equity_value_krw'))
    total = _amount(snapshot.get('total_portfolio_value_krw')) if (
        snapshot.get('total_portfolio_value_krw') is not None) else equity
    if equity is None or total is None or equity < 0 or total <= 0:
        return {**result, 'reason': '포트폴리오 전체의 양의 원화 평가금액을 확인할 수 없습니다.'}

    cutoff = report_at.astimezone(timezone.utc).date().replace(day=1)
    latest = _month(cutoff) - 1
    required = (latest - 1, latest)  # two endpoints for one monthly return
    fx_levels = {}
    fx_reason = None
    if any(row.get('currency') == 'USD' for row in positions):
        fx_history = fx_history or {}
        fx_levels, fx_reason = _price_levels(fx_history, cutoff, symbol=FX_SYMBOL, currency=BASE_CURRENCY,
                                             fx=True, trusted_source=trusted_source, report_at=report_at)
        missing = _missing_months(required, fx_levels)
        result['fx_source'] = _source_summary('USD/KRW', fx_history, fx_levels, fx_reason or (
            f'환율 월말 관측 누락 ({missing})' if missing else None))

    levels_by_asset, usd_levels, values = {}, {}, {}
    unknown_valuation = False
    covered = position_total = Decimal(0)
    for position in positions:
        symbol, currency = position['symbol'], position.get('currency')
        value = _amount(position.get('value_krw'))
        quantity = _amount(position.get('quantity'))
        if value == 0 and quantity == 0:
            continue
        history = price_histories.get(symbol) or {}
        reason = position_history_issue(position)
        levels = {}
        if value is None or value <= 0:
            unknown_valuation = True
        else:
            position_total += value
        quote_at = stamp(position.get('price_at'))
        fx_at = stamp((snapshot.get('fx') or {}).get('validFrom')) if currency == 'USD' else None
        if (quote_at and quote_at > report_at) or (fx_at and fx_at > report_at):
            reason = '보고서 기준 시각 이후의 가격 또는 환율이 평가금액에 포함되었습니다.'
            unknown_valuation = True
        if not reason:
            levels, reason = _price_levels(history, cutoff, symbol=symbol, currency=currency, trusted_source=trusted_source)
        missing = _missing_months(required, levels)
        if not reason and missing:
            reason = f'조정종가 월말 관측 누락 ({missing})'
        if not reason and currency == 'USD':
            missing_fx = _missing_months(required, fx_levels)
            if missing_fx:
                reason = f'USD/KRW 환율 누락 ({missing_fx})' + (f' · {fx_reason}' if fx_reason else '')
        result['price_sources'].append(_source_summary(symbol, history, levels, reason))
        if not reason:
            covered += value
            values[symbol] = value
            if currency == 'USD':
                usd_levels[symbol] = levels
            levels_by_asset[symbol] = {month: close * (fx_levels[month][1] if currency == 'USD' else 1)
                                      for month, (_, close) in levels.items()
                                      if currency != 'USD' or month in fx_levels}

    total_mismatch = position_total != equity or equity != total
    if not unknown_valuation and covered <= position_total <= total:
        result['coverage_pct'] = float(covered / total * 100)
    if unknown_valuation or total_mismatch or covered != total or any(s['reason'] for s in result['price_sources']):
        if total_mismatch:
            result['history_limit'] = ('기록된 종목 평가금액과 전체 평가금액이 일치하지 않습니다. '
                                       '현금 등 종목 이력으로 설명되지 않는 평가금액을 포함할 수 있습니다.')
        return {**result, 'reason': '전체 평가금액의 월별 수익률을 확인할 수 없어 계산을 보류했습니다.'}

    common_months = set.intersection(*(set(levels) for levels in levels_by_asset.values()))
    first = latest
    while first - 1 in common_months:
        first -= 1
    excluded = [symbol for symbol, levels in levels_by_asset.items() if first - 1 not in levels]
    if result['fx_source'] is not None and first - 1 not in fx_levels:
        excluded.append('USD/KRW')
    limit = f'{_month_label(first - 1)} 월말 자료 부재로 이전 구간을 연결하지 않았습니다. ({", ".join(excluded)})'
    try:
        rows = [tuple(levels[month] / levels[month - 1] for levels in levels_by_asset.values())
                for month in range(first + 1, latest + 1)]
        if any(not math.isfinite(gross) or gross <= 0 for row in rows for gross in row):
            raise ArithmeticError('invalid monthly gross return')
        weights = {symbol: float(value / total) for symbol, value in values.items()}
        horizons = _calculate_horizons(rows, tuple(weights.values()), settings)
        historical_risk = [_historical_window(months, latest, weights, levels_by_asset, usd_levels, fx_levels)
                           for months in TRAILING_MONTHS if months <= len(rows)]
    except ArithmeticError:
        return {**result, 'reason': '가격·환율 변동이 계산 가능한 범위를 벗어나 수익률 산출을 보류했습니다.'}
    completed = sum(row[method]['status'] == 'ok' for row in horizons for method in ('rolling', 'monte_carlo'))
    status = 'completed' if completed == 6 else 'partial' if completed else 'unavailable'
    return {**result, 'status': status, 'horizons': horizons, 'historical_risk': historical_risk,
            'history_months': len(rows),
            'history_start': _month_label(first), 'history_end': _month_label(latest), 'history_limit': limit}
