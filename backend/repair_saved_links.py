#!/usr/bin/env python3
# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recheck failed issuer analysis and company–macro links using a saved report."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path

from agents import Model, Report, failure, rebuild_summary, review_report, safe_analyze, to_dict
from broker import analysis_positions
from common import now, load_env, write_private
from deep_research import Insight, aggregate, analyze_issuer, as_finding, research_settings, validate_deep_result
from remaining_fixes import linkage_issues, repair_synthesis
from model_runtime import CODEX_USAGE_LIMIT, codex_usage_limited, runtime_info
from research_runtime import record_section_status

ISSUER_FIELDS = ('insights', 'quality_audit', 'source_budget', 'analyzed_source_ids',
                 'status', 'diagnostic_draft', 'coverage', 'warnings', 'failure_code')
LINK_FIELDS = ('macro_status', 'macro_links', 'macro_audit', 'macro_warnings',
               'macro_failure_code', 'macro_review_method')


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
        errors = [reason for f in existing for reason in _issues(f, sources)]
        needs_repair = company.get('macro_status') != 'ok' or bool(errors)
        if symbol not in selected or not needs_repair or company['status'] != 'ok' or usage_limited:
            stages.append(_saved_link_stage(company))
            continue
        links = 4 if settings['profile'] == 'openai' else 2
        issuer = [to_dict(as_finding(Insight.model_validate(i), symbol)) for i in company['insights'][:links]]
        macro = result['macro']['report']['findings'][:links]
        p_ids = {e for f in issuer for e in f['evidence_ids']}
        m_ids = {e for f in macro for e in f['evidence_ids']}
        payload = {
            'as_of': now(), 'portfolio_as_of': result.get('portfolio_context', {}).get('holdings_as_of'),
            'positions': [positions.get(symbol, {'symbol': symbol, 'price_quality': '저장한 근거 재검토'})],
            'asset_type': company.get('asset_type', 'company'),
            'compact_contract': True, 'portfolio_agent': {'findings': issuer}, 'macro_agent': {'findings': macro},
            'sources': [copy.deepcopy(s) for s in result['sources'] if s['id'] in p_ids | m_ids],
            'source_groups': {'portfolio': sorted(p_ids), 'macro': sorted(m_ids)}, 'warnings': [],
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
        if not p_ids or not m_ids:
            stage = failure('기업·거시의 검토 통과 근거 부족')
        elif existing and errors:
            try:
                draft = Report(summary='', findings=[f for f in existing if _issues(f, sources)],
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
        healthy = [f for f in existing if not _issues(f, sources)]
        reviewed_links = stage['report']['findings']
        if healthy:
            stage['report']['findings'] = copy.deepcopy(healthy) + reviewed_links
            stage['status'] = 'ok'
        stage['report']['findings'] = stage['report']['findings'][:max(2, len(existing))]
        before = {key: copy.deepcopy(company.get(key)) for key in LINK_FIELDS}
        company['macro_status'] = stage['status']
        company['macro_links'] = copy.deepcopy(stage['report']['findings'])
        healthy_ids = {'F' + str(index) for index, f in enumerate(existing) if not _issues(f, sources)}
        kept_audit = [copy.deepcopy(a) for a in company.get('macro_audit', []) if a.get('item_id') in healthy_ids]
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
    deep['link_repair'] = {'at': result['created_at'], 'source_created_at': previous['created_at'],
        'source_run_id': previous.get('run_id'), 'repairs': repairs, 'issuer_repairs': issuer_repairs,
        'source_runtime': copy.deepcopy(previous.get('diagnostics', {}).get('runtime')),
        'remaining_symbols': remaining,
        'calls_added': len(new_calls), 'sources_recollected': False,
        'model': {'backend': getattr(model, 'backend', 'test-double'), 'model': getattr(model, 'model', 'test-double')},
        'preserved': ['completed issuer analysis', 'independent macro', 'sources', 'financial records', 'metrics',
                      'technical analysis', 'price history'],
        'provider_limit': CODEX_USAGE_LIMIT if usage_limited else None,
        'patch_sha256': hashlib.sha256(Path(__file__).with_name('remaining_fixes.py').read_bytes()).hexdigest()}
    result.setdefault('diagnostics', {})['runtime'] = runtime_info()
    # Runtime invariants protect the scope even if the implementation changes.
    for old, new in zip(original['research_v2']['companies'], companies):
        preserved_keys = set(old) - set(LINK_FIELDS)
        if old['symbol'] in repaired_issuers:
            preserved_keys -= set(ISSUER_FIELDS)
        if any(old[k] != new[k] for k in preserved_keys):
            raise ValueError('보존해야 하는 기업 분석이 변경되었습니다.')
    if original['macro'] != result['macro'] or original['sources'] != result['sources']:
        raise ValueError('보존해야 하는 거시 분석 또는 원자료가 변경되었습니다.')
    record_section_status(result, preserve_stages=('macro',) if repaired_issuers else ('macro', 'portfolio'))
    # Never carry over pre-repair coverage or apply old scenario weights to a new snapshot.
    from portfolio_review import attach_portfolio_review
    deep.pop('portfolio_review', None)
    if snapshot is not None:
        attach_portfolio_review(result, snapshot)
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
