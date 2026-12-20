# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Explicit live-model check, plus pure per-section report diagnostics.

``probe_model`` (unchanged) checks only the live model's JSON transport.
Offline tests never invoke it.

``summarize_report`` / ``missing_items`` are new and purely diagnostic: given
a saved report dict (``reports/*.json`` shape), they compute per-section
status (completed/partial/failed + reason) and a flat missing-item list —
which companies failed, which macro links failed, which coverage topics are
unmet, and which model error codes caused stage failures. They make no
model or network calls, so they are safe to run on any saved report.

NOTE on the server boundary: ``server.report()`` currently allow-lists only
``('runtime', 'pipeline_error', 'model_calls')`` inside ``diagnostics``, so
a ``section_status``/``missing_items`` entry placed under ``diagnostics``
is stripped from API responses. The summary is therefore also returned as
a standalone dict (``write_report_diagnostics`` writes
``report_diagnostics.json`` next to the report) and mirrored under
``research_v2.section_status`` / ``research_v2.missing_items`` by
``research_runtime.collect_research``, which ``server.report()`` passes
through. Adding ``'section_status'`` and ``'missing_items'`` to the
``server.report()`` diagnostics allow-list is the remaining step to expose
them through ``/api/workspace``.
"""
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, ConfigDict
from common import now, request, write_private
from model_runtime import CODEX_USAGE_LIMIT, runtime_info


class ConnectionProbe(BaseModel):
    model_config=ConfigDict(extra='forbid')
    evidence_id:Literal['PROBE']
    message:Literal['연결 확인']


def probe_model(output):
    from agents import Model, error_code
    model=Model();output=Path(output)
    result={'at':now(),'runtime':runtime_info(),'backend':model.backend,'model':model.model,
            'scope':'실제 모델의 JSON 전송·형식 검증만 확인; 전체 리서치 정확도/완료 여부와 별개'}
    try:
        if model.backend=='ollama':
            version=request('http://127.0.0.1:11434/api/version',attempts=1,timeout=15)
            details=request('http://127.0.0.1:11434/api/show',body={'model':model.model},attempts=1,timeout=30)
            result['ollama_version']=version.get('version')
            result['model_capabilities']=details.get('capabilities')
            result['model_details']=details.get('details')
        model._generate('연결 확인이다. JSON 객체 하나만 반환한다.',
                        {'evidence_id':'PROBE','message':'연결 확인'},ConnectionProbe,'connection_probe')
        result['status']='ok'
    except Exception as exc:
        result.update(status='failed',error_code=error_code(exc))
    result['model_calls']=model.telemetry
    target=output/'model_probe.json';write_private(target,result)
    status = result.get('error_code', result['status'])
    print('실제 모델 JSON 연결 검사:',status,'/',target,flush=True)
    return 0 if result['status']=='ok' else 1


# ---------------------------------------------------------------------------
# Per-section report diagnostics (pure functions; no model/network calls)
# ---------------------------------------------------------------------------

def _stage_summary(stage):
    """Summarise one legacy ``{'status': 'ok'|'failed', 'report': ...}`` stage."""
    if not isinstance(stage, dict):
        return {'status': 'failed', 'reason': 'stage missing'}
    if stage.get('section_status') == 'partial':
        return {'status': 'partial', 'reason': stage.get('reason') or '일부 종목만 검토 통과'}
    if stage.get('status') == 'ok':
        findings = (stage.get('report') or {}).get('findings') or []
        return {'status': 'completed', 'findings': len(findings)}
    # The stage's own recorded cause, never limitations[0] (collection
    # context such as the holdings date is not a failure cause).
    reason = stage.get('reason')
    if not reason and stage.get('failure_code'):
        reason = '단계 실패 [' + str(stage['failure_code']) + ']'
    if not reason:
        limitations = ((stage.get('report') or {}).get('limitations') or [])
        reason = next((note for note in limitations if isinstance(note, str) and any(
            marker in note for marker in ('실패', '통과한 주장이 없어', '완료하지 못', '보류', '출처가 없습니다'))),
            'stage failed')
    return {'status': 'failed', 'reason': str(reason)}


def _model_error_codes(result):
    """Distinct model error codes from this run's telemetry, if present."""
    calls = []
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else None
    if deep is not None:
        calls = deep.get('model_calls') or []
    if not calls:
        calls = (result.get('diagnostics') or {}).get('model_calls') or []
    codes = []
    for event in calls:
        code = event.get('error_code') if isinstance(event, dict) else None
        if code and code not in codes:
            codes.append(code)
    return codes


def macro_link_failure_reason(warnings):
    """Prefer the actual failure message to context such as the holdings date."""
    prefixes = ('Codex 사용량 제한', '통과한 주장이 없어', '모델 호출 또는 근거 검토 실패', '문맥 예산 내',
                '해당 종목 또는 독립 거시 분석', '분석할 출처가 없습니다')
    return next((note for note in warnings or () if isinstance(note, str) and note.startswith(prefixes)),
                '연결 근거 부족 또는 검토 탈락')


def issuer_failure_reason(company):
    warnings = company.get('warnings') or ()
    if company.get('failure_code') == CODEX_USAGE_LIMIT or any(
        isinstance(note, str) and f'[{CODEX_USAGE_LIMIT}]' in note for note in warnings
    ):
        return 'Codex 사용량 제한으로 기업 분석 또는 원문 검토를 마치지 못했습니다.'
    return next((note for note in warnings if isinstance(note, str) and note.startswith(
        ('심층 생성/근거 검토 실패', '시세·공시 접수 목록만으로'))),
        '검토를 통과한 기업 논점이 없습니다.')


def missing_items(result):
    """Flat list of what is missing and why: ``{'section', 'symbol'?, 'reason'}``.

    Covers: empty collection bundles, failed macro/synthesis stages, failed
    companies, failed macro links, unmet coverage topics, and missing
    technical analysis. A report with no missing items is complete.
    """
    items = []
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else None
    diagnostics = result.get('diagnostics') or {}
    if isinstance(diagnostics.get('missing_items'), list):
        items.extend(entry for entry in diagnostics['missing_items'] if isinstance(entry, dict))
        return items
    if diagnostics.get('pipeline_error'):
        items.append({'section': 'pipeline',
                      'reason': '분석 파이프라인 구조 검증 실패 (' + str(diagnostics['pipeline_error']) + '); 수집 출처는 보존됨'})
    if not result.get('sources'):
        items.append({'section': 'collection', 'reason': '수집된 출처 없음'})
    for key in ('macro', 'synthesis'):
        summary = _stage_summary(result.get(key))
        if summary['status'] != 'completed':
            items.append({'section': key, 'reason': summary.get('reason', key + ' stage failed')})
    if deep is not None:
        for company in deep.get('companies', []):
            symbol = company.get('symbol', '')
            if company.get('status') != 'ok':
                items.append({'section': 'company', 'symbol': symbol,
                              'reason': '기업 분석 실패: ' + issuer_failure_reason(company)})
            if company.get('macro_status') != 'ok':
                items.append({'section': 'macro_link', 'symbol': symbol,
                              'reason': '거시 연결 실패: ' + macro_link_failure_reason(company.get('macro_warnings'))})
            for row in company.get('coverage', []):
                if row.get('status') != '검토 통과':
                    items.append({'section': 'coverage', 'symbol': symbol,
                                  'reason': '미충족 주제: ' + str(row.get('label', row.get('topic', ''))) +
                                            ' (' + str(row.get('reason', row.get('status', ''))) + ')'})
    technical = result.get('technical_analysis')
    if isinstance(technical, dict):
        for symbol, value in technical.items():
            if isinstance(value, dict) and value.get('status') != 'ok':
                items.append({'section': 'technical_analysis', 'symbol': symbol,
                              'reason': str(value.get('reason', 'missing'))})
    return items


def summarize_report(result):
    """Per-section diagnostics for one saved report dict.

    Returns ``{'complete', 'sections', 'companies', 'missing_items',
    'model_error_codes', 'quality'}``. ``sections`` maps each section name
    to ``{'status': 'completed'|'partial'|'failed', ...}`` with a short
    ``reason`` whenever it is not completed. This never relabels a partial
    report as complete: ``complete`` is copied from the report itself.
    """
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else None
    companies = []
    if deep is not None:
        for company in deep.get('companies', []):
            unmet = [str(row.get('label', row.get('topic', ''))) for row in company.get('coverage', [])
                     if row.get('status') != '검토 통과']
            companies.append({'symbol': company.get('symbol', ''),
                              'status': 'completed' if company.get('status') == 'ok' else 'failed',
                              'macro_status': 'completed' if company.get('macro_status') == 'ok' else 'failed',
                              'insights': len(company.get('insights', [])),
                              'macro_links': len(company.get('macro_links', [])),
                              'unmet_topics': unmet})
    company_status = ('completed' if companies and all(
        c['status'] == 'completed' for c in companies)
        else 'partial' if any(c['status'] == 'completed' for c in companies) else 'failed')
    technical = result.get('technical_analysis')
    if isinstance(technical, dict) and technical:
        missing_tech = sorted(s for s, v in technical.items()
                              if isinstance(v, dict) and v.get('status') != 'ok')
        done_tech = sorted(s for s, v in technical.items()
                           if isinstance(v, dict) and v.get('status') == 'ok')
        tech_status = ('completed' if not missing_tech else
                       'failed' if not done_tech else 'partial')
    else:
        missing_tech, done_tech, tech_status = [], [], 'failed'
    sections = {
        'collection': {'status': 'completed' if result.get('sources') else 'failed',
                       'sources': len(result.get('sources') or [])},
        'macro': _stage_summary(result.get('macro')),
        'companies': {'status': company_status, 'count': len(companies)},
        'synthesis': _stage_summary(result.get('synthesis')),
        'technical_analysis': {'status': tech_status,
                               'completed_symbols': done_tech, 'missing_symbols': missing_tech},
    }
    if isinstance(result.get('section_status'), dict):
        sections.update(result['section_status'])
    quality = (deep or {}).get('quality') if deep is not None else None
    return {'at': now(),
            # complete=True must not coexist with partial reasons or a
            # preliminary save, including in older saved reports.
            'complete': bool(result.get('complete')) and not result.get('partial_reasons')
                        and not result.get('preliminary'),
            'partial_reasons': list(result.get('partial_reasons', [])),
            'preliminary': bool(result.get('preliminary')),
            'usage': result.get('usage'),
            'run_id': result.get('run_id'),
            'created_at': result.get('created_at'),
            'sections': sections,
            'companies': companies,
            'missing_items': missing_items(result),
            'model_error_codes': _model_error_codes(result),
            'quality': quality}


def write_report_diagnostics(result, output):
    """Write ``summarize_report(result)`` as ``report_diagnostics.json``.

    Returns the written path. The file sits next to the report so a partial
    run can be diagnosed without re-running the model.
    """
    output = Path(output)
    summary = summarize_report(result)
    target = output / 'report_diagnostics.json'
    write_private(target, summary)
    print('보고서 섹션 진단:', 'complete' if summary['complete'] else 'partial',
          '· 누락', len(summary['missing_items']), '건 ·', target, flush=True)
    return target
