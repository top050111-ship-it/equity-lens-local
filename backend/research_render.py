# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Detailed Markdown output with financial tables, missing-topic checklist and audit trail."""
from __future__ import annotations
from common import decimal, now, write_private
from datetime import date
from financials import LABELS, comparable_period, form_mismatch_note
from deep_research import TOPIC_LABELS
import json
import re
from evidence_grounding import observation_choices, source_json, FRED_LABELS
from portfolio_scenarios import rolling_scenario


def esc(value):
    return str(value if value is not None else '').replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('|','\\|').replace('[','\\[').replace(']','\\]').replace('\n',' ')


def amount(value):
    try:
        v=decimal(value)
        if v==v.to_integral_value():return f'{v:,.0f}'
        return f'{v:,.2f}'
    except ValueError:return esc(value)


def period_name(row):
    labels = {'annual':'연간','quarter':'단일분기','instant':'기말 시점','ytd':'누적'}
    if row.get('basis') == 'ytd' and row.get('start') and row.get('end'):
        days = (date.fromisoformat(row['end'])-date.fromisoformat(row['start'])).days+1
        if 150 <= days <= 205:
            return '반기 누적'
        if 240 <= days <= 300:
            return '9개월 누적'
    return labels.get(row.get('basis'),row.get('basis',''))


def evidence_ref(eid):
    return '['+eid+'](#'+eid.lower()+')'


def source_nature(source):
    """Plain label for what a cited source actually is, incl. primary status.

    A claim citing a filing body, a filing index title, a news summary
    and a code calculation must not look equally grounded, so the label
    travels next to the citation wherever a claim is printed.  The
    content scope wins over the kind: a title/summary-only excerpt is
    never labelled a body excerpt, and a user-supplied URL is never
    labelled official primary material.
    """
    if not isinstance(source, dict):
        return '출처 성격 미확인 · primary 미확인'
    kind = source.get('kind')
    scope = str(source.get('content_scope') or '')
    provider = str(source.get('provider') or '').strip()
    primary = source.get('primary')
    user_supplied = '사용자 지정' in provider
    primary_label = ('primary 미확인(사용자 지정 URL)' if user_supplied
                     else 'primary' if primary is True
                     else 'non-primary' if primary is False else 'primary 미표시')
    official_provider = provider.upper().startswith(('SEC', 'DART', 'FRED')) \
        or '공식' in provider
    if kind == 'filing_index' or '접수 사실만' in scope:
        label = '공식 공시 접수 목록(제목·접수 사실만, 본문 아님)'
    elif '제목·요약' in scope or kind == 'news':
        label = '보도·RSS 제목 요약(원문 미확인)'
    elif user_supplied:
        label = '사용자 지정 URL 발췌(공식 여부 미확인)'
    elif kind == 'filing_excerpt':
        label = ('공식 공시·회사 발표 본문 발췌' if official_provider
                 or primary is True else '공시·문서 본문 발췌(공급처 미확인)')
    elif kind == 'fund_document':
        label = '공식 상품 문서' if official_provider or primary is True \
            else '상품 문서(공급처 미확인)'
    elif (kind == 'financial' and primary is True and official_provider
          and (source.get('source_kind') == 'official_interim_table'
               or '공식 6-K 미감사 연결 중간재무표' in scope)):
        label = '공식 공시 중간재무표 수치'
    elif kind == 'financial':
        label = '공식 재무 API 수치' if official_provider or primary is True \
            else '재무 수치(공급처 미확인)'
    elif kind == 'financial_summary':
        label = '공식 재무 재배열 요약'
    elif kind == 'calculation':
        label = '코드 계산(공식 발표 지표 아님)'
    elif kind == 'indicator':
        label = '공식 지표 시계열' if official_provider else '지표 시계열(공급처 미확인)'
    elif kind == 'quote':
        label = '시세 관측'
    else:
        label = '출처 성격 미확인'
    label += ' · ' + primary_label
    if provider:
        label += ' · 공급처 ' + provider
    return label


def evidence_refs(eids, sources_by_id=None):
    """Citation links annotated with each source's nature.

    A citation whose source cannot be found is labelled unconfirmed
    rather than printed bare, which would look as grounded as a
    verified primary citation.
    """
    refs = []
    for eid in eids or []:
        source = (sources_by_id or {}).get(eid)
        refs.append(evidence_ref(eid) + ' (' + esc(source_nature(source)) + ')')
    return ', '.join(refs)


IMPACT_LABELS = {'positive': '긍정적일 가능성(조건부)', 'negative': '부정적일 가능성(조건부)',
                 'mixed': '방향이 엇갈림(조건부)', 'uncertain': '불확실'}


def _first_sentence(text, limit=220):
    """First sentence, truncated only at a sentence/word boundary."""
    message = re.sub(r'\s+', ' ', str(text or '')).strip()
    if len(message) <= limit:
        return message
    first = re.split(r'(?<=[.!?。])\s+', message, maxsplit=1)[0]
    if len(first) <= limit:
        return first
    window = message[:limit]
    boundaries = [m.end() for m in re.finditer(r'[.!?。](?=\s|$)', window)]
    if boundaries:
        return window[:boundaries[-1]].rstrip()
    cut = window.rfind(' ')
    return (window[:cut].rstrip() if cut > 0 else window.rstrip()) + '…'


def _insight_confidence(item, sources_by_id=None):
    """(confidence, best source strength) for one insight."""
    from agents import evidence_confidence, source_strength
    cited = [(sources_by_id or {}).get(eid)
             for eid in item.get('evidence_ids', [])]
    cited = [source for source in cited if isinstance(source, dict)]
    if cited:
        confidence = evidence_confidence(item.get('kind'), cited)[0]
        strength = max(source_strength(source)[0] for source in cited)
    else:
        confidence = item.get('confidence') or 'low'
        strength = 0
    return confidence, strength


def _ranked_insights(c, sources_by_id=None):
    """Core-judgment order: facts, confidence and source strength first.

    A low-confidence downside claim no longer outranks a corroborated
    fact just for being negative; impact direction breaks ties after
    evidence quality.
    """
    kind_rank = {'fact': 0, 'inference': 1, 'scenario': 2}
    impact_rank = {'negative': 0, 'mixed': 1, 'positive': 2, 'uncertain': 3}
    confidence_rank = {'high': 0, 'medium': 1, 'low': 2}

    def key(pair):
        index, item = pair
        confidence, strength = _insight_confidence(item, sources_by_id)
        return (kind_rank.get(item.get('kind'), 3),
                confidence_rank.get(confidence, 3), -strength,
                impact_rank.get(item.get('impact'), 4), index)

    return sorted(enumerate(c.get('insights', [])), key=key)


def conclusion_text(c, sources_by_id=None, macro=None, collection=None):
    """Evidence-based core judgment per company, without a recommendation.

    Synthesises the reviewed insights themselves — topic, interpretation,
    conditional impact, strongest countercase and next check — instead
    of only counting them, and keeps the coverage limits explicit.
    """
    insights = c.get('insights', [])
    missing = [row['label'] for row in c.get('coverage', []) if row.get('status') != '검토 통과']
    if c.get('status') != 'ok' or not insights:
        text = '검토를 통과한 논점이 없어 결론을 내릴 수 없습니다. 아래 누락 항목의 자료가 확보되면 다시 검토합니다.'
        if missing:
            text += f' 미충족 주제 {len(missing)}개({", ".join(missing)})의 자료가 필요합니다.'
        return text
    ranked = [item for _index, item in _ranked_insights(c, sources_by_id)]
    impacts = {}
    for item in insights:
        impacts[item.get('impact', 'uncertain')] = impacts.get(item.get('impact', 'uncertain'), 0) + 1
    balance = ' · '.join(f"{IMPACT_LABELS.get(key, key)} {count}개"
                         for key, count in sorted(impacts.items()))
    parts = [f'핵심 판단은 검토 통과 논점 {len(insights)}개({balance})에 근거한 조건부 해석이며, '
             '매수·매도 권고가 아닙니다.']
    for item in ranked[:3]:
        topic = TOPIC_LABELS.get(item.get('topic'), item.get('topic', ''))
        judgment = _first_sentence(item.get('interpretation') or item.get('observation'))
        if judgment:
            confidence, _strength = _insight_confidence(item, sources_by_id)
            parts.append(f"{topic}: {judgment} "
                         f"({IMPACT_LABELS.get(item.get('impact'), '불확실')} · "
                         f"신뢰도 {confidence})")
    counter = next((_first_sentence(item.get('countercase'), 180)
                    for item in ranked if item.get('countercase')), '')
    if counter:
        parts.append('가장 중요한 반대 설명: ' + counter)
    monitor = next((_first_sentence(item.get('monitor'), 180)
                    for item in ranked if item.get('monitor')), '')
    if monitor:
        parts.append('다음 확인: ' + monitor)
    links = c.get('macro_links', [])
    if links:
        parts.append(f'기업·거시 조건부 연결 {len(links)}개가 함께 검토됐으나, '
                     '전달 조건이 성립할 때의 가능성일 뿐 실현된 영향이 아닙니다.')
    elif c.get('macro_failure_code') == 'EMPTY_SYNTHESIS':
        parts.append('기업·거시 연결을 시도했으나 연결 근거가 확인되지 않아 '
                     '거시 영향은 이 결론에 반영되지 않았습니다.')
    elif c.get('macro_status') not in (None, 'ok'):
        parts.append('기업·거시 연결이 검토를 통과하지 못해 거시 영향은 '
                     '이 결론에 반영되지 않았습니다.')
    # A failed/partial macro collection limits the conclusion even
    # when the issuer side is complete.
    macro_gaps = [entry for entry in (collection or {}).get('entries', [])
                  if isinstance(entry, dict) and entry.get('scope') == 'macro'
                  and entry.get('status') != 'success']
    if macro is not None and macro.get('status') != 'ok':
        parts.append('독립 거시 분석이 완료되지 않아 거시 조건은 결론의 '
                     '범위에서 제외됐습니다.')
    elif macro_gaps:
        parts.append(f'거시 자료 수집이 부분 완료·실패한 항목 {len(macro_gaps)}건이 있어 '
                     '확보되지 않은 거시 자료가 결론을 바꿀 수 있습니다.')
    if missing:
        parts.append(f'미충족 주제 {len(missing)}개({", ".join(missing)})가 있어 결론의 범위가 제한됩니다.')
    collection_gaps = [entry for entry in c.get('collection_status', [])
                       if isinstance(entry, dict) and entry.get('status') != 'success']
    if collection_gaps:
        parts.append(f"수집이 부분 완료·실패한 항목 {len(collection_gaps)}건이 있어 "
                     '확보되지 않은 자료가 결론을 바꿀 수 있습니다.')
    return ' '.join(parts)


def conclusion_lines(c, sources_by_id=None, macro=None, collection=None):
    """Conclusion with annotated citations next to each core judgment."""
    insights = c.get('insights', [])
    text = conclusion_text(c, sources_by_id, macro=macro, collection=collection)
    if c.get('status') != 'ok' or not insights:
        return [esc(text), '']
    lines = [esc(text), '']
    for _index, item in _ranked_insights(c, sources_by_id)[:3]:
        topic = TOPIC_LABELS.get(item.get('topic'), item.get('topic', ''))
        lines.append('- ' + esc(topic) + ' · ' + esc(item.get('title', '')) + ' — 근거: '
                     + evidence_refs(item.get('evidence_ids', []), sources_by_id))
    return lines + ['']


def recheck_conditions(c):
    """Deduplicated re-check conditions from accepted insights and macro links.

    Exact and near-duplicate wordings collapse to the first occurrence;
    conditions differing in numbers or direction are kept separate.
    """
    from agents import deduplicate_texts
    values = [item['monitor'] for item in c.get('insights', []) if item.get('monitor')]
    values += [f['revisit_when'] for f in c.get('macro_links', []) if f.get('revisit_when')]
    return deduplicate_texts(values)

def update_changes(result,output,*,persist=True):
    deep=result.get('research_v2')
    if not deep:return
    state_path=output/'research_previous.json'
    try:previous=json.loads(state_path.read_text())
    except (OSError,ValueError):previous=None
    if not isinstance(previous,dict) or not isinstance(previous.get('events'),list) or any(not isinstance(x,str) for x in previous.get('events',[])):
        previous=None
    current={s.get('event_key') for s in result['sources'] if s.get('event_key')}
    old=set(previous.get('events',[])) if previous else set()
    deep['changes']={'previous_run':previous.get('at') if previous else None,
        'new_event_keys':sorted(current-old) if previous else [],
        'note':'이전에 저장된 수집 이력에 없는 공시 식별자. 분석 성공·중요도 판단과는 별개.' if previous else '첫 실행으로 전회 대비 변화 판정 불가'}
    # Do not erase a useful comparison baseline after a total collection failure.
    state={'at':result['created_at'],'events':sorted(current|old)[-5000:]} if current else None
    if state and persist:write_private(state_path,state)
    return state


def _scenario_cell(method, status):
    if method['status'] != 'ok':
        label = {'insufficient_history': '이력 부족', 'insufficient_windows': '표본 부족'}.get(method['status'])
        label = label or {'disabled': '꺼짐', 'pending': '조회 중'}.get(status, '계산 불가')
        return label + (' · ' + esc(method['reason']) if method.get('reason') else '')
    return (f"중앙값 {method['median']:.2%} · P10 {method['p10']:.2%} · P90 {method['p90']:.2%}"
            f" · 과거 구간 중 손실 비율 {method['loss_frequency']:.2%} ({method['sample_count']:,}구간)")


def partial_summary_lines(result):
    """Headline status that cannot hide partial reasons.

    ``complete`` alone never renders as 완료 when partial reasons or a
    preliminary (intermediate) save are present; coverage-topic gaps are
    named separately as a checklist, not silently dropped.
    """
    from diagnostics import (cached_valuation_reference, optional_macro_warning,
                             report_sources_for_scope, resolved_gap_reason)
    reasons = [str(reason) for reason in result.get('partial_reasons', [])
               if reason and not resolved_gap_reason(str(reason), result)]
    # Collection gaps are partial reasons even before the runtime
    # folds them into partial_reasons.  Older reports may carry no
    # structured status at all, so derive it from the saved warnings
    # (merged with any stored status) instead of trusting `complete`.
    from diagnostics import collection_status_for_result
    try:
        collection = collection_status_for_result(result)
    except (AttributeError, TypeError, ValueError):
        collection = {}
    for entry in collection.get('entries', []) if isinstance(collection, dict) else []:
        if isinstance(entry, dict) and entry.get('status') != 'success':
            label = '수집 ' + ('실패' if entry.get('status') == 'failed'
                               else '부분 완료') + ': '
            reason = label + str(entry.get('reason', ''))
            if reason not in reasons and str(entry.get('reason', '')) not in reasons:
                reasons.append(reason)
    coverage = {}
    for item in result.get('missing_items', []):
        if isinstance(item, dict) and item.get('section') == 'coverage':
            topic = str(item.get('reason') or '').removeprefix('미충족 주제: ')
            coverage.setdefault(item.get('symbol') or '종목 미확인', []).append(topic)
    if result.get('preliminary'):
        lines = ['분석 단계: 중간 저장본 — 기술적 분석 진행 중이며 최종본이 아닙니다.']
    elif result.get('complete') and not reasons:
        lines = ['분석 단계: 완료']
    else:
        lines = ['분석 단계: 부분 완료 — 아래 사유를 확인하세요.']
    references = [(symbol, source['session_date']) for source in result.get('sources', [])
                  if cached_valuation_reference(source) for symbol in source['symbols'] if isinstance(symbol, str)]
    if references:
        labels = [f'{symbol} {day}' for symbol, day in dict.fromkeys(references)]
        lines += ['', '**시세 참고치** · 최신 시세를 확보하지 못해 확인된 저장 종가로 평가했습니다.',
                  '- 종목 · 종가 기준일: ' + esc(', '.join(labels))]
    macro_sources = report_sources_for_scope(result, 'macro')
    supplemental = [warning for warning in result.get('warnings', [])
                    if optional_macro_warning(warning, macro_sources)]
    if supplemental:
        lines += ['', '**보조 거시 지표 미확보** · 항셍지수',
                  *('- ' + esc(warning) for warning in dict.fromkeys(supplemental))]
    if not result.get('preliminary'):
        sections = result.get('section_status') or {}
        missing_prices = (sections.get('price_history') or {}).get('missing_symbols') or []
        missing_technical = (sections.get('technical_analysis') or {}).get('missing_symbols') or []
        for label, symbols in (('가격 이력 미확보', missing_prices), ('기술 지표 미산출', missing_technical)):
            if symbols:
                lines += ['', f'- {label} {len(symbols)}종목 ({esc(", ".join(symbols))})']
    if reasons:
        reasons = list(dict.fromkeys(reasons))
        # A provider outage can generate dozens of per-symbol retry strings.
        # Keep every original reason, but put the detailed diagnostics behind
        # the summary so a reader reaches the actual research without scrolling.
        from collections import Counter
        entries = [entry for entry in (collection.get('entries', []) if isinstance(collection, dict) else [])
                   if isinstance(entry, dict) and entry.get('status') != 'success']
        providers = Counter(str(entry.get('provider') or '기타') for entry in entries)
        lines += ['', f'**부분 완료 사유 {len(reasons)}건** (진단 메시지 수이며 누락 종목 수가 아닙니다.)']
        if providers:
            lines += ['- 수집 경고가 있는 공급처: ' + esc(' · '.join(
                f'{provider} {count}건' for provider, count in providers.most_common()))]
        lines += ['', '<details><summary>부분 완료 사유 원문 전체 보기</summary>', '',
                  *('- ' + esc(reason) for reason in reasons), '', '</details>']
    if coverage:
        count = sum(map(len, coverage.values()))
        lines += ['', f'**미충족 검토 주제 {count}건 · {len(coverage)}종목** (종목별 논점 통과 여부와 별개입니다.)', '', f'<details><summary>미충족 검토 주제 상세 보기</summary>', '',
                  *(f"- {esc(symbol)} · {esc(', '.join(topics))}" for symbol, topics in coverage.items()),
                  '', '</details>']
    return lines + ['']


def usage_summary_lines(result):
    """Model usage/cost section; unmeasured cost is never shown as zero."""
    from model_usage import usage_lines
    summary = result.get('usage') or (result.get('diagnostics') or {}).get('usage')
    repair = (result.get('research_v2') or {}).get('link_repair') or {}
    heading = '이번 복구의 모델 사용량·비용' if repair.get('usage_scope') == 'link_repair' else '모델 사용량·비용'
    lines = ['## ' + heading, '']
    lines += ['- ' + esc(line) for line in usage_lines(summary, result.get('model'))]
    budget = result.get('budget') or (result.get('diagnostics') or {}).get('budget')
    if isinstance(budget, dict) and budget.get('caps'):
        caps = budget['caps']
        cap_text = ', '.join(
            f"{label} {caps[key]}" for key, label in
            (('max_calls', '호출 상한'), ('max_cost_usd', '비용 상한 USD'), ('max_seconds', '마감 초'))
            if caps.get(key) is not None) or '설정 없음'
        lines.append('- 예산 상한: ' + esc(cap_text) +
                     (f" · 예상 호출 {budget['estimated_calls']}건" if budget.get('estimated_calls') else '') +
                     (' · 상한 도달: ' + esc(budget['exceeded']) if budget.get('exceeded') else ''))
        for warning in budget.get('warnings', []):
            lines.append('- 예산 경고: ' + esc(warning))
    return lines + ['']


def portfolio_review_lines(review):
    lines = ['## 포트폴리오 점검', '']
    if review['status'] != 'ok':
        return lines + ['집계 보류 · ' + esc(review['reason']), '']
    holdings = review['holdings']
    top = holdings[0]
    coverage = review['coverage_pct']
    gap = next((row for row in holdings if not row['issuer'] or not row['macro_link']), None)
    if gap:
        missing = [label for key, label in [('issuer', '종목 논점'), ('macro_link', '거시 연결')] if not gap[key]]
        lines += [f"검토가 덜 된 종목 중 비중이 가장 큰 종목은 **{esc(gap['symbol'])} {gap['weight_pct']:.2f}%**입니다. "
                  f"{'·'.join(missing)} 근거를 확인하세요.", '']
    lines += [
        f"가장 큰 보유 종목은 **{esc(top['symbol'])} {top['weight_pct']:.2f}%**입니다. "
        f"이 종목만 10% 하락하면 주식 평가액은 {-top['isolated_loss_pct']:.2f}% 감소합니다.",
        '',
        f"- 상위 {min(3,len(holdings))}종목 합계 {review['top_three_pct']:.2f}% · "
        f"달러 표시 자산 {review['usd_pct']:.2f}% · 집중도(HHI) {review['hhi']:.4f} · "
        f"유효 종목 수 {review['effective_holdings']:.2f}개",
        '- HHI는 비중(0~1) 제곱의 합입니다. 역수는 같은 집중도를 갖는 동일 비중 종목 수입니다. '
        'ETF 편입 종목 중복과 종목 간 상관관계는 반영하지 않습니다.',
        f"- 하나 이상 검토 통과 논점이 있는 종목 비중 {coverage['issuer']:.2f}% · 거시 연결 {coverage['macro_link']:.2f}% · "
        f"두 조건 모두 충족 {coverage['both']:.2f}% · 기술 지표 산출 {coverage['technical']:.2f}%",
        '- 아래 비중은 보고서 입력 시세·환율 기준의 참고치이며, 갱신 실패 시 현재 평가 비중이 아닙니다. '
        '논점 하나라도 통과한 종목의 비중은 주제 전체 검토율이 아닙니다. 기술 지표 산출 비중은 일부 지표만 계산된 종목도 포함하며, '
        '조정종가·월말 환율이 필요한 수익률 시나리오 커버리지와 별개입니다. 검토 범위는 분석 정확도나 투자 확률을 뜻하지 않습니다.',
        *('- ' + esc(note) for note in review['notes']), '',
        '### 비중 순 점검 목록', '',
        '종목별 단독 하락은 환율과 나머지 가격을 고정한 가정입니다. 확인 조건은 검토를 통과한 하방 위험 논점을 우선 표시합니다.', '',
        '| 종목 | 거래 통화 | 비중 | 단독 −10% 영향 | 미확인 항목 | 다음 확인 · 근거 |',
        '|---|---|---:|---:|---|---|',
    ]
    for row in holdings:
        missing = [label for key, label in [('issuer', '종목 논점'), ('macro_link', '거시 연결'),
                                           ('technical', '기술 지표')] if not row[key]]
        monitor = row['monitor']
        check = (esc(monitor['text']) + ' ' + ', '.join(evidence_ref(i) for i in monitor['evidence_ids'])
                 if monitor else '검토 통과 확인 조건 없음')
        lines.append(f"| {esc(row['symbol'])} | {row['currency']} | {row['weight_pct']:.2f}% | "
                     f"{row['isolated_loss_pct']:.2f}% | {', '.join(missing) or '—'} | {check} |")
    if review['topic_gaps']:
        lines += ['', '### 주제별 분석 공백', '',
                  '전체 주식 평가액 대비 비중입니다. 주제별로 대상이 다르며 한 종목에 여러 공백이 있을 수 있습니다.', '',
                  '| 주제 | 검토 대상 비중 | 통과 논점 없는 비중 |', '|---|---:|---:|']
        for topic in review['topic_gaps']:
            lines.append(f"| {esc(topic['label'])} | {topic['eligible_pct']:.2f}% | {topic['gap_pct']:.2f}% |")
    if review['usd_shocks']:
        lines += ['', '### 달러 표시 자산 민감도', '',
                  '원화 표시 종목은 고정합니다. 달러 표시 종목의 원화 수익률은 (1 + 달러 가격 변동률) × (1 + 환율 변동률) − 1입니다. '
                  '환헤지·기초자산·기업 영업 노출은 반영하지 않은 단순 환산 가정입니다.', '',
                  '| 달러 가격 | 원/달러 환율 | 전체 주식 원화 평가액 변화 |', '|---:|---:|---:|']
        for shock in review['usd_shocks']:
            lines.append(f"| {shock['price_pct']:+d}% | {shock['fx_pct']:+d}% | {shock['portfolio_pct']:+.2f}% |")
    return lines + ['']


def issuer_input_lines(companies):
    if not any(company.get('issuer_inputs') for company in companies):
        return []
    lines = ['## 가치평가와 하방 위험 점검', '',
             '공시·시세 자료와 코드 계산을 표시합니다. 해석의 검토 여부는 종목별 논점에서 확인할 수 있습니다.', '',
             '| 종목 | 가격과 가치평가 | 하방 위험 근거 |', '|---|---|---|']
    for company in companies:
        if 'issuer_inputs' not in company:
            continue
        cells = [esc(company['symbol'])]
        for key in ('valuation', 'risk'):
            item = company['issuer_inputs'][key]
            cells.append(' '.join([esc(item['text']), *(evidence_ref(eid) for eid in item['evidence_ids'])]))
        lines.append('| ' + ' | '.join(cells) + ' |')
    return lines + ['']


def historical_risk_lines(scenario, heading):
    rows = scenario.get('historical_risk')
    if not rows:
        return []
    lines = [heading + ' 현재 비중을 과거에 적용한 원화 수익과 위험', '',
             '각 기간 시작에 보고서 비중으로 투자한 뒤 리밸런싱 없이 보유한 가상 경로입니다. '
             '실제 계좌 수익률이나 예측이 아닙니다. 완료월 조정종가와 월말 환율 기준입니다.', '',
             '| 기간 | 시작~종료 월말 | 누적 수익률 | 연환산 변동성 | 최대 낙폭 | 고점 → 저점 | 최저 수익 월 | 고점 회복 |',
             '|---|---|---:|---:|---:|---|---|---|']
    for row in rows:
        vol = row['annualized_volatility']
        drawdown = f"{row['peak_month']} → {row['trough_month']}" if row['peak_month'] else '—'
        recovery = '—'
        if row.get('drawdown'):
            recovery = row['drawdown']['recovery_month'] or '종료 월말까지 미회복'
        lines.append(f"| {row['months']}개월 | {row['start']}~{row['end']} | {row['cumulative_return']:+.2%} | "
                     f"{format(vol, '.2%') if vol is not None else '—'} | {row['max_drawdown']:.2%} | {drawdown} | "
                     f"{row['worst_month']} ({row['worst_month_return']:+.2%}) | {recovery} |")
    lines += ['', '연환산 변동성은 12개월 이상 월수익률의 표본 표준편차에 √12를 곱했습니다. '
              '월말 최대 낙폭은 월중 하락을 놓칠 수 있습니다. 연속 공통 이력이 있는 기간만 표시합니다.', '',
              '| 누적 수익 기여도(%p) | 현지 가격·배당 | 환율 | 가격·환율 교차효과 |', '|---|---:|---:|---:|']
    for row in rows:
        lines.append(f"| {row['months']}개월 | {row['local_contribution']*100:+.2f} | "
                     f"{row['fx_contribution']*100:+.2f} | {row['interaction_contribution']*100:+.2f} |")
    focus = next((r for r in rows if r['months'] == 12), rows[-1])
    lines += ['', f"**최근 {focus['months']}개월 종목별 기여도** · 시작 비중 × 원화 누적 수익률. 반올림으로 합계가 다를 수 있습니다.", '',
              '| 종목 | 시작 비중 | 현지 누적 | 환율 변동 | 원화 누적 | 기여도(%p) |', '|---|---:|---:|---:|---:|---:|']
    for item in sorted(focus['holdings'], key=lambda h: h['contribution']):
        fx = f"{item['fx_return']:+.2%}" if item['currency'] == 'USD' else '—'
        lines.append(f"| {esc(item['symbol'])} | {item['weight']:.2%} | {item['local_return']:+.2%} | "
                     f"{fx} | {item['krw_return']:+.2%} | {item['contribution']*100:+.2f} |")
    if episode := focus.get('drawdown'):
        lines += ['', f"**최근 {focus['months']}개월 최대 낙폭의 종목별 기여도** "
                  f"· {focus['peak_month']} 고점에서 {focus['trough_month']} 저점까지 {focus['max_drawdown']:.2%}", '',
                  '고점 당시 비중에 고점부터 저점까지의 원화 수익률을 곱했습니다. '
                  '양의 기여도는 같은 기간 포트폴리오 손실을 줄인 효과입니다.', '',
                  '| 종목 | 고점 비중 | 고점~저점 원화 수익률 | 낙폭 기여도(%p) |', '|---|---:|---:|---:|']
        for item in sorted(episode['holdings'], key=lambda h: h['contribution']):
            lines.append(f"| {esc(item['symbol'])} | {item['peak_weight']:.2%} | {item['krw_return']:+.2%} | "
                         f"{item['contribution']*100:+.2f} |")
    return lines + ['']


def portfolio_scenario_summary(result, heading='##'):
    scenario = rolling_scenario(result.get('portfolio_scenarios'))
    if not scenario:
        return []
    lines = historical_risk_lines(scenario, heading)
    if (result.get('research_v2') or {}).get('link_repair'):
        lines.insert(0, '기존 보고서의 과거 경로와 시나리오를 재사용했습니다. 이번 보유 비중과 다를 수 있습니다.\n')
    lines += [heading + ' 포트폴리오 과거 롤링 시뮬레이션', '',
             '| 기간 | 과거 수익률 분포 |', '|---|---|']
    for row in scenario['horizons']:
        basis = '누적' if row['return_basis'] == 'cumulative' else '연환산(CAGR)'
        rolling = _scenario_cell(row['rolling'], scenario['status'])
        lines.append(f"| {row['months'] // 12}년 {basis} | {rolling} |")
    lines += ['', 'P10과 P90은 과거 구간 수익률의 10백분위와 90백분위입니다. 각 구간은 한 달 간격으로 시작합니다.', '']
    if scenario['reason']:
        lines += ['**' + esc(scenario['reason']) + '**', '']
    coverage = scenario['coverage_pct']
    coverage_text = '미확인' if coverage is None else f'{coverage:.2f}%'
    lines += [f"- 보유 기준 {esc(scenario['snapshot_as_of'] or '미확인')} · "
              f"평가 계산 시각 {esc(scenario['valuation_at'] or '미확인')} · "
              f"보고서 기준 {esc(scenario['report_as_of'] or '미확인')} · 기준 통화 {esc(scenario['currency'])}",
              f"- 커버리지 {coverage_text} ({esc(scenario['coverage_scope'])} 대비 최근 완료월 수익률 확인 비중). "
              '스냅샷 밖 현금과 기타 자산의 비중은 확인할 수 없습니다. 일별 기술 지표 산출과 별개로, '
              '조정종가 또는 환율이 부족하면 시나리오는 계산하지 않습니다.']
    if scenario['history_start']:
        lines.append(f"- 공통 월말 관측 {esc(scenario['history_start'])}~{esc(scenario['history_end'])} · "
                     f"연속 월수익률 {scenario['history_months']}개월")
    if scenario['history_limit']:
        lines.append('- ' + esc(scenario['history_limit']))
    settings = scenario['settings']
    lines += [f"- 완료월 기준 UTC · 마지막 완료월 {esc(scenario['last_completed_month'] or '미확인')} · "
              f"월말 직전 {settings['month_end_lag_days']}일 이내의 마지막 가격·환율 관측 사용",
              f"- 기간별 최소 유효 구간 {settings['min_rolling_windows']}개"]
    sources = [('조정종가', source) for source in scenario['price_sources']]
    if scenario['fx_source']:
        sources.append(('환율', scenario['fx_source']))
    for label, source in sources:
        dates = f" · 월말 관측 {source['first_date']}~{source['last_date']}" if source['first_date'] else ''
        cached = ' · 캐시' if source['cached'] else ''
        reason = ' · ' + esc(source['reason']) if source['reason'] else ''
        lines.append(f"- {label} {esc(source['symbol'])} ({esc(source['ticker'])}) · "
                     f"{esc(source['source'] or '출처 미확인')}{esc(dates)}{cached}{reason}")
    if not scenario['fx_source'] and scenario['price_sources']:
        lines.append('- 환율 적용 대상 없음.')
    lines += ['- ' + esc(assumption) for assumption in scenario['assumptions']]
    return lines + ['']


def technical_summary(result):
    technical = result.get('technical_analysis') or {}
    if not technical:
        return []
    histories = result.get('price_history_status') or {}
    detail_rows, warnings = [], []
    lines = ['## 에이전트 4 · 기술적 분석', '',
             '기준일은 가격 이력의 마지막 거래일입니다. 지표의 가격 기준(원시/조정 여부)과 통화는 종목별로 기록합니다. '
             '지지/저항은 실제 윈도 길이의 종가 극값입니다.', '',
             '| 종목 | 거래일 | 거래일 수 | RSI(14) | MA20 | MA50 | MA200 | 상태 · 출처 |',
             '|---|---|---:|---:|---:|---:|---:|---|']
    for symbol, item in technical.items():
        if not isinstance(item, dict):
            continue
        history = histories.get(symbol) or {}
        indicators = item.get('indicators') or {}
        moving = indicators.get('ma') or {}
        if item.get('status') == 'ok':
            note = history.get('source') or '지표 계산 완료'
            basis = item.get('price_basis') or history.get('price_basis')
            currency = item.get('currency') or history.get('currency')
            if basis:
                note += ' · ' + str(basis)
            if currency:
                note += ' · ' + str(currency)
            levels = indicators.get('support_resistance') or {}
            macd = indicators.get('macd') or {}
            bands = indicators.get('bollinger') or {}
            ratio = (indicators.get('volume') or {}).get('volume_ratio')
            values = [symbol, macd.get('macd'), macd.get('signal'), macd.get('histogram'),
                      bands.get('lower'), bands.get('upper'), ratio,
                      levels.get('support'), levels.get('resistance')]
            detail_rows.append('| ' + ' | '.join(esc(v) if v is not None else '—' for v in values) + ' |')
            for warning in item.get('warnings') or []:
                warnings.append(f"- {esc(symbol)} · {esc(warning)}")
            if levels.get('window_sessions'):
                note += f" · 지지/저항 최근 {levels['window_sessions']}거래일 종가 극값"
            if history.get('reason'):
                note += ' · ' + str(history['reason'])
        else:
            note = item.get('reason') or history.get('reason') or '가격 이력 부족'
        cells = [symbol, item.get('as_of') or history.get('as_of') or '—',
                 item.get('data_points', history.get('data_points', '—')),
                 indicators.get('rsi_14'), moving.get('ma20'), moving.get('ma50'),
                 moving.get('ma200'), note]
        lines.append('| ' + ' | '.join(esc(cell if cell is not None else '—') for cell in cells) + ' |')
    if detail_rows:
        lines += ['', 'MACD(12·26·9), 볼린저 밴드(20일), 당일 거래량/20일 평균(배)과 종가 극값입니다. '
                  '자료가 부족한 값은 —로 표시합니다.', '',
                  '| 종목 | MACD | 신호선 | 히스토그램 | 밴드 하단 | 상단 | 거래량 배율 | 지지 | 저항 |',
                  '|---|---:|---:|---:|---:|---:|---:|---:|---:|', *detail_rows]
    if warnings:
        lines += ['', '### 기술 지표 해석 시 주의사항', '', *warnings]
    return lines + ['']


def _observations(rows):
    """Use each dated value once. Never infer a zero or pick a conflicting revision."""
    values = {}
    for row in rows if isinstance(rows, list) else []:
        try:
            day, value = date.fromisoformat(row['date']), decimal(row['value'])
        except (KeyError, TypeError, ValueError):
            continue
        if day in values and values[day] != value:
            return {}
        values[day] = value
    return values


def _index_yoy(data, values, latest):
    # The collector keeps only three observations. For price indices the
    # exact year-ago observation also survives in the calculation inputs.
    if (data.get('series_id') not in ('CPIAUCSL', 'PCEPI', 'PCEPILFE')
            or data.get('frequency') != 'Monthly' or not re.match(r'^Index(?: |$)', str(data.get('units')))
            or latest.year <= 1 or latest.day != 1):
        return None
    prior = latest.replace(year=latest.year - 1)
    bases = {values[prior]} if prior in values else set()
    for calculation in data.get('code_calculations') or []:
        if isinstance(calculation, dict):
            inputs = _observations(calculation.get('inputs'))
            if inputs.get(latest) == values[latest] and prior in inputs:
                bases.add(inputs[prior])
    if len(bases) == 1 and values[latest] > 0:
        base = bases.pop()
        if base > 0:
            return f"{(values[latest] / base - 1) * 100:+.2f}% ({prior} · {base})"
    return None


def _treasury_spread(treasuries):
    """Only subtract like-for-like yields on the same observation date."""
    if any(len(treasuries[key]) != 1 for key in ('DGS10', 'DGS2')):
        return []
    (long, long_id), (short, short_id) = (treasuries[key][0] for key in ('DGS10', 'DGS2'))
    common = sorted(long.keys() & short.keys(), reverse=True)
    if not common or max(long) != max(short):
        return []
    latest = common[0]
    spread = (long[latest] - short[latest]) * 100
    line = f'미국 국채 10년물 − 2년물 금리차는 {latest} 기준 **{spread:+.2f}bp**입니다.'
    if len(common) > 1:
        previous = common[1]
        before = (long[previous] - short[previous]) * 100
        line += f' 직전 공통 관측일 {previous}({before:+.2f}bp) 대비 {spread - before:+.2f}bp입니다.'
    return ['', line + ' 100bp는 1%포인트입니다. ' + evidence_ref(long_id) + ' ' + evidence_ref(short_id)]


def indicator_summary(sources):
    rows = []
    treasuries = {'DGS10': [], 'DGS2': []}
    for source in sources:
        if source.get('kind') != 'indicator':
            continue
        data = source_json(source)
        values = _observations(data.get('observations'))
        if not values:
            continue
        days = sorted(values, reverse=True)[:3]
        observations = [f'{day} · {values[day]}' for day in days]
        units = data.get('units') or '단위 미확인'
        difference = '—'
        if len(days) >= 2 and data.get('units'):
            delta = values[days[0]] - values[days[1]]
            delta_unit = '%포인트' if units in ('Percent', '%', 'Percentage Points') else units
            difference = f'{delta:+} {delta_unit}'
        series = str(data.get('series_id') or '')
        fred = str(source.get('provider')).split(' / ')[0] == 'FRED'
        if fred and series in treasuries and units == 'Percent' and data.get('frequency') == 'Daily':
            treasuries[series].append((values, source['id']))
        label = FRED_LABELS.get(series, source['title'])
        details = [label, data.get('series_id'), data.get('frequency'), data.get('seasonal_adjustment')]
        cells = [' · '.join(esc(item) for item in details if item), esc(units),
                 *observations, *(['—'] * (3 - len(days))), esc(difference),
                 (fred and _index_yoy(data, values, days[0])) or '—', evidence_ref(source['id'])]
        rows.append('| ' + ' | '.join(cells) + ' |')
    if not rows:
        return ['표로 정리할 정량 지표 관측이 없습니다.', '']
    return ['### 코드로 정리한 지표 관측', '',
            'AI 해석이 보류돼도 관측값을 표시합니다. 날짜는 대상 기간이며 발표일과 다를 수 있습니다. '
            '직전 대비 차이는 최근 값에서 직전 유효 관측값을 뺀 값입니다. '
            '물가지수의 전년 동월 증감률은 같은 지수의 1년 전 값을 분모로 계산합니다. 수정치가 포함될 수 있습니다.', '',
            '| 지표·주기·계절조정 | 단위 | 최근 관측 | 직전 관측 | 이전 관측 | 직전 대비 차이 | 전년 동월 증감률 (비교 기준) | 근거 |',
            '|---|---|---|---|---|---:|---:|---|', *rows, *_treasury_spread(treasuries)]


def _period(row):
    return esc((row['start'] + ' ~ ' if row.get('start') else '') + row['end'])


def financial_summary(records):
    """Compare original facts without changing the evidence sent to the model."""
    lines = [
        '공식 공시표·재무 API에서 확보한 계정·기간 유형별 최신 금액을 원 통화 기본단위로 표시합니다. '
        '계정별 최신 확인 기간은 서로 다를 수 있으므로 최근 기간 칸을 확인하세요. 환산·연율화하지 않았습니다. '
        '전년 비교는 계정 태그·기간 유형·통화·연결 범위가 같고, 시작일과 종료일이 각각 357~374일 차이이면서 기간 길이 차이가 8일 이내일 때 계산합니다. '
        '기말 시점 계정은 종료일만 비교합니다. '
        '전년 값이 0 이하이면 금액 차이만 표시합니다. — 표시는 비교 자료 부족 또는 산출 제외를 뜻합니다. '
        '한쪽이 상장 전 등록신고서(S-1 등)이고 다른 쪽이 정기보고서인 비교는 증감률 옆에 양식 차이를 표시합니다.', '',
        '| 계정 | 유형·범위 | 통화 | 최근 기간 | 최근 금액·근거 | 전년 동기·동일 시점 | 전년 금액·근거 | 증감액 | 증감률 |',
        '|---|---|---|---|---:|---|---:|---:|---:|']
    latest = {}
    for row in sorted(records, key=lambda r: (r['end'], r['start']), reverse=True):
        latest.setdefault((row['metric'], period_name(row), row['unit'], row['scope']), row)
    for row in latest.values():
        prior = comparable_period(row, records)
        cells = [esc(LABELS.get(row['metric'], row['metric'])), esc(period_name(row)) + ' · ' + esc(row['scope']),
                 esc(row['unit']), _period(row), amount(row['value']) + ' ' + evidence_ref(row['evidence_id'])]
        if prior:
            current, base = decimal(row['value']), decimal(prior['value'])
            delta = current - base
            mismatch = form_mismatch_note(row, prior)
            cells += [_period(prior), amount(base) + ' ' + evidence_ref(prior['evidence_id']),
                      ('+' if delta > 0 else '') + amount(delta),
                      (f'{(current / base - 1) * 100:+.2f}%' if base > 0 else '—')
                      + (' (양식 차이: ' + esc(prior.get('form')) + '→' + esc(row.get('form')) + ')'
                         if mismatch else '')]
        else:
            cells += ['—'] * 4
        lines.append('| ' + ' | '.join(cells) + ' |')
    return lines


def _metric_inputs(metric, source_ids):
    parts = []
    for item in metric.get('inputs') or []:
        if not isinstance(item, dict) or item.get('evidence_id') not in source_ids:
            return '원자료 연결 미확인'
        label = LABELS.get(item.get('metric'), item.get('metric'))
        period = _period(item) + ' ' if item.get('end') and item['end'] != metric['end'] else ''
        form = (' (' + esc(item.get('form')) + ' 등록신고서)'
                if item.get('registration_statement') else '')
        parts.append(f"{period}{esc(label)} {amount(item.get('value'))} {esc(item.get('unit'))}{form} "
                     + evidence_ref(item['evidence_id']))
    return ' · '.join(parts) or '—'


def render_deep_report(result,snapshot):
    from portfolio_review import portfolio_review
    deep=result['research_v2'];q=deep['quality']
    review = deep.get('portfolio_review') or portfolio_review(result, snapshot)
    fx = snapshot.get('fx') if isinstance(snapshot.get('fx'), dict) else {}
    valuation = []
    if snapshot.get('calculated_equity_value_krw') is not None:
        valuation = ['**보고서 평가액(현금 제외' + ('·최근 공개 시세/종가, 실시간 보장 아님' if snapshot.get('valuation_status') == 'recent_market_quotes' else '·참고') + '): ' + amount(snapshot['calculated_equity_value_krw']) + ' KRW**',
                     '평가 계산 시각: ' + esc(snapshot.get('valuation_at') or '미확인') +
                     ' · 가격·환율 수집 실패 시 저장·수기 입력값이 사용될 수 있습니다.']
        if fx and any(p.get('currency') == 'USD' for p in snapshot.get('positions', [])):
            valuation.append('USD/KRW 적용 환율: ' + amount(fx.get('midRate')) +
                             ' · 관측/기준: ' + esc(fx.get('validFrom') or '미확인') +
                             ' · 출처: ' + esc(fx.get('source') or '미확인') + ({'failed': ' · 갱신 실패(참고 환율)', 'quote': ' · 공개 관측', 'completed_close': ' · 완료 기준환율'}.get(snapshot.get('fx_refresh_status'), ' · 갱신 여부 미확인')))
    lines=['<!-- markdownlint-disable MD033 -->', '', '# EQUITY LENS · 공시 기반 심층 리서치','',
        '작성: '+esc(result['created_at'])+' / 저장 보유 수량 기준: '+esc(snapshot['as_of']),'',
        '**자동 생성 리서치 초안. 자료 관측·계산과 AI 검토 통과 해석을 구분합니다.**',
        '수집한 공개자료는 보유 기준일 이후 정보를 포함할 수 있습니다. 현금 제외 주식 비중입니다.','',
        f"논점 1개 이상 검토 통과 종목 {q['verified_companies']}/{q['companies']} · 기업–거시 연결 {q['linked_companies']}/{q['companies']} · 통과 논점 {q['accepted_insights']}개",'',
        *partial_summary_lines(result),
        *valuation, '',
        *portfolio_review_lines(review),
        *issuer_input_lines(deep['companies']),
        *portfolio_scenario_summary(result),
        '비중은 아래 시세 기준의 참고치입니다. 시세 갱신 실패 시 현재 비중이 아닙니다.', '',
        '| 종목 | 주식 내 비중(참고) | 시세 기준·상태 | 심층 분석 | 검토 통과 주제/대상 | 거시 연결 |','|---|---:|---|---|---:|---|']
    by_symbol={p['symbol']:p for p in snapshot['positions']}
    for c in deep['companies']:
        position = by_symbol[c['symbol']]
        price = ' · '.join(str(value) for value in
                           [position.get('price_at') or '시각 미확인',
                            position.get('price_quality') or '상태 미확인',
                            position.get('price_source'),
                            {'failed': '갱신 실패(참고 가격)', 'completed_close': '완료 거래일 종가',
                             'quote': '공개 시세 갱신'}.get(position.get('price_refresh_status'))] if value)
        topics = c.get('coverage') or []
        breadth = f"{sum(row.get('status') == '검토 통과' for row in topics)}/{len(topics)}" if topics else '미확인'
        status_label = {'ok': '논점 통과', 'partial': '부분 완료', 'failed': '실패'}
        macro_label = ('연결 근거 없음(시도 완료)'
                       if c.get('macro_failure_code') == 'EMPTY_SYNTHESIS'
                       and not c.get('macro_links')
                       else status_label.get(c['macro_status'], c['macro_status']))
        lines.append(f"| {esc(c['symbol'])} | {position['weight_pct']:.2f}% | {esc(price)} | "
                     f"{esc(status_label.get(c['status'], c['status']))} | {breadth} | "
                     f"{esc(macro_label)} |")
    changes=deep.get('changes',{})
    if deep.get('replay'):
        replay=deep['replay']
        lines += ['', '재분석 범위: ' + ', '.join(esc(s) for s in replay['symbols']) +
                  ' / 원자료 수집 회차: ' + esc(replay.get('source_created_at')),
                  '새 자료 수집 없이 저장 자료를 재사용했습니다. 일부 종목 재분석의 완료는 전체 포트폴리오 완료와 별개입니다.', '']
    lines+=['','## 전회 대비 새 공시','',esc(changes.get('note','비교 기준 없음'))]
    for key in changes.get('new_event_keys',[]):lines.append('- '+esc(key))
    lines+=['','## 독립 거시 분석','']
    lines += indicator_summary(result['sources'])
    sources_by_id = {source['id']: source for source in result['sources']}
    macro_findings = result['macro']['report']['findings']
    lines += ['', '### 근거 검토를 통과한 거시 해석', '',
              f'검토 통과 논점 {len(macro_findings)}개', '']
    for f in macro_findings:
        lines+=['### '+esc(f['subject']),'',esc(f['claim']),'',
            '- 반대 설명: '+esc(f['counterpoint']),'- 재검토 조건: '+esc(f['revisit_when']),
            '- 근거: '+evidence_refs(f['evidence_ids'], sources_by_id),'']
    if not result['macro']['report']['findings']:lines+=['검토를 통과한 거시 논점 없음. 기업 분석과 구분해 보존합니다.','']
    if result['macro'].get('quality_audit') or result['macro']['status'] != 'ok':
        lines += ['<details><summary>거시 분석 진단</summary>', '',
                  '단계 상태: ' + esc(result['macro']['status']), '']
        for entry in result['macro'].get('quality_audit', []):
            lines.append('- ' + esc(entry['item_id']) + (' 통과: ' if entry['accepted'] else ' 제외: ') + esc(entry['reason']))
        if result['macro']['status'] != 'ok':
            lines += ['- ' + esc(note) for note in result['macro']['report'].get('limitations', [])]
        lines += ['', '</details>', '']
    from research_cross_review import cross_review_diagnostic
    for c in deep['companies']:
        symbol=c['symbol']
        is_fund = c.get('asset_type') == 'fund'
        name = str(by_symbol[symbol].get('name') or '').strip()
        label = esc(symbol) + (' · ' + esc(name) if name and name != symbol else '')
        lines+=['','## '+label,'',
                ('ETF·펀드' if is_fund else '기업 주식')+' · '+esc(c['sector']),'',
                '### 결론','',*conclusion_lines(
                    c, sources_by_id, macro=result.get('macro'),
                    collection=result.get('collection_status')
                    or deep.get('collection_status')),
                '불확실성: 단일 시점 수치만으로 방향을 단정하지 않습니다. 각 논점의 영향은 조건부이며, 아래 재확인 조건이 충족되지 않으면 해석을 유지할 수 없습니다. 이 보고서는 매수·매도 권고가 아닙니다.','']
        if is_fund:
            fund_docs = [s for s in result['sources'] if s['id'] in c.get('source_ids',[])
                         and s.get('kind') in ('filing_excerpt','fund_document')]
            lines+=['### 상품 자료','']
            if fund_docs:
                lines+=['| 공식 상품 자료 | 문서 기준일 | 근거 |','|---|---|---|']
                for source in fund_docs:
                    lines.append('| '+' | '.join((esc(source['title']),esc(source.get('document_date') or source.get('observed_at') or '미확인'),evidence_ref(source['id'])))+' |')
            else:
                lines+=['공식 상품 자료가 확보되지 않았습니다.']
        else:
            lines+=['### 공식 재무수치','']
        if not is_fund and not c.get('records'):lines+=['정규화 가능한 공식 재무자료가 없거나 기업 재무 적용 대상이 아닙니다.','']
        elif not is_fund:
            lines += financial_summary(c['records'])
        # Retain source material for qualitative analysis even when a model abstains.
        # Never turn an issuer's plan or guidance into an achieved milestone.
        if not is_fund:
            already_used={eid for i in c['insights'] for eid in i['evidence_ids']}
            excerpts=[s for s in result['sources'] if s.get('kind')=='filing_excerpt' and s.get('primary')
                      and s['id'] in c.get('source_ids',[]) and s['id'] not in already_used and s.get('content')]
            if excerpts:
                lines+=['','### 공시·회사 발표 원문','']
                for source in excerpts[:3]:
                    original=source['content'].strip()
                    excerpt=original[:520]+('…' if len(original)>520 else '')
                    lines+=[esc(source['title'])+' · '+evidence_ref(source['id']),'','> '+esc(excerpt),'']
            lines+=['','### 코드로 계산한 지표','']
        if not is_fund and c.get('metrics'):
            lines+=['| 지표 | 기간 | 유형·범위 | 값 | 단위 | 계산 입력·원자료 | 계산 근거 |','|---|---|---|---:|---|---|---|']
            for r in c['metrics']:
                cells = [esc(r['label']), _period(r), esc(period_name(r)) + ' · ' + esc(r.get('scope') or '미확인'),
                         amount(r['value']), esc(r['unit']), _metric_inputs(r, sources_by_id), evidence_ref(r['evidence_id'])]
                lines.append('| ' + ' | '.join(cells) + ' |')
            if any('fcf' in r.get('name','').lower() for r in c['metrics']):
                lines+=['','FCF 참고치는 영업현금흐름에서 유형자산 취득 현금유출만 차감합니다. 회사가 발표한 FCF와 다를 수 있습니다. 금융업 해석에는 별도 검토가 필요합니다.']
                for r in c['metrics']:
                    if r.get('note'):
                        lines+=['', esc(r['note'])]
        elif not is_fund:lines+=['기간·통화·계정 조건이 맞는 계산 입력이 부족하거나 계산 적용 대상이 아닙니다.']
        lines+=['','### 검토를 통과한 투자 논점','']
        for item in c['insights']:
            refs = evidence_refs(item['evidence_ids'], sources_by_id)
            from agents import evidence_confidence
            cited = [sources_by_id[eid] for eid in item['evidence_ids']
                     if eid in sources_by_id]
            confidence, confidence_reason = evidence_confidence(
                item['kind'], cited)
            lines+=['#### '+esc(item['title']),'',
                    '**분석 신뢰도(근거 강도 기준)**  ',
                    esc(confidence + ' — ' + confidence_reason), '']
            lines+=['**관측 사실**  ',esc(item['observation'])+' '+refs,'']
            prose = ' '.join(dict.fromkeys(esc(item[k]) for k in ('interpretation','mechanism') if item[k]))
            lines+=['**'+('조건부 시나리오' if item['kind']=='scenario' else '해석')+'**  ',prose,'',
                    '**영향 시점**  ',esc(item['horizon']),'',
                    '**영향 방향(조건부)**  ',esc(IMPACT_LABELS.get(item.get('impact'), item.get('impact', '불확실')))+' — 매수·매도 권고가 아닙니다.','',
                    '**반대 설명**  ',esc(item['countercase']),'',
                    '**다음 확인**  ',esc(item['monitor']),'']
        if not c['insights']:lines+=['검토 통과 논점 없음. 재무표가 있다는 이유만으로 해석을 채우지 않았습니다.','']
        lines+=['### 기업·거시 연결','']
        if c['macro_links']:
            lines+=['**조건부 시나리오:** 해당 기업의 노출·전달 조건이 성립할 때의 가능성입니다. 아래 영향이 실제 발생했다고 확인한 것은 아닙니다.','']
        for f in c['macro_links']:
            claim = f['claim']
            if '기업 관측: ' in claim and '\n전달 경로: ' in claim:
                facts,_,scenario = claim.partition('\n전달 경로: ')
                parts = facts.split('\n거시 관측: ',1)
                left = parts[0].partition('기업 관측: ')[2]
                right = parts[1] if len(parts)>1 else ''
                lines+=['| 확인된 종목 관측 | 확인된 거시 관측 |','|---|---|',
                        '| '+esc(left)+' | '+esc(right)+' |','',
                        '**조건부 전달 경로**  ',esc(scenario.replace('\n시간축: ',' · ')),'']
            else:
                lines+=[esc(claim),'']
            lines+=['- 반대 설명 · '+esc(f['counterpoint']),'- 다음 확인 · '+esc(f['revisit_when']),
                    '- 근거 · '+evidence_refs(f['evidence_ids'], sources_by_id),'']
        if not c['macro_links']:lines+=['실제 연결을 뒷받침하는 검토 통과 논점 없음.','']
        lines+=['### 재확인 조건','']
        checks = recheck_conditions(c)
        diagnostic = cross_review_diagnostic(c, result['macro'], deep.get('source_groups', {}), sources_by_id)
        comparisons = diagnostic['comparisons']
        if comparisons:
            lines += ['**종목·거시 해석과 조건부 연결 대조**', '',
                      '종목·거시 분석에서 각각 검토한 관측값과 본문 인용을 연결 단계에서 다시 사용한 경우입니다. '
                      '같은 자료를 재사용하므로 세 해석이 서로 독립적으로 검증됐다고 볼 수 없습니다. '
                      '아래에는 차이·충돌만 요약하고, 전체 대조 표는 접어 둡니다.', '']
            from agents import deduplicate_texts, is_similar_text
            displayed = []
            for rows in comparisons:
                # Difference summary: one short line per perspective, the
                # distinct countercases, and the distinct next checks.
                for label, claim, counter, check, ids in rows:
                    lines.append('- ' + esc(label) + ': ' + esc(_first_sentence(claim, 180))
                                 + ' — 근거: ' + evidence_refs(ids, sources_by_id))
                    if check:
                        displayed.append(check)
                # Near-duplicate countercases are one countercase,
                # not a "difference" between perspectives.
                counters = deduplicate_texts(
                    [_first_sentence(counter, 160)
                     for _label, _claim, counter, _check, _ids in rows])
                if len(counters) > 1:
                    lines.append('- 반대 설명의 차이: ' + esc(' / '.join(counters)))
                elif counters:
                    lines.append('- 공통 반대 설명: ' + esc(counters[0]))
                row_checks = deduplicate_texts(
                    [check for _label, _claim, _counter, check, _ids in rows])
                if row_checks:
                    lines.append('- 다음 확인: ' + esc(' / '.join(row_checks)))
                lines.append('')
            remaining = [check for check in checks
                         if not any(is_similar_text(check, shown)
                                    for shown in displayed)]
            if remaining:
                lines += ['그 밖의 재확인 조건', '',
                          *('- ' + esc(check) for check in remaining), '']
            checks = []
            lines += ['<details><summary>교차 검토 상세 표 펼치기</summary>', '']
            for rows in comparisons:
                lines += ['| 구분 | 해석·전달 경로 | 반대 설명 | 다음 확인 | 근거 |', '|---|---|---|---|---|']
                for label, claim, counter, check, ids in rows:
                    cells = [esc(value) or '—' for value in (label, claim, counter, check)]
                    cells.append(evidence_refs(ids, sources_by_id))
                    lines.append('| ' + ' | '.join(cells) + ' |')
                lines.append('')
            lines += ['</details>', '']
        elif c.get('insights') or c.get('macro_links'):
            # Either side alone is enough to owe the reader the reason
            # the cross-review table is empty.
            reasons = diagnostic.get('empty_reasons') or \
                (c.get('cross_review_diagnostic') or {}).get('empty_reasons') or []
            lines += ['세 분석의 관측값과 본문 인용을 함께 대조할 수 없어 개별 확인 조건만 표시합니다.', '']
            lines += ['- 교차 검토 빈 결과 이유: ' + esc(reason) for reason in reasons[:3]]
            if reasons:
                lines.append('')
        if checks:
            lines+=['- '+esc(x) for x in checks]
        elif not comparisons:
            lines+=['재확인 조건이 없습니다. 검토 통과 논점이 없어 다음 확인할 항목을 정할 수 없습니다.']
        lines+=['']
        for note in c.get('macro_warnings', []):
            lines += ['- ' + esc(note)]
        if c.get('macro_warnings'):lines.append('')
        missing_rows = [row for row in c['coverage'] if row.get('status') != '검토 통과']
        passed = len(c['coverage']) - len(missing_rows)
        lines+=['<details><summary>누락 점검 및 분석 범위</summary>','',
                f"섹션 상태: 검토 통과 {passed}/{len(c['coverage'])}개 주제 · 누락 {len(missing_rows)}개" +
                (f" — {', '.join(esc(r['label']) for r in missing_rows)}" if missing_rows else ' — 누락 없음'),'',
                '### 누락 점검','', '| 검토 주제 | 상태 | 이유 |','|---|---|---|']
        for row in c['coverage']:lines.append('| '+' | '.join(esc(row[k]) for k in ('label','status','reason'))+' |')
        b=c['source_budget']
        lines+=['',f"AI 입력 출처: {b['selected']}/{b['available']}개. 재무표와 전체 근거 목록은 별도 보존.",'',
                *('- '+esc(w) for w in c['warnings'] if not re.match(r'^[FC]\d+ 제외:', w)),'', '</details>','', '<details><summary>논점별 근거 검토 기록</summary>','']
        for a in c['quality_audit']:
            lines+=['- '+esc(a['item_id'])+' '+('통과' if a['accepted'] else '제외')+': '+esc(a['reason'])]
            for quote in a.get('quotes',[]):
                text = quote['quote']
                lines+=['  - '+evidence_ref(quote['evidence_id'])+' / '+esc(quote['field'])+': '+esc(text[:240])+(' … (전문은 보고서 JSON)' if len(text)>240 else '')]
        lines+=['','</details>','']
    lines += technical_summary(result)
    lines += usage_summary_lines(result)
    limits = list(dict.fromkeys(result['warnings'] + deep.get('limits', [])))
    lines+=['## 수집·분석 한계','',
            f'<details><summary>수집·분석 한계 원문 {len(limits)}건 보기</summary>', '',
            *('- '+esc(w) for w in limits), '', '</details>', '',
            '## 전체 근거 목록','', '공시 접수 목록은 본문 분석 근거와 구분됩니다. 전체 원문 발췌와 계산 입력은 동일 실행의 reports/*.json에 보존됩니다. 아래는 출처 색인입니다.','']
    for s in result['sources']:
        url=s['url'].replace(' ','%20').replace('(','%28').replace(')','%29')
        lines+=[f"<a id=\"{s['id'].lower()}\"></a>", '', f"### {s['id']} · {esc(s['title'])}",'',
                f"[{esc(s['provider'])}]({url}) / {esc(s.get('content_scope',s['kind']))}" +
                ' · 자료 날짜: '+esc(s.get('observed_at') or s.get('observation_period') or '미확인')+' / 수집: '+esc(s.get('retrieved_at')),'']
    return '\n'.join(lines)+'\n'
