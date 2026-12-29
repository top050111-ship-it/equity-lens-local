# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Align published findings on their original observations, without new model calls."""
from __future__ import annotations

from agents import Finding, finding_review_digest
from deep_research import Insight, as_finding
from evidence_grounding import observation_choices, source_json


def _body_citations(item, audit, sources, *, symbol=None):
    """Require a single accepting review covering the same set of source bodies.

    Review item numbers belong to a particular filtered batch. They are not
    indices into the final findings after repairs and deduplication.
    """
    ids = item.get('evidence_ids') or []
    if not ids or not set(ids) <= sources.keys():
        return False
    try:
        finding = (as_finding(Insight.model_validate(item), symbol) if symbol
                   else Finding.model_validate(item))
    except ValueError:
        return False
    digest = finding_review_digest(finding)
    for entry in audit:
        if entry.get('accepted') is not True or entry.get('finding_digest') != digest:
            continue
        quotes = entry.get('quotes') or []
        if {q.get('evidence_id') for q in quotes} != set(ids):
            continue
        covered = {q['evidence_id'] for q in quotes
                   if q.get('field') == 'content' and len((q.get('quote') or '').strip()) >= 4
                   and q['quote'] in sources[q['evidence_id']].get('content', '')}
        if covered == set(ids):
            return True
    return False


def _issuer_observation(item, key, sources):
    # The cloud contract appends a counter-evidence ID *after* the facts.
    # Only IDs which actually contributed to the restored observation count.
    choices = observation_choices([sources[eid] for eid in item['evidence_ids']])
    for count in range(1, len(choices) + 1):
        if ' '.join(c['text'] for c in choices[:count]) == item.get('observation'):
            return any(c['evidence_id'] == key for c in choices[:count])
    return False


_REASON_TEXT = {
    'stage_not_ok': '종목·거시 연결·거시 분석 중 검토를 통과하지 못한 단계가 있어 대조할 수 없습니다.',
    'issuer_stage_not_ok': '종목 분석이 검토를 통과하지 못해 대조할 수 없습니다.',
    'macro_link_stage_not_ok': '기업·거시 연결이 검토를 통과하지 못해 대조할 수 없습니다.',
    'macro_stage_not_ok': '독립 거시 분석이 검토를 통과하지 못해 대조할 수 없습니다.',
    'source_groups_missing': '기업·거시 출처 그룹 정보가 없어 같은 관측을 대조할 수 없습니다.',
    'no_macro_links': '검토를 통과한 기업·거시 연결 논점이 없어 대조할 대상이 없습니다.',
    'insufficient_evidence': '연결 논점이 기업·거시 근거를 각각 인용하지 않았습니다.',
    'not_scenario': '연결 논점이 조건부 시나리오 형식이 아닙니다.',
    'evidence_outside_groups': '연결 논점의 근거가 이 종목·거시 출처 그룹 밖에 있습니다.',
    'body_citation_unverified': '연결 논점의 본문 인용이 검토 기록으로 확인되지 않습니다(구 보고서의 digest 부재 포함).',
    'issuer_not_official': '기업 관측이 이 종목의 공식 primary 자료로 확인되지 않습니다.',
    'macro_not_indicator': '거시 관측이 종목과 분리된 지표 시계열로 확인되지 않습니다.',
    'observation_mismatch': '기업·거시 관측 문장을 원자료에서 그대로 복원할 수 없습니다.',
    'claim_prefix_mismatch': '연결 논점의 관측 문장이 종목·거시 관측과 정확히 일치하지 않습니다.',
    'no_issuer_thesis': '같은 기업 관측을 사용한 검토 통과 종목 논점이 없습니다.',
    'no_macro_analysis': '같은 거시 관측을 사용한 검토 통과 거시 논점이 없습니다.',
    'invalid_structure': '저장된 보고서 구조가 대조에 필요한 형식이 아닙니다.',
}


def _rejected(rejected, index, code):
    rejected.append({'link_index': index, 'reason_code': code,
                     'reason': _REASON_TEXT[code]})


def _comparison(company, macro, groups, sources):
    """Return ``(comparisons, rejected)``; matching rules are unchanged."""
    rejected = []
    # Attribute the empty result to the stage that actually failed,
    # in pipeline order, before blaming missing source groups.
    if company.get('status') != 'ok':
        _rejected(rejected, None, 'issuer_stage_not_ok')
        return [], rejected
    if company.get('macro_status') != 'ok':
        _rejected(rejected, None, 'macro_link_stage_not_ok')
        return [], rejected
    if macro.get('status') != 'ok':
        _rejected(rejected, None, 'macro_stage_not_ok')
        return [], rejected
    if not isinstance(groups, dict) or not groups.get('portfolio') or not groups.get('macro'):
        _rejected(rejected, None, 'source_groups_missing')
        return [], rejected
    if not company.get('macro_links'):
        _rejected(rejected, None, 'no_macro_links')
        return [], rejected
    symbol = company['symbol']
    portfolio_ids, macro_ids = set(groups['portfolio']), set(groups['macro'])
    # Neither a global group ID nor a matching title is sufficient to bind a
    # filing to this holding. Do not treat an ID in both groups as two sources.
    issuer_ids = {eid for eid in (portfolio_ids - macro_ids) & sources.keys()
                  if isinstance(sources[eid].get('symbols'), list) and symbol in sources[eid]['symbols']}
    official = issuer_ids & set(company.get('source_ids', []))
    macro_ids -= portfolio_ids
    comparisons = {}
    for index, link in enumerate(company['macro_links']):
        ids = link.get('evidence_ids') or []
        if len(ids) < 2:
            _rejected(rejected, index, 'insufficient_evidence')
            continue
        if link.get('kind') != 'scenario':
            _rejected(rejected, index, 'not_scenario')
            continue
        if not set(ids) <= issuer_ids | macro_ids:
            _rejected(rejected, index, 'evidence_outside_groups')
            continue
        # The compact contract places the two observations first. Any
        # further source is a counterexample, never a reason to join rows.
        # Name the side that is wrong instead of a generic group error,
        # and check source nature before body citations so a link that
        # fails both is attributed to its actual source problem.
        left, right = ids[:2]
        if left not in official:
            _rejected(rejected, index, 'issuer_not_official')
            continue
        if right not in macro_ids:
            _rejected(rejected, index, 'macro_not_indicator')
            continue
        issuer, indicator = sources[left], sources[right]
        if issuer.get('kind') in ('financial_summary', 'calculation'):
            inputs = issuer.get('input_evidence_ids')
            if not inputs or not set(inputs) <= official or not all(
                    sources[key].get('kind') == 'financial' and sources[key].get('primary') is True
                    for key in inputs):
                _rejected(rejected, index, 'issuer_not_official')
                continue
        elif issuer.get('kind') not in ('financial', 'filing_excerpt', 'fund_document') or issuer.get('primary') is not True:
            _rejected(rejected, index, 'issuer_not_official')
            continue
        if (indicator.get('kind') != 'indicator' or indicator.get('symbols')
                or not source_json(indicator).get('observations')):
            _rejected(rejected, index, 'macro_not_indicator')
            continue
        if not _body_citations(link, company.get('macro_audit', []), sources):
            _rejected(rejected, index, 'body_citation_unverified')
            continue
        observations = observation_choices([issuer, indicator])
        if len(observations) != 2:
            _rejected(rejected, index, 'observation_mismatch')
            continue
        first, second = observations
        prefix = f"[{symbol}] 기업 관측: {first['text']}\n거시 관측: {second['text']}\n전달 경로: "
        if not link['claim'].startswith(prefix):
            _rejected(rejected, index, 'claim_prefix_mismatch')
            continue
        channel = link['claim'][len(prefix):].replace('\n시간축: ', ' · ')
        macro_prefix = second['text'] + '\n조건부 해석: '
        if (left, right) not in comparisons:
            theses = [item for item in company['insights']
                      if set(item['evidence_ids']) <= issuer_ids and left in item['evidence_ids']
                      and _body_citations(item, company.get('quality_audit', []), sources, symbol=symbol)
                      and _issuer_observation(item, left, sources)]
            analyses = [item for item in macro['report']['findings']
                        if item['evidence_ids'] == [right] and item['claim'].startswith(macro_prefix)
                        and _body_citations(item, macro.get('quality_audit', []), sources)]
            if not theses:
                _rejected(rejected, index, 'no_issuer_thesis')
                continue
            if not analyses:
                _rejected(rejected, index, 'no_macro_analysis')
                continue
            rows = [('종목 · ' + i['title'], i['interpretation'], i['countercase'], i['monitor'], i['evidence_ids'])
                    for i in theses]
            rows += [('거시 · ' + f['subject'], f['claim'][len(macro_prefix):], f['counterpoint'],
                      f['revisit_when'], f['evidence_ids']) for f in analyses]
            comparisons[left, right] = rows
        comparisons[left, right].append(('조건부 연결', channel, link['counterpoint'], link['revisit_when'], ids))
    return list(comparisons.values()), rejected


def cross_review_diagnostic(company, macro, groups, sources):
    """Comparisons plus why the comparison is empty, when it is.

    An empty cross-review is a diagnostic outcome, not a silent gap:
    every rejected link records a stable reason code and a plain
    explanation.  Rendering older saved reports must not block, so
    malformed structure degrades to ``invalid_structure``.
    """
    try:
        comparisons, rejected = _comparison(company, macro, groups, sources)
    except (KeyError, TypeError, ValueError, AttributeError):
        comparisons, rejected = [], [{'link_index': None,
                                      'reason_code': 'invalid_structure',
                                      'reason': _REASON_TEXT['invalid_structure']}]
    empty_reasons = list(dict.fromkeys(entry['reason'] for entry in rejected))
    return {'status': 'ok' if comparisons else 'empty',
            'comparisons': comparisons,
            'comparison_count': len(comparisons),
            'checked_links': len(company.get('macro_links') or [])
                             if isinstance(company, dict) else 0,
            'rejected': rejected,
            'empty_reasons': [] if comparisons else empty_reasons}


def cross_review(company, macro, groups, sources):
    """Backward-compatible comparisons-only view of the diagnostic."""
    return cross_review_diagnostic(company, macro, groups, sources)['comparisons']
