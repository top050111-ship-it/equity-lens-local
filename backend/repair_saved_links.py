#!/usr/bin/env python3
# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recheck failed issuer analysis and company–macro links using a saved report."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from math import isclose
import os
from pathlib import Path

from agents import (Finding, Model, Report, failure, finding_review_digest, rebuild_summary,
                    review_report, safe_analyze, to_dict)
from broker import analysis_positions
from common import decimal, now, load_env, stamp, write_private
from deep_research import (Insight, aggregate, analyze_issuer, as_finding, research_settings,
                           synthesis_evidence, validate_deep_result)
from remaining_fixes import linkage_issues, repair_synthesis
from model_runtime import CODEX_USAGE_LIMIT, codex_usage_limited, runtime_info
from portfolio_scenarios import YAHOO_FX_DATE_POLICY, rolling_scenario
from research_runtime import attach_usage, record_section_status

ISSUER_FIELDS = ('insights', 'quality_audit', 'source_budget', 'analyzed_source_ids',
                 'status', 'diagnostic_draft', 'coverage', 'warnings', 'failure_code')
LINK_FIELDS = ('macro_status', 'macro_links', 'macro_audit', 'macro_warnings',
               'macro_failure_code', 'macro_review_method',
               'synthesis_selection_audit', 'cross_review_diagnostic')


def _issues(finding, sources):
    return linkage_issues('synthesis', {'type': 'finding', **finding},
                          [sources[e] for e in finding['evidence_ids'] if e in sources])


def _saved_link_stage(company):
    return {'status': company.get('macro_status', 'failed'),
            'report': to_dict(rebuild_summary(Report(summary='', findings=company.get('macro_links', []),
                        conflicts=[], watchlist=[], limitations=company.get('macro_warnings', []))))}


def _issuer_dossier(company):
    dossier = {key: value for key, value in company.items() if key not in ISSUER_FIELDS + LINK_FIELDS}
    dossier['warnings'] = [note for note in company.get('warnings', []) if not any(term in note for term in (
        ' 제외:', '심층 생성/', 'Codex 사용량 제한', '검토를 통과한', '동일 모델의 별도', '문맥 예산으로'))]
    return dossier


def _held_symbols(snapshot):
    # A selected model-input stub has no holdings timestamp or full denominator.
    if snapshot is None or 'as_of' not in snapshot:
        return None
    return {p['symbol'] for p in snapshot['positions']
            if not (p.get('quantity') is not None and decimal(p['quantity']) == 0
                    and decimal(p.get('value_krw', 0)) == 0)}


def _same_scenario_weights(scenario, snapshot, review):
    """Only retain a saved path if every window confirms the same allocation."""
    if review['status'] != 'ok' or not scenario.get('historical_risk'):
        return False
    if stamp(scenario.get('snapshot_as_of')) != stamp(snapshot['as_of']):
        return False
    try:
        total = snapshot.get('total_portfolio_value_krw')
        if total is not None and decimal(total) != decimal(snapshot['calculated_equity_value_krw']):
            return False
        weights = {(p['symbol'], p['currency']): p['weight_pct'] / 100 for p in review['holdings']}
        for window in scenario['historical_risk']:
            rows = window['holdings']
            saved = {(p['symbol'], p['currency']): p['weight'] for p in rows}
            if (len(saved) != len(rows) or saved.keys() != weights.keys()
                    or not all(isclose(saved[key], weight, rel_tol=1e-12) for key, weight in weights.items())):
                return False
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False
    return True


def _reconcile_scope(result, snapshot, held, known):
    """A successful repair of all old dossiers can still leave current holdings uncovered."""
    deep = result['research_v2']
    repair = deep['link_repair']
    review = deep['portfolio_review']
    repair['source_holdings_as_of'] = (result.get('portfolio_context') or {}).get('holdings_as_of')
    result['portfolio_context'] = {
        'holdings_as_of': snapshot['as_of'], 'holdings_source': snapshot.get('holdings_source', 'research'),
        'account_checked_at': snapshot.get('account_checked_at'), 'fallback_reason': snapshot.get('fallback_reason')}
    scenario = rolling_scenario(result.pop('portfolio_scenarios', None))
    if scenario is not None:
        result['portfolio_scenarios'] = scenario
    if scenario and scenario.get('status') != 'disabled':
        settings = scenario.get('settings')
        uses_fx = (scenario.get('fx_source') is not None
                   or any(row.get('currency') == 'USD' for row in review.get('holdings', [])))
        legacy_fx = uses_fx and (not isinstance(settings, dict)
                                 or settings.get('yahoo_fx_date_policy') != YAHOO_FX_DATE_POLICY)
        if legacy_fx or not _same_scenario_weights(scenario, snapshot, review):
            result.pop('portfolio_scenarios')
            warning = ('USD/KRW 런던 기준 일봉 날짜 정책 이전에 계산된 수익 경로와 시나리오를 제외했습니다. '
                       '전체 분석으로 다시 산출하세요.' if legacy_fx else
                       '보유 기준일·종목·비중 일치를 확인할 수 없어 이전 수익 경로와 시나리오를 제외했습니다.')
            result.setdefault('warnings', []).append(warning)
            if review['status'] == 'ok':
                review['notes'].append(warning)

    # record_section_status shares these containers with diagnostics and research_v2.
    sections = result['section_status']
    missing = result['missing_items']
    reasons = result['partial_reasons']
    if review['status'] != 'ok':
        reasons.append(review['reason'])
        missing.append({'section': 'portfolio_review', 'reason': review['reason']})
    added = sorted(held - known)
    if added:
        repair['unreviewed_symbols'] = added
        reason = '저장 보고서에 없어 종목·거시 연결을 검토하지 못했습니다.'
        reasons.append(', '.join(added) + ' · ' + reason)
        missing.extend({'section': 'company', 'symbol': symbol, 'reason': reason} for symbol in added)
        for section, stage in (('companies', 'portfolio'), ('synthesis', 'synthesis')):
            if sections[section]['status'] == 'completed':
                sections[section].update(status='partial', missing_symbols=added, reason=reason)
                result[stage].update(section_status='partial', reason=reason)

    technical = sections['technical_analysis']
    absent = sorted(held - set(technical.get('completed_symbols', [])) - set(technical.get('missing_symbols', [])))
    if absent:
        reason = '저장한 기술적 분석에 종목별 결과가 없습니다.'
        reasons.append(', '.join(absent) + ' · ' + reason)
        missing.extend({'section': 'technical_analysis', 'symbol': symbol, 'reason': reason} for symbol in absent)
        technical.setdefault('missing_symbols', []).extend(absent)
        if technical['status'] == 'completed':
            technical.update(status='partial', reason=reason)
    if reasons:
        result.update(complete=False, report_status='partial')


def repair_result(previous, model, *, symbols=None, snapshot=None):
    """Re-run only incomplete stages. Use saved evidence and verified macro findings."""
    original = copy.deepcopy(previous)
    result = copy.deepcopy(previous)
    deep = result['research_v2']
    sources = {s['id']: s for s in result['sources']}
    validate_deep_result(deep, set(sources))
    companies = deep['companies']
    known = {c['symbol'] for c in companies}
    selected = set(symbols) if symbols is not None else known
    if not selected <= known:
        raise ValueError('보고서에 없는 종목을 요청했습니다.')
    if result['macro']['status'] != 'ok':
        raise ValueError('이 도구는 정상 거시 분석이 있는 보고서의 연결 단계만 복구합니다.')
    held = _held_symbols(snapshot)
    if held is not None and not known <= held:
        raise ValueError('저장 보고서의 종목을 모두 포함하는 보유 파일이 필요합니다.')
    start_call = len(getattr(model, 'telemetry', []))
    positions = {p['symbol']: p for p in analysis_positions(snapshot)} if snapshot is not None else {}
    settings = research_settings(model, {})
    issuer_sources = [s for s in result['sources'] if s['id'] not in deep.get('source_groups', {}).get('macro', ())]
    usage_limited = False
    repairs = []
    issuer_repairs = []
    repaired_issuers = set()
    stages = []
    for company in companies:
        symbol = company['symbol']
        if symbol in selected and company['status'] != 'ok' and symbol in positions and not usage_limited:
            updated, issuer_stage = analyze_issuer(model, positions[symbol], _issuer_dossier(company),
                                                   issuer_sources, settings)
            issuer_repairs.append({'symbol': symbol, 'status': updated['status'],
                                   'failure_code': updated.get('failure_code')})
            usage_limited = (issuer_stage.get('failure_code') == CODEX_USAGE_LIMIT
                             or codex_usage_limited(model, start_call))
            if updated['status'] == 'ok':
                for field in ISSUER_FIELDS:
                    company.pop(field, None)
                    if field in updated:
                        company[field] = updated[field]
                repaired_issuers.add(symbol)
        existing = company.get('macro_links', [])
        issues = [_issues(f, sources) for f in existing]
        errors = [reason for row in issues for reason in row]
        needs_repair = company.get('macro_status') != 'ok' or bool(errors)
        if symbol not in selected or not needs_repair or company['status'] != 'ok' or usage_limited:
            stages.append(_saved_link_stage(company))
            continue
        issuer = [to_dict(as_finding(Insight.model_validate(i), symbol)) for i in company['insights']]
        macro = result['macro']['report']['findings']
        broken = [f for f, problems in zip(existing, issues) if problems]
        if broken:
            # Keep whole reviewed findings. Bring sources of an erroneous link
            # to the front even if they fell outside the first model batch.
            focus = {eid for f in broken for eid in f['evidence_ids']}
            def priority(finding):
                return -len(focus.intersection(finding['evidence_ids']))
            issuer.sort(key=priority)
            macro = sorted(macro, key=priority)
        evidence = synthesis_evidence(issuer, macro, result['sources'], settings)
        company['synthesis_selection_audit'] = evidence.pop('selection_audit', [])
        payload = {
            'as_of': now(), 'portfolio_as_of': (snapshot['as_of'] if held is not None else
                                                result.get('portfolio_context', {}).get('holdings_as_of')),
            'positions': [positions.get(symbol, {'symbol': symbol, 'price_quality': '저장한 근거 재검토'})],
            'asset_type': company.get('asset_type', 'company'),
            'compact_contract': True, **copy.deepcopy(evidence),
            'scope': '이 종목의 실패·인과 오류 연결만 복구. 기업·독립 거시 분석과 원자료는 보존.',
        }
        if company.get('macro_status') != 'ok':
            # This stage has already failed in the saved run. Start with the
            # bounded repair contract instead of repeating the original draft.
            payload['_selective_link_repair'] = True
            if company.get('macro_failure_code') == 'EMPTY_SYNTHESIS' or (
                not company.get('macro_audit') and any(note.startswith('통과한 주장이 없어')
                    for note in company.get('macro_warnings', []) if isinstance(note, str))
            ):
                payload['prior_empty_link'] = True
        print('[저장 보고서 연결 복구] ' + company['symbol'], flush=True)
        selected_ids = {s['id'] for s in payload['sources']}
        scoped = [f for f in broken if set(f['evidence_ids']) <= selected_ids]
        if not all(payload['source_groups'].values()) or (broken and not scoped):
            stage = failure('문맥 예산 내에서 기업·거시의 검토 통과 근거를 모두 확보하지 못했습니다.')
        elif scoped:
            try:
                draft = Report(summary='', findings=scoped,
                               conflicts=[], watchlist=[], limitations=[])
                diagnostic_draft = to_dict(draft)
                draft = repair_synthesis(model, 'synthesis', draft, payload)
                checked, audit = review_report(model, 'synthesis', draft, payload)
                stage = {'status': 'ok' if checked.findings else 'failed', 'report': to_dict(checked),
                         'quality_audit': audit, 'diagnostic_draft': {'verified': False, 'report': diagnostic_draft}}
            except Exception as exc:
                stage = failure('연결 복구/검토 실패 (' + type(exc).__name__ + ')')
        else:
            stage = safe_analyze(model, 'synthesis', payload)
        usage_limited = stage.get('failure_code') == CODEX_USAGE_LIMIT or codex_usage_limited(model, start_call)
        # Healthy linkages are not sent to the model again.
        healthy = [f for f, problems in zip(existing, issues) if not problems]
        reviewed_links = stage['report']['findings']
        if healthy:
            stage['report']['findings'] = copy.deepcopy(healthy) + reviewed_links
            stage['status'] = 'ok'
        stage['report']['findings'] = stage['report']['findings'][:max(2, len(existing))]
        before = {key: copy.deepcopy(company.get(key)) for key in LINK_FIELDS}
        company['macro_status'] = stage['status']
        company['macro_links'] = copy.deepcopy(stage['report']['findings'])
        # Review IDs refer to the original batch, before rejections and earlier repairs.
        healthy_digests = {finding_review_digest(Finding.model_validate(f)) for f in healthy}
        legacy_ids = {'F' + str(index) for index, problems in enumerate(issues) if not problems}
        kept_audit = [copy.deepcopy(a) for a in company.get('macro_audit', [])
                      if a.get('accepted') is True and
                      (a['finding_digest'] in healthy_digests if 'finding_digest' in a
                       else a.get('item_id') in legacy_ids)]
        for audit in stage.get('quality_audit', []):
            kept_audit.append({**copy.deepcopy(audit), 'item_id': 'REPAIR_' + audit['item_id']})
        company['macro_audit'] = kept_audit
        company['macro_warnings'] = list(stage['report'].get('limitations', []))
        company.pop('macro_failure_code', None)
        if company['macro_status'] != 'ok' and stage.get('failure_code'):
            company['macro_failure_code'] = stage['failure_code']
        method = (stage.get('diagnostic_draft') or {}).get('method')
        if method:
            company['macro_review_method'] = method
        repairs.append({'symbol': company['symbol'], 'previous': before,
                        'reasons': errors or ['이전 연결 검토 실패'],
                        'status': company['macro_status'], 'diagnostic_draft': stage.get('diagnostic_draft')})
        stages.append(stage)
    if not repairs and not issuer_repairs:
        return result
    if repaired_issuers:
        result['portfolio'] = aggregate([
            {'report': {'findings': [to_dict(as_finding(Insight.model_validate(i), c['symbol']))
                                     for i in c.get('insights', [])], 'conflicts': []}}
            for c in companies
        ])
        deep['quality'].update(verified_companies=sum(c['status'] == 'ok' for c in companies),
                               accepted_insights=sum(len(c.get('insights', [])) for c in companies),
                               reviewed_insights=sum(len(c.get('quality_audit', [])) for c in companies))
    result['synthesis'] = aggregate(stages)
    deep['quality']['linked_companies'] = sum(c['macro_status'] == 'ok' for c in companies)
    all_stages = bool(companies) and all(c['status'] == 'ok' and c['macro_status'] == 'ok' for c in companies)
    subset = deep.get('replay', {}).get('full_portfolio') is False
    remaining = [c['symbol'] for c in companies if c['status'] != 'ok' or c.get('macro_status') != 'ok'
                 or any(_issues(f, sources) for f in c.get('macro_links', []))]
    result['complete'] = all_stages and result['macro']['status'] == 'ok' and not subset and not remaining
    result['created_at'] = now()
    result['run_id'] = 'link-repair-' + result['created_at'].replace(':', '').replace('.', '')
    new_calls = copy.deepcopy(getattr(model, 'telemetry', [])[start_call:])
    deep.setdefault('model_calls', []).extend(new_calls)
    diagnostics = result.setdefault('diagnostics', {})
    # model_calls is cumulative history. Prices, budgets and response models
    # are specific to one run and may use different providers across repairs.
    source_budget = result.pop('budget', None)
    diagnostic_budget = diagnostics.pop('budget', None)
    deep['link_repair'] = {'at': result['created_at'], 'source_created_at': previous['created_at'],
        'source_run_id': previous.get('run_id'), 'repairs': repairs, 'issuer_repairs': issuer_repairs,
        'source_runtime': copy.deepcopy(previous.get('diagnostics', {}).get('runtime')),
        'usage_scope': 'link_repair', 'source_model': result.get('model'),
        'source_usage': result.get('usage') or diagnostics.get('usage') or deep.get('usage'),
        'source_budget': source_budget or diagnostic_budget,
        'remaining_symbols': remaining,
        'calls_added': len(new_calls), 'sources_recollected': False,
        'model': {'backend': getattr(model, 'backend', 'test-double'), 'model': getattr(model, 'model', 'test-double')},
        'preserved': ['completed issuer analysis', 'independent macro', 'sources', 'financial records', 'metrics',
                      'technical analysis', 'price history'],
        'provider_limit': CODEX_USAGE_LIMIT if usage_limited else None,
        'patch_sha256': hashlib.sha256(Path(__file__).with_name('remaining_fixes.py').read_bytes()).hexdigest()}
    diagnostics['runtime'] = runtime_info()
    attach_usage(result, model, new_calls)
    usage_note = '모델 사용량과 비용에는 이번 복구에서 기록한 호출만 포함됩니다.'
    if usage_note not in result.setdefault('warnings', []):
        result['warnings'].append(usage_note)
    # Refresh the cross-review diagnostic for every company whose
    # issuer analysis or macro link changed; a saved diagnostic from
    # before the repair would otherwise describe the old links.
    from research_cross_review import cross_review_diagnostic
    refreshed = {entry['symbol'] for entry in repairs} | repaired_issuers
    for company in companies:
        if company['symbol'] in refreshed:
            diagnostic = cross_review_diagnostic(
                company, result['macro'], deep.get('source_groups', {}), sources)
            company['cross_review_diagnostic'] = {
                key: diagnostic[key] for key in
                ('status', 'comparison_count', 'checked_links', 'rejected',
                 'empty_reasons')}
    # Runtime invariants protect the scope even if the implementation changes.
    # Link fields may change only for companies actually repaired.
    for old, new in zip(original['research_v2']['companies'], companies):
        preserved_keys = set(old)
        if old['symbol'] in refreshed:
            preserved_keys -= set(LINK_FIELDS)
        if old['symbol'] in repaired_issuers:
            preserved_keys -= set(ISSUER_FIELDS)
        if any(old[k] != new.get(k) for k in preserved_keys):
            raise ValueError('보존해야 하는 기업 분석이 변경되었습니다.')
    if original['macro'] != result['macro'] or original['sources'] != result['sources']:
        raise ValueError('보존해야 하는 거시 분석 또는 원자료가 변경되었습니다.')
    # Recompute the previous repair's scope diagnostic against this snapshot.
    prior_gap = previous['research_v2'].get('link_repair', {}).get('unreviewed_symbols')
    refresh_portfolio = repaired_issuers or (held is not None and prior_gap)
    record_section_status(result, preserve_stages=('macro',) if refresh_portfolio else ('macro', 'portfolio'))
    # Never carry over pre-repair coverage or apply old scenario weights to a new snapshot.
    from portfolio_review import attach_portfolio_review
    deep.pop('portfolio_review', None)
    if snapshot is not None:
        attach_portfolio_review(result, snapshot)
        if held is not None:
            _reconcile_scope(result, snapshot, held, known)
    validate_deep_result(deep, set(sources))
    return result


PAID_BACKENDS = ('openai', 'codex')


def resolve_backend(cli_backend=None, cli_model=None, confirm_paid=False, environ=None):
    """Backend/model for a repair run, from the operator only.

    The saved report's ``model`` metadata must never decide this: a
    report produced by a paid backend would otherwise silently re-arm
    paid calls on every repair. Defaults to the local backend; a paid
    backend (CLI or environment) needs ``--confirm-paid``.
    """
    environ = os.environ if environ is None else environ
    backend = cli_backend or environ.get('LLM_BACKEND') or 'ollama'
    model = cli_model or environ.get('LLM_MODEL') or (
        'qwen3:4b' if backend == 'ollama' else None)
    if backend in PAID_BACKENDS and not confirm_paid:
        raise ValueError(
            f'유료 백엔드({backend})로 복구하려면 --confirm-paid를 지정하세요. '
            '저장 보고서의 모델 메타데이터는 백엔드 결정에 사용하지 않습니다.')
    return backend, model


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', required=True, help='기존 data/reports/*.json')
    parser.add_argument('--holdings', required=True, help='기존 ../data/frozen_portfolio.json; 읽기만 수행')
    parser.add_argument('--output', default=str(Path(__file__).resolve().parent.parent / 'data' / 'link_repairs'))
    parser.add_argument('--symbols', nargs='+', help='지정하지 않으면 오류가 있는 종목만 자동 선택')
    parser.add_argument('--backend', choices=('ollama', 'openai', 'codex'),
                        help='기본값은 환경 LLM_BACKEND 또는 ollama. 보고서 메타데이터는 사용하지 않음')
    parser.add_argument('--model', help='기본값은 환경 LLM_MODEL 또는 백엔드 기본 모델')
    parser.add_argument('--confirm-paid', action='store_true',
                        help='유료 백엔드(openai/codex) 호출을 명시적으로 확인')
    args = parser.parse_args()
    report_path = Path(args.report).expanduser().resolve()
    output = Path(args.output).expanduser().resolve()
    load_env(Path(__file__).resolve().parent / '.env')
    from holdings_cache import research_snapshot
    from broker import value_snapshot
    from research_render import render_deep_report
    previous = json.loads(report_path.read_text(encoding='utf-8'))
    snapshot = value_snapshot(research_snapshot(Path(args.holdings).expanduser()))
    required = {c['symbol'] for c in previous['research_v2']['companies']}
    if not required <= {p['symbol'] for p in snapshot['positions']}:
        parser.error('저장 보고서의 종목을 모두 포함하는 보유 파일이 필요합니다.')
    try:
        backend, model_name = resolve_backend(args.backend, args.model,
                                              args.confirm_paid)
    except ValueError as exc:
        parser.error(str(exc))
    print(f'복구 백엔드: {backend}' + (f' / {model_name}' if model_name else '')
          + ' (저장 보고서 메타데이터와 무관하게 결정)', flush=True)
    model = Model(backend=backend, model=model_name) if model_name else Model(backend=backend)
    output.mkdir(parents=True, exist_ok=True)
    model.diagnostic_path = output / 'link_repair_calls.jsonl'
    repaired = repair_result(previous, model, symbols=args.symbols, snapshot=snapshot)
    if repaired == previous:
        print('선택한 범위에 재검토할 기업 분석이나 연결이 없습니다.')
        return 0
    name = 'links_' + repaired['created_at'].replace(':', '').replace('.', '').replace('+', '_')
    json_path = output / (name + '.json')
    if json_path == report_path:
        parser.error('원본 보고서를 덮어쓰지 않습니다.')
    md_path = output / (name + '.md')
    issuer_repaired = bool(repaired['research_v2']['link_repair']['issuer_repairs'])
    scope = '미완료 기업 분석과 기업·거시 연결을 재검토했습니다.' if issuer_repaired else '저장 보고서의 기업·거시 연결만 복구했습니다.'
    text = ('> ' + scope + ' 원자료 수집 회차: '
            + str(previous['created_at']) + '. 완료된 기업 분석·독립 거시 분석·원자료를 재사용했습니다.\n\n'
            + render_deep_report(repaired, snapshot))
    write_private(json_path, repaired)
    write_private(md_path, text)
    print('복구 보고서:', md_path)
    print('상태:', 'complete' if repaired['complete'] else 'partial')
    return 0 if repaired['complete'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
