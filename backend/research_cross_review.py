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


def _comparison(company, macro, groups, sources):
    if company.get('status') != 'ok' or company.get('macro_status') != 'ok' or macro.get('status') != 'ok':
        return []
    symbol = company['symbol']
    portfolio_ids, macro_ids = set(groups['portfolio']), set(groups['macro'])
    # Neither a global group ID nor a matching title is sufficient to bind a
    # filing to this holding. Do not treat an ID in both groups as two sources.
    issuer_ids = {eid for eid in (portfolio_ids - macro_ids) & sources.keys()
                  if isinstance(sources[eid].get('symbols'), list) and symbol in sources[eid]['symbols']}
    official = issuer_ids & set(company.get('source_ids', []))
    macro_ids -= portfolio_ids
    comparisons = {}
    for link in company['macro_links']:
        ids = link.get('evidence_ids') or []
        if (len(ids) < 2 or link.get('kind') != 'scenario'
                or not set(ids) <= issuer_ids | macro_ids
                or not _body_citations(link, company.get('macro_audit', []), sources)):
            continue
        # The compact contract places the two observations first. Any
        # further source is a counterexample, never a reason to join rows.
        left, right = ids[:2]
        if left not in official or right not in macro_ids:
            continue
        issuer, indicator = sources[left], sources[right]
        if issuer.get('kind') in ('financial_summary', 'calculation'):
            inputs = issuer.get('input_evidence_ids')
            if not inputs or not set(inputs) <= official or not all(
                    sources[key].get('kind') == 'financial' and sources[key].get('primary') is True
                    for key in inputs):
                continue
        elif issuer.get('kind') not in ('financial', 'filing_excerpt', 'fund_document') or issuer.get('primary') is not True:
            continue
        if (indicator.get('kind') != 'indicator' or indicator.get('symbols')
                or not source_json(indicator).get('observations')):
            continue
        observations = observation_choices([issuer, indicator])
        if len(observations) != 2:
            continue
        first, second = observations
        prefix = f"[{symbol}] 기업 관측: {first['text']}\n거시 관측: {second['text']}\n전달 경로: "
        if not link['claim'].startswith(prefix):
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
            if not theses or not analyses:
                continue
            rows = [('종목 · ' + i['title'], i['interpretation'], i['countercase'], i['monitor'], i['evidence_ids'])
                    for i in theses]
            rows += [('거시 · ' + f['subject'], f['claim'][len(macro_prefix):], f['counterpoint'],
                      f['revisit_when'], f['evidence_ids']) for f in analyses]
            comparisons[left, right] = rows
        comparisons[left, right].append(('조건부 연결', channel, link['counterpoint'], link['revisit_when'], ids))
    return list(comparisons.values())


def cross_review(company, macro, groups, sources):
    """An optional comparison must not block rendering older saved reports."""
    try:
        return _comparison(company, macro, groups, sources)
    except (KeyError, TypeError, ValueError, AttributeError):
        return []
