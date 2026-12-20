# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared CLI/worker collection and four-agent research pipeline."""
from __future__ import annotations
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import cast
from common import decimal, now, stamp, age_seconds
from broker import yahoo_symbol
from collectors import yahoo, naver_matches_position, portfolio_bundle, macro_bundle
from price_history_sources import NAVER_KR, NAVER_US
from agents import run_agents, failure, progress_wait
from diagnostics import issuer_failure_reason, macro_link_failure_reason
from holdings_cache import research_snapshot, research_file
from portfolio_scenarios import FX_SYMBOL, calculate_scenarios, position_history_issue, scenario_report

# Bounded collection retry: one initial attempt plus one retry. Collection
# failures are usually transient (network / upstream 429 / 503), while a
# second failure is treated as a real gap and recorded, not retried forever.
COLLECTION_ATTEMPTS = 2


def refresh_public_prices(snapshot, config, *, checked=None):
    """Public quote attempts only; retain original timestamps on every failure."""
    result = copy.deepcopy(snapshot)
    from collectors import reset_yahoo_cache
    reset_yahoo_cache()
    notes = result.setdefault('snapshot_warnings', [])
    tasks = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for p in result['positions']:
            if checked is not None and p['symbol'] in checked:
                continue
            try:
                symbol = yahoo_symbol(p, config.get('yahoo_overrides'))
                tasks[pool.submit(yahoo, symbol, 0, allow_naver=naver_matches_position(p, symbol))] = p
            except ValueError:
                notes.append(p['symbol'] + ': 공개 시세 심볼 매핑 없음; 저장 가격 유지.')
        needs_fx = any(p['currency'] == 'USD' for p in result['positions']) and (checked is None or None not in checked)
        fx_task = pool.submit(yahoo, 'KRW=X', 0) if needs_fx else None
        for task, (p, symbol) in tasks.items():
        fx_task = pool.submit(yahoo, 'KRW=X', 0) if any(p['currency'] == 'USD' for p in result['positions']) else None
        for task, p in tasks.items():
            try:
                entries, quote_warnings = task.result()
                source = next((s for s in entries if s['kind'] == 'quote'), None)
                if source is None:
                    notes.extend(quote_warnings)
                    notes.append(p['symbol'] + ': 공개 시세 응답 없음; 저장 가격·시각 유지.')
                    continue
                record = json.loads(source['content'])
                price, at = decimal(record['regularMarketPrice']), source.get('observed_at')
                if (price <= 0 or record.get('currency') != p['currency'] or stamp(at) is None or
                        (age_seconds(at) or 0) < -300):
                    raise ValueError('invalid price/currency/time')
                previous_at, current_at = stamp(p.get('price_at')), stamp(at)
                if previous_at is not None and current_at < previous_at and p.get('price_source') != '사용자 입력':
                    raise ValueError('older price')
                p.update(price=str(price), price_at=at, price_source='Yahoo Finance · 저장 수량 기준',
                         price_url='https://finance.yahoo.com/quote/' + quote(symbol, safe='') + '/')
                if checked is not None:
                    checked.add(p['symbol'])
                provider = source['provider'] if source['provider'] in (NAVER_KR, NAVER_US) else 'Yahoo Finance'
                if provider in (NAVER_KR, NAVER_US):
                    notes.extend(quote_warnings)
                p.update(price=str(price), price_at=at, price_source=provider + ' · 저장 수량 기준',
                         price_url=source['url'])
            except Exception as exc:
                notes.append(p['symbol'] + ': 공개 시세 갱신 실패 (' + type(exc).__name__ + '); 저장 가격·시각 유지.')
        if fx_task:
            try:
                entries, quote_warnings = fx_task.result()
                source = next((s for s in entries if s['kind'] == 'quote'), None)
                if source is None:
                    notes.extend(quote_warnings)
                    raise ValueError('no FX quote')
                record = json.loads(source['content'])
                rate, at = decimal(record['regularMarketPrice']), source.get('observed_at')
                current_at = stamp(at)
                if rate <= 0 or record.get('currency') != 'KRW' or current_at is None or (age_seconds(at) or 0) < -300:
                    raise ValueError('invalid FX quote')
                prior_fx = result.get('fx') or {}
                old_at = stamp(prior_fx.get('validFrom'))
                if old_at and current_at < old_at and prior_fx.get('source') != '사용자 입력':
                    raise ValueError('older FX quote')
                result['fx'] = {'midRate': str(rate), 'validFrom': at,
                                'validUntil': (current_at + timedelta(hours=1)).isoformat(),
                                'source': 'Yahoo Finance USD/KRW; 매매 체결환율 아님'}
                if checked is not None:
                    checked.add(None)
            except Exception as exc:
                notes.append('공개 USD/KRW 갱신 실패 (' + type(exc).__name__ + '); 저장 환율 참고치 사용.')
    result['snapshot_warnings'] = list(dict.fromkeys(notes))
    return result


class ResearchPortfolio:
    """No Toss constructor, token, account lookup or credential requirement."""
    def __init__(self, output, config, *, path=None, refresh=True):
        self.path = research_file(output, path)
        self.config, self.refresh = config, refresh
    def snapshot(self):
        print('[시작] 저장 포트폴리오 파일 읽기', flush=True)
        result = research_snapshot(self.path)
        print(f'[완료] 저장 포트폴리오 · {len(result["positions"])}종목', flush=True)
        if self.refresh:
            with progress_wait('공개 시세·환율 조회'):
                return refresh_public_prices(result, self.config)
        result['snapshot_warnings'].append('시세·환율 갱신을 생략했습니다. 저장된 관측값을 사용합니다.')
        return result


def safe_bundle(collector, *args):
    try:
        bundle = collector(*args)
        if not isinstance(bundle, dict) or not isinstance(bundle.get('sources'), list):
            raise ValueError('invalid collection bundle')
        return bundle
    except Exception as exc:
        return {'sources': [], 'warnings': ['수집 단계 실패 (' + type(exc).__name__ + '); 해당 범위가 누락되었습니다.'],
                'coverage': '수집 실패', 'collected_at': now()}


def _bundle_is_empty(bundle):
    """A bundle counts as failed collection when it carries no sources at all.

    A bundle with sources but warnings is partial collection, not a failure:
    retrying it would only re-fetch the same partial set.
    """
    return not isinstance(bundle, dict) or not bundle.get('sources')


def _collect_with_retry(collector, *args, attempts=COLLECTION_ATTEMPTS):
    """Run a collection bundle, retrying once on empty/exceptional results.

    Bounded: at most ``attempts`` tries (default 2). The returned bundle
    always carries ``collection_attempts`` and, on failure, a short
    ``collection_error`` so diagnostics can tell a transient failure from a
    genuine data gap. A retry never discards a previous partial result: if
    the retry is also empty, the fuller of the two bundles is kept.
    """
    last_error = ''
    best = None
    for attempt in range(1, max(1, attempts) + 1):
        bundle = safe_bundle(collector, *args)
        bundle = copy.deepcopy(bundle)
        bundle['collection_attempts'] = attempt
        if not _bundle_is_empty(bundle):
            if attempt > 1:
                bundle.setdefault('warnings', []).append(
                    f'수집 {attempt}회 시도 만에 자료 확보; 이전 시도는 빈 결과였습니다.')
            return bundle
        # Keep the attempt with the most explanatory warnings.
        if best is None or len(bundle.get('warnings', [])) > len(best.get('warnings', [])):
            best = bundle
        warnings = bundle.get('warnings', [])
        last_error = warnings[-1] if warnings else 'empty bundle'
        if attempt < max(1, attempts):
            # collector may be a callable object / Mock without __name__
            # (e.g. the Stub collectors in test_transfer.py); never let the
            # retry log itself crash the collection.
            collector_name = getattr(collector, "__name__", None) or type(collector).__name__
            print(f'[수집 재시도] {collector_name} · {attempt}/{max(1, attempts)} · 빈 결과; 1회 더 시도합니다.', flush=True)
    assert best is not None
    best['collection_attempts'] = max(1, attempts)
    best['collection_error'] = last_error
    best.setdefault('warnings', []).append(
        f'수집 {max(1, attempts)}회 시도에도 자료 없음 ({last_error}); 해당 범위가 누락되었습니다.')
    return best


def cap_sources(bundle, limit):
    result = copy.deepcopy(bundle)
    sources = result.get('sources', [])
    if len(sources) > limit:
        result['sources'] = sources[:limit]
        result.setdefault('warnings', []).append(f'출처 예산으로 {len(sources) - limit}개 자료를 생략했습니다. 분석 범위가 제한됩니다.')
    return result


def _stage_status(stage):
    """Normalise one legacy ``{'status': 'ok'|'failed', ...}`` stage."""
    if not isinstance(stage, dict):
        return {'status': 'failed', 'reason': 'stage missing'}
    status = stage.get('status')
    if status == 'ok':
        return {'status': 'completed'}
    report = stage.get('report') or {}
    limitations = report.get('limitations') or []
    reason = limitations[0] if limitations else 'stage failed'
    return {'status': 'failed', 'reason': str(reason)}


def _company_status(company):
    """Per-ticker status, including unmet coverage topics as missing items."""
    symbol = company.get('symbol', '')
    status = company.get('status')
    macro_status = company.get('macro_status')
    unmet = [row.get('label', row.get('topic', '')) for row in company.get('coverage', [])
             if row.get('status') != '검토 통과']
    entry = {'symbol': symbol,
             'status': 'completed' if status == 'ok' else 'failed',
             'macro_status': 'completed' if macro_status == 'ok' else 'failed',
             'insights': len(company.get('insights', [])),
             'macro_links': len(company.get('macro_links', [])),
             'unmet_topics': unmet}
    reasons = []
    if status != 'ok':
        reasons.append('기업 분석 실패: ' + issuer_failure_reason(company))
    if macro_status != 'ok':
        reasons.append('거시 연결 실패: ' + macro_link_failure_reason(company.get('macro_warnings')))
    if reasons:
        entry['reason'] = '; '.join(reasons)
    return entry


def build_section_status(result, portfolio=None, macro=None):
    """Per-section status plus a flat missing-item list for one run result.

    Sections: ``collection`` (portfolio/macro bundles), ``macro``,
    ``companies`` (per ticker, incl. macro linkage), ``synthesis``,
    ``technical_analysis``. A section is ``completed`` only when its own
    output is present and accepted; ``partial`` means some but not all of
    its items completed; ``failed`` means none did. ``complete`` itself is
    left untouched — this only explains it.
    """
    sections = {}
    missing = []

    for name, bundle in (('portfolio', portfolio), ('macro', macro)):
        if bundle is None:
            continue
        count = len(bundle.get('sources', []))
        attempts = bundle.get('collection_attempts', 1)
        entry = {'status': 'completed' if count else 'failed',
                 'sources': count, 'attempts': attempts}
        if bundle.get('collection_error'):
            entry['reason'] = str(bundle['collection_error'])
        elif count == 0:
            entry['reason'] = '수집된 출처 없음'
        if bundle.get('warnings'):
            entry['warnings'] = list(bundle['warnings'])
        sections['collection_' + name] = entry
        if count == 0:
            missing.append({'section': 'collection_' + name,
                            'reason': entry.get('reason', '수집된 출처 없음')})

    macro_stage = _stage_status(result.get('macro'))
    sections['macro'] = macro_stage
    if macro_stage['status'] != 'completed':
        missing.append({'section': 'macro', 'reason': macro_stage.get('reason', 'macro stage failed')})

    companies = []
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else None
    if deep is not None:
        for company in deep.get('companies', []):
            entry = _company_status(company)
            companies.append(entry)
            if entry['status'] != 'completed':
                missing.append({'section': 'company', 'symbol': entry['symbol'],
                                'reason': entry.get('reason', 'company analysis failed')})
            if entry['macro_status'] != 'completed':
                missing.append({'section': 'macro_link', 'symbol': entry['symbol'],
                                'reason': entry.get('reason', 'macro linkage failed')})
            for topic in entry['unmet_topics']:
                missing.append({'section': 'coverage', 'symbol': entry['symbol'],
                                'reason': '미충족 주제: ' + topic})
    sections['companies'] = {'status': ('completed' if companies and all(
        c['status'] == 'completed' for c in companies)
        else 'partial' if any(c['status'] == 'completed' for c in companies) else 'failed'),
        'companies': companies}

    synthesis = _stage_status(result.get('synthesis'))
    if companies:
        linked = sum(company['macro_status'] == 'completed' for company in companies)
        synthesis['status'] = ('completed' if linked == len(companies)
                               else 'partial' if linked else 'failed')
    sections['synthesis'] = synthesis
    if synthesis['status'] != 'completed':
        missing.append({'section': 'synthesis', 'reason': synthesis.get('reason', 'synthesis stage failed')})

    technical = result.get('technical_analysis')
    if isinstance(technical, dict):
        done = sorted(s for s, v in technical.items()
                      if isinstance(v, dict) and v.get('status') == 'ok')
        missing_symbols = sorted(set(technical) - set(done))
        sections['technical_analysis'] = {
            'status': 'completed' if done and not missing_symbols else 'partial' if done else 'failed',
            'completed_symbols': done, 'missing_symbols': missing_symbols}
        for symbol in missing_symbols:
            entry = technical[symbol]
            reason = entry.get('reason') if isinstance(entry, dict) else None
            missing.append({'section': 'technical_analysis', 'symbol': symbol,
                            'reason': reason or '계산에 필요한 가격 이력 부족'})
    else:
        sections['technical_analysis'] = {'status': 'failed', 'reason': 'technical analysis not run'}

    price_status = result.get('price_history_status')
    if isinstance(price_status, dict) and price_status:
        done = sorted(s for s, v in price_status.items()
                      if isinstance(v, dict) and v.get('status') == 'ok')
        failed = sorted(s for s, v in price_status.items()
                        if isinstance(v, dict) and v.get('status') != 'ok')
        sections['price_history'] = {
            'status': 'completed' if not failed else 'failed' if not done else 'partial',
            'completed_symbols': done, 'missing_symbols': failed}
        for symbol in failed:
            missing.append({'section': 'price_history', 'symbol': symbol,
                            'reason': str(price_status[symbol].get('reason', 'missing'))})

    return {'sections': sections, 'missing_items': missing}


def _price_history_for(symbol, snapshot, sources):
    """Return ``(closes, volumes, dates)`` for a ticker, or ``None``.

    Sources, in order: an explicit ``snapshot['price_history'][symbol]``
    mapping, then a collected ``kind == 'price_history'`` source whose
    JSON content carries ``closes``/``volumes``/``dates`` lists. If neither
    carries a series, the technical agent invokes the price-history collector.
    """
    history = (snapshot or {}).get('price_history') or {}
    entry = history.get(symbol) if isinstance(history, dict) else None
    if isinstance(entry, dict):
        closes, volumes, dates = entry.get('closes'), entry.get('volumes'), entry.get('dates')
        if isinstance(closes, list) and closes and isinstance(dates, list) and len(dates) == len(closes):
            volumes = volumes if isinstance(volumes, list) and len(volumes) == len(closes) else None
            return closes, volumes, dates
    for source in sources or []:
        if source.get('kind') != 'price_history':
            continue
        symbols = source.get('symbols') or []
        if symbol not in symbols:
            continue
        try:
            payload = json.loads(source.get('content') or '')
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        closes, volumes, dates = payload.get('closes'), payload.get('volumes'), payload.get('dates')
        if isinstance(closes, list) and closes and isinstance(dates, list) and len(dates) == len(closes):
            volumes = volumes if isinstance(volumes, list) and len(volumes) == len(closes) else None
            return closes, volumes, dates
    return None


def _yahoo_symbol_for(symbol, snapshot, config=None):
    """Map a portfolio symbol to its Yahoo symbol (``005930`` -> ``005930.KS``).

    Falls back to the raw symbol when there is no matching position or no
    mapping exists, so the price-history collector still gets a chance.
    """
    for p in (snapshot or {}).get('positions', []) or []:
        if p.get('symbol') != symbol:
            continue
        try:
            overrides = (config or {}).get('yahoo_overrides') if isinstance(config, dict) else None
            return yahoo_symbol(p, overrides)
        except (ValueError, KeyError, TypeError):
            return symbol
    return symbol


def _price_history_status_entry(history):
    """Summary of one :func:`price_history.get_price_history` result (no series)."""
    entry = {'status': history.get('status', 'missing'),
             'symbol': history.get('symbol'),
             'yahoo_symbol': history.get('yahoo_symbol'),
             'data_points': history.get('data_points', 0),
             'as_of': history.get('as_of'),
             'cached': bool(history.get('cached')),
             'attempts': history.get('attempts', 0)}
    if history.get('reason'):
        entry['reason'] = str(history['reason'])
    if history.get('source'):
        entry['source'] = str(history['source'])
    return entry


def run_technical_agent(snapshot, sources, config=None, price_history_fn=None, *,
                        dossiers=None, extra_symbols=()):
    """Run the fourth agent from daily closes and volume, independently of the model."""
    technical = {}
    price_history_status = {}
    positions = {row['symbol']: row for row in (snapshot or {}).get('positions', []) if row.get('symbol')}
    symbols = dict.fromkeys([*positions, *extra_symbols])
    dossiers = dossiers or {}
    try:
        from technical_analysis import analyze_technical
    except ImportError as exc:
        reason = 'technical_analysis module unavailable (' + type(exc).__name__ + ')'
        for symbol in symbols:
            technical[symbol] = {'status': 'missing', 'reason': reason}
            price_history_status[symbol] = {'status': 'missing', 'symbol': symbol,
                                            'yahoo_symbol': _yahoo_symbol_for(symbol, snapshot, config),
                                            'data_points': 0, 'as_of': None, 'cached': False,
                                            'attempts': 0,
                                            'reason': '기술적 분석 모듈 없음; 가격 이력 조회 생략'}
        return {'technical_analysis': technical, 'price_history_status': price_history_status}
    if price_history_fn is None:
        try:
            from price_history import get_price_history as _collector
        except ImportError as exc:
            reason = 'price_history module unavailable (' + type(exc).__name__ + ')'
            for symbol in symbols:
                technical[symbol] = {'status': 'missing', 'reason': 'no price history'}
                price_history_status[symbol] = {'status': 'missing', 'symbol': symbol,
                                                'yahoo_symbol': _yahoo_symbol_for(symbol, snapshot, config),
                                                'data_points': 0, 'as_of': None, 'cached': False,
                                                'attempts': 0, 'reason': reason}
            return {'technical_analysis': technical, 'price_history_status': price_history_status}

        def price_history_fn(symbol, *, yahoo_symbol):
            position = positions.get(symbol, {})
            asset_type = dossiers.get(symbol, {}).get('asset_type') or position.get('asset_type')
            return _collector(symbol, yahoo_symbol=yahoo_symbol, asset_type=asset_type, market=position.get('market'))
    for symbol in symbols:
        yahoo_sym = _yahoo_symbol_for(symbol, snapshot, config)
        history = _price_history_for(symbol, snapshot, sources)
        if history is not None:
            closes, volumes, dates = history
            price_history_status[symbol] = {'status': 'ok', 'symbol': symbol,
                                            'yahoo_symbol': yahoo_sym,
                                            'data_points': len(closes),
                                            'as_of': dates[-1] if dates else None,
                                            'cached': False, 'attempts': 0,
                                            'source': 'snapshot/source price_history'}
        else:
            try:
                collected = price_history_fn(symbol, yahoo_symbol=yahoo_sym)
            except Exception as exc:
                collected = {'status': 'missing', 'symbol': symbol, 'yahoo_symbol': yahoo_sym,
                             'reason': type(exc).__name__ + ': ' + str(exc)[:120],
                             'data_points': 0, 'as_of': None, 'cached': False, 'attempts': 0}
            if not isinstance(collected, dict):
                collected = {'status': 'missing', 'symbol': symbol, 'yahoo_symbol': yahoo_sym,
                             'reason': 'price_history collector returned invalid result',
                             'data_points': 0, 'as_of': None, 'cached': False, 'attempts': 0}
            price_history_status[symbol] = _price_history_status_entry(collected)
            if collected.get('status') != 'ok':
                technical[symbol] = {'status': 'missing', 'reason': collected.get('reason') or '가격 이력 없음'}
                continue
            closes = collected.get('closes') or []
            volumes = collected.get('volumes')
            dates = collected.get('dates') or []
            if not isinstance(closes, list) or not closes:
                technical[symbol] = {'status': 'missing', 'reason': 'no price history'}
                continue
            if not isinstance(volumes, list) or len(volumes) != len(closes):
                volumes = None
            if not isinstance(dates, list) or len(dates) != len(closes):
                dates = None
            history = (closes, volumes, dates)
        closes, volumes, dates = history
        try:
            technical[symbol] = analyze_technical(symbol, closes, volumes, dates)
        except Exception as exc:
            technical[symbol] = {'status': 'missing',
                                 'reason': type(exc).__name__ + ': ' + str(exc)[:120]}
    return {'technical_analysis': technical, 'price_history_status': price_history_status}


def attach_technical_analysis(result, snapshot, sources, config=None, price_history_fn=None):
    """Attach technical results when rebuilding an existing report."""
    deep = result.get('research_v2')
    extra_symbols = [row['symbol'] for row in deep.get('companies', []) if row.get('symbol')] if isinstance(deep, dict) else ()
    result.update(run_technical_agent(snapshot, sources, config, price_history_fn, extra_symbols=extra_symbols))
    return result['technical_analysis']


def _scenario_placeholder(snapshot, config, report_as_of):
    options = config.get('portfolio_scenarios', {})
    if not isinstance(options, dict) or not isinstance(options.get('enabled', True), bool):
        return scenario_report(snapshot, report_as_of, reason='시나리오 설정의 enabled 값을 확인하세요.')
    if not options.get('enabled', True):
        return scenario_report(snapshot, report_as_of, status='disabled', reason='설정에서 시나리오를 껐습니다.')
    return scenario_report(snapshot, report_as_of, status='pending', reason='가격·환율 자료 확인 중입니다.')


def _run_price_sections(snapshot, sources, config, scenario, dossiers):
    if scenario['status'] != 'pending':
        return {**run_technical_agent(snapshot, sources, config, dossiers=dossiers),
                'portfolio_scenarios': scenario}

    from price_history import TOTAL_RETURN_CHART_RANGE, get_price_history, technical_price_window

    positions = {p['symbol']: p for p in snapshot.get('positions', [])}
    eligible, blocked = {}, {}
    for symbol, position in positions.items():
        if position_history_issue(position):
            continue
        ticker = _yahoo_symbol_for(symbol, snapshot, config)
        if ticker != yahoo_symbol(position):
            blocked[symbol] = {'status': 'missing', 'yahoo_symbol': ticker,
                               'reason': '설정된 Yahoo 심볼이 보유 종목과 동일한 상품인지 검증할 수 없습니다.'}
        else:
            eligible[symbol] = ticker
    extended = {}
    dossiers = dossiers or {}

    def price_options(symbol):
        position = positions[symbol]
        return {'asset_type': dossiers.get(symbol, {}).get('asset_type') or position.get('asset_type'),
                'market': position.get('market')}

    def long_history(symbol, yahoo_sym):
        if yahoo_sym not in extended:
            try:
                history = get_price_history(
                    symbol, yahoo_symbol=yahoo_sym, chart_range=TOTAL_RETURN_CHART_RANGE,
                    technical_fallback=True, **price_options(symbol))
            except Exception as exc:
                history = {'status': 'missing', 'reason': '가격 공급 조회 실패 (' + type(exc).__name__ + ')'}
            extended[yahoo_sym] = history if isinstance(history, dict) else {
                'status': 'missing', 'reason': '가격 공급 응답 형식을 확인할 수 없습니다.'}
        return extended[yahoo_sym]

    def for_technical(symbol, *, yahoo_symbol):
        if symbol in eligible:
            return technical_price_window(long_history(symbol, yahoo_symbol))
        return get_price_history(symbol, yahoo_symbol=yahoo_symbol, **price_options(symbol))

    result = run_technical_agent(snapshot, sources, config, for_technical, dossiers=dossiers)
    try:
        histories = {symbol: long_history(symbol, ticker) for symbol, ticker in eligible.items()}
        histories.update(blocked)
        fx_history = None
        if any(positions[symbol]['currency'] == 'USD' for symbol in eligible):
            try:
                fx_history = get_price_history(FX_SYMBOL, chart_range=TOTAL_RETURN_CHART_RANGE)
            except Exception as exc:
                fx_history = {'status': 'missing', 'reason': '환율 공급 조회 실패 (' + type(exc).__name__ + ')'}
        result['portfolio_scenarios'] = calculate_scenarios(snapshot, histories, fx_history, scenario['report_as_of'])
    except Exception as exc:
        result['portfolio_scenarios'] = {**scenario, 'status': 'unavailable',
                                         'reason': '시나리오 계산 실패 (' + type(exc).__name__ + ')'}
    return result


def _run_research_agents(model, snapshot, portfolio, macro):
    print('[시작] 독립 거시 분석 → 종목별 심층 분석 → 기업·거시 연결', flush=True)
    try:
        result = cast(dict[str, object], run_agents(model, snapshot, portfolio, macro))
    except Exception as exc:
        message = '분석 파이프라인 구조 검증 실패 (' + type(exc).__name__ + '). 진단 테스트를 실행하세요.'
        result: dict[str, object] = {k: failure(message) for k in ('portfolio', 'macro', 'synthesis')}
        # Keep safely collected sources available for diagnosis/replay even when
        # pipeline structure fails. Conflicting IDs are omitted explicitly.
        from agents import checked_sources
        pool=portfolio.get('sources',[])+macro.get('sources',[])
        try:sources=checked_sources(pool)
        except Exception:sources=[]
        result.update(sources=sources, complete=False, created_at=now(), warnings=[message],
                      diagnostics={'pipeline_error':type(exc).__name__})
    return result


def record_section_status(result, portfolio=None, macro=None, *, preserve_stages=()):
    status = build_section_status(result, portfolio, macro)
    sections = status['sections']
    previous = result.get('section_status') or {}
    for key in ('collection_portfolio', 'collection_macro'):
        if key not in sections and key in previous:
            sections[key] = previous[key]
            if previous[key].get('status') == 'failed':
                status['missing_items'].append({'section': key,
                    'reason': previous[key].get('reason', '수집된 출처 없음')})
    result['section_status'] = sections
    if 'technical_analysis' not in result:
        sections.pop('technical_analysis', None)
    for role, section_key in (('portfolio', 'companies'), ('macro', 'macro'), ('synthesis', 'synthesis')):
        if role in preserve_stages:
            continue
        stage = result[role]
        section = sections[section_key]
        if role == 'portfolio' and not sections['companies']['companies']:
            stage['section_status'] = _stage_status(stage)['status']
        else:
            stage['section_status'] = section['status']
        if section.get('reason'):
            stage['reason'] = section['reason']
        else:
            stage.pop('reason', None)
    result['partial_reasons'] = [item['reason'] for item in status['missing_items']
                                 if item['section'] not in ('technical_analysis', 'price_history')]
    diagnostics = cast(dict[str, object], result.setdefault('diagnostics', {}))
    diagnostics['section_status'] = status['sections']
    diagnostics['missing_items'] = status['missing_items']
    research_v2 = cast(dict[str, object] | None, result.get('research_v2'))
    if research_v2 is not None:
        research_v2['section_status'] = sections
        research_v2['missing_items'] = status['missing_items']
        if 'price_history_status' in result:
            research_v2['price_history_status'] = result['price_history_status']


def collect_research(model, snapshot, config, *, on_base_report=None):
    scenario = _scenario_placeholder(snapshot, config, now())
    first_call = len(getattr(model, 'telemetry', []))
    with progress_wait('기업·거시 자료 수집'):
        with ThreadPoolExecutor(max_workers=2) as pool:
            p = pool.submit(_collect_with_retry, portfolio_bundle, snapshot, config)
            m = pool.submit(_collect_with_retry, macro_bundle, config)
            portfolio, macro = p.result(), m.result()
    print(f'[수집 결과] 기업 근거 {len(portfolio.get("sources", []))}개 / '
          f'거시 근거 {len(macro.get("sources", []))}개', flush=True)
    print('[시작] 기술적 분석 · 종목별 가격 이력 수집', flush=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        price_sections = pool.submit(_run_price_sections, snapshot, portfolio['sources'] + macro['sources'],
                                     config, scenario, portfolio.get('dossiers'))
        result = _run_research_agents(model, snapshot, portfolio, macro)
        result['portfolio_scenarios'] = scenario
        result['warnings'] = list(dict.fromkeys(snapshot.get('warnings', []) + result.get('warnings', [])))
        calls = copy.deepcopy(getattr(model, 'telemetry', [])[first_call:])
        diagnostics = result.setdefault('diagnostics', {})
        deep = result.get('research_v2')
        telemetry_target = deep if isinstance(deep, dict) else diagnostics
        telemetry_target['model_calls'] = calls
        if isinstance(getattr(model, 'telemetry', None), list):
            del model.telemetry[:first_call]
        from model_runtime import runtime_info
        diagnostics['runtime'] = runtime_info()
        result['model'] = {'backend': getattr(model, 'backend', 'fixture'),
                           'model': getattr(model, 'model', 'fixture')}
        if on_base_report is not None and not price_sections.done():
            record_section_status(result, portfolio, macro)
            on_base_report(result)
        try:
            result.update(price_sections.result())
        except Exception as exc:
            reason = '기술적 분석 실행 실패 (' + type(exc).__name__ + ')'
            result['technical_analysis'] = {
                row['symbol']: {'status': 'missing', 'reason': reason}
                for row in snapshot.get('positions', []) if row.get('symbol')
            }
            if scenario['status'] == 'pending':
                result['portfolio_scenarios'] = {**scenario, 'status': 'unavailable',
                                                 'reason': '가격 이력 처리 실패 (' + type(exc).__name__ + ')'}
    record_section_status(result, portfolio, macro)
    return result
