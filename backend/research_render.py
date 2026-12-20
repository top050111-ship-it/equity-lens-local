# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Detailed Markdown output with financial tables, missing-topic checklist and audit trail."""
from __future__ import annotations
from common import decimal, now, write_private
from datetime import date
from financials import LABELS
from deep_research import TOPIC_LABELS
import json
import re
from evidence_grounding import observation_choices, source_json, FRED_LABELS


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


IMPACT_LABELS = {'positive': '긍정적일 가능성(조건부)', 'negative': '부정적일 가능성(조건부)',
                 'mixed': '방향이 엇갈림(조건부)', 'uncertain': '불확실'}


def conclusion_text(c):
    """One plain-language conclusion per company: what passed review, and its limits."""
    n = len(c.get('insights', []))
    missing = [row['label'] for row in c.get('coverage', []) if row.get('status') != '검토 통과']
    if c.get('status') != 'ok' or not n:
        return '검토를 통과한 논점이 없어 결론을 내릴 수 없습니다. 아래 누락 항목의 자료가 확보되면 다시 검토합니다.'
    base = f'검토를 통과한 논점 {n}개에 근거한 조건부 해석입니다. 확정적 결론이 아니며, 반대 설명과 재확인 조건을 함께 봐야 합니다.'
    if missing:
        base += f' 미충족 주제 {len(missing)}개({", ".join(missing)})가 있어 결론의 범위가 제한됩니다.'
    return base


def recheck_conditions(c):
    """Deduplicated re-check conditions from accepted insights and macro links."""
    seen = []
    for item in c.get('insights', []):
        if item.get('monitor'):
            seen.append(item['monitor'])
    for f in c.get('macro_links', []):
        if f.get('revisit_when'):
            seen.append(f['revisit_when'])
    return list(dict.fromkeys(seen))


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


def _scenario_cell(method, loss_label, status):
    if method['status'] != 'ok':
        label = {'insufficient_history': '이력 부족', 'insufficient_windows': '표본 부족'}.get(method['status'])
        label = label or {'disabled': '꺼짐', 'pending': '조회 중'}.get(status, '계산 불가')
        return label + (' · ' + esc(method['reason']) if method.get('reason') else '')
    text = (f"중앙값 {method['median']:.2%} · P10 {method['p10']:.2%} · P90 {method['p90']:.2%}"
            f" · {loss_label} {method['loss_frequency']:.2%} ({method['sample_count']:,}개)")
    return text + (' · ' + esc(method['note']) if method.get('note') else '')


def partial_summary_lines(result):
    """Headline status that cannot hide partial reasons.

    ``complete`` alone never renders as 완료 when partial reasons or a
    preliminary (intermediate) save are present; coverage-topic gaps are
    named separately as a checklist, not silently dropped.
    """
    reasons = [str(reason) for reason in result.get('partial_reasons', []) if reason]
    coverage = [str(item.get('reason')) for item in result.get('missing_items', [])
                if isinstance(item, dict) and item.get('section') == 'coverage']
    if result.get('preliminary'):
        lines = ['분석 단계: 중간 저장본 — 기술적 분석 진행 중이며 최종본이 아닙니다.']
    elif result.get('complete') and not reasons:
        lines = ['분석 단계: 완료']
    else:
        lines = ['분석 단계: 부분 완료 — 아래 사유를 확인하세요.']
    if reasons:
        lines += ['', '부분 완료 사유:', *('- ' + esc(reason) for reason in reasons)]
    if coverage:
        lines += ['', f'미충족 검토 주제 {len(coverage)}개:', *('- ' + esc(item) for item in coverage)]
    return lines + ['']


def usage_summary_lines(result):
    """Model usage/cost section; unmeasured cost is never shown as zero."""
    from model_usage import usage_lines
    summary = result.get('usage') or (result.get('diagnostics') or {}).get('usage')
    lines = ['## 모델 사용량·비용', '']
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


def portfolio_scenario_summary(result, heading='##'):
    scenario = result.get('portfolio_scenarios')
    if not scenario:
        return []
    lines = [heading + ' 포트폴리오 수익률 시나리오', '',
             '| 기간 | 과거 롤링 | 몬테카를로 |', '|---|---|---|']
    for row in scenario['horizons']:
        basis = '누적' if row['return_basis'] == 'cumulative' else '연환산(CAGR)'
        rolling = _scenario_cell(row['rolling'], '과거 구간 중 손실 비율', scenario['status'])
        monte_carlo = _scenario_cell(row['monte_carlo'], '모델 경로 중 손실 비율', scenario['status'])
        lines.append(f"| {row['months'] // 12}년 {basis} | {rolling} | {monte_carlo} |")
    lines += ['', 'P10과 P90은 관측 구간 또는 모델 경로의 하위·상위 10% 경계입니다.', '']
    if scenario['reason']:
        lines += ['**' + esc(scenario['reason']) + '**', '']
    coverage = scenario['coverage_pct']
    coverage_text = '미확인' if coverage is None else f'{coverage:.2f}%'
    lines += [f"- 보유 기준 {esc(scenario['snapshot_as_of'] or '미확인')} · "
              f"평가 갱신 {esc(scenario['valuation_at'] or '미확인')} · "
              f"보고서 기준 {esc(scenario['report_as_of'] or '미확인')} · 기준 통화 {esc(scenario['currency'])}",
              f"- 커버리지 {coverage_text} ({esc(scenario['coverage_scope'])} 대비 최근 완료월 수익률 확인 비중). "
              '스냅샷 밖 현금과 기타 자산의 비중은 확인할 수 없습니다.']
    if scenario['history_start']:
        lines.append(f"- 공통 월말 관측 {esc(scenario['history_start'])}~{esc(scenario['history_end'])} · "
                     f"연속 월수익률 {scenario['history_months']}개월")
    if scenario['history_limit']:
        lines.append('- ' + esc(scenario['history_limit']))
    settings = scenario['settings']
    lines += [f"- 완료월 기준 UTC · 마지막 완료월 {esc(scenario['last_completed_month'] or '미확인')} · "
              f"월말 직전 {settings['month_end_lag_days']}일 이내의 마지막 가격·환율 관측 사용",
              f"- 과거 롤링 최소 {settings['min_rolling_windows']}구간 · 몬테카를로 "
              f"{settings['block_months']}개월 블록 / 기간별 {settings['paths']:,}경로 / 시드 {settings['seed']} · "
              "1·5·10년 최소 이력 " + '·'.join(str(n) for n in settings['min_bootstrap_months']) + '개월']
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
    return lines + ['']


def render_deep_report(result,snapshot):
    deep=result['research_v2'];q=deep['quality']
    lines=['<!-- markdownlint-disable MD033 -->', '', '# EQUITY LENS · 공시 기반 심층 리서치','',
        '작성: '+esc(result['created_at'])+' / 저장 보유 수량 기준: '+esc(snapshot['as_of']),'',
        '**자동 생성 리서치 초안. 자료 관측·계산과 AI 검토 통과 해석을 구분합니다.**',
        '현재 공개자료를 사용합니다. 저장 수량 기준일의 과거 정보만 사용한 백테스트가 아닙니다. 현금 제외 주식 비중입니다.','',
        f"종목 분석 {q['verified_companies']}/{q['companies']} · 기업–거시 연결 {q['linked_companies']}/{q['companies']} · 통과 논점 {q['accepted_insights']}개",'',
        *partial_summary_lines(result),
        *usage_summary_lines(result),
        *portfolio_scenario_summary(result),
        '비중은 아래 시세 기준의 참고치입니다. 시세 갱신 실패 시 현재 비중이 아닙니다.', '',
        '| 종목 | 주식 내 비중 | 시세 기준 | 심층 분석 | 거시 연결 |','|---|---:|---|---|---|']
    by_symbol={p['symbol']:p for p in snapshot['positions']}
    for c in deep['companies']:
        position = by_symbol[c['symbol']]
        lines.append(f"| {esc(c['symbol'])} | {position['weight_pct']:.2f}% | {esc(position.get('price_at') or position.get('price_quality', '시각 미확인'))} | {c['status']} | {c['macro_status']} |")
    changes=deep.get('changes',{})
    if deep.get('replay'):
        replay=deep['replay']
        lines += ['', '재분석 범위: ' + ', '.join(esc(s) for s in replay['symbols']) +
                  ' / 원자료 수집 회차: ' + esc(replay.get('source_created_at')),
                  '새 자료 수집 없이 저장 자료를 재사용했습니다. 일부 종목 재분석의 완료는 전체 포트폴리오 완료와 별개입니다.', '']
    lines+=['','## 전회 대비 새 공시','',esc(changes.get('note','비교 기준 없음'))]
    for key in changes.get('new_event_keys',[]):lines.append('- '+esc(key))
    lines+=['','## 독립 거시 분석','']
    indicators = [(s, source_json(s)) for s in result['sources'] if s.get('kind') == 'indicator']
    if any(d.get('observations') for _,d in indicators):
        lines += ['### 코드로 정리한 지표 관측', '',
                  '아래 값은 수집 자료의 관측치입니다. AI 해석 통과 여부와 별개이며 대상 기간은 발표일이 아닙니다.', '',
                  '| 지표 | 대상 기간 | 값 | 단위 | 근거 |', '|---|---|---:|---|---|']
        for source,data in indicators:
            for row in data.get('observations', [])[:3]:
                lines.append('| ' + ' | '.join([esc(FRED_LABELS.get(data.get('series_id'), source['title'])),
                    esc(row['date']), esc(row['value']), esc(data.get('units')), evidence_ref(source['id'])]) + ' |')
    else:
        lines += ['표로 정리할 정량 지표 관측이 없습니다.', '']
    macro_findings = result['macro']['report']['findings']
    lines += ['', '### 근거 검토를 통과한 거시 해석', '',
              f'검토 통과 논점 {len(macro_findings)}개', '']
    for f in macro_findings:
        lines+=['### '+esc(f['subject']),'',esc(f['claim']),'',
            '- 반대 설명: '+esc(f['counterpoint']),'- 재검토 조건: '+esc(f['revisit_when']),
            '- 근거: '+', '.join(evidence_ref(e) for e in f['evidence_ids']),'']
    if not result['macro']['report']['findings']:lines+=['검토를 통과한 거시 논점 없음. 기업 분석과 구분해 보존합니다.','']
    if result['macro'].get('quality_audit') or result['macro']['status'] != 'ok':
        lines += ['<details><summary>거시 분석 진단</summary>', '',
                  '단계 상태: ' + esc(result['macro']['status']), '']
        for entry in result['macro'].get('quality_audit', []):
            lines.append('- ' + esc(entry['item_id']) + (' 통과: ' if entry['accepted'] else ' 제외: ') + esc(entry['reason']))
        if result['macro']['status'] != 'ok':
            lines += ['- ' + esc(note) for note in result['macro']['report'].get('limitations', [])]
        lines += ['', '</details>', '']
    for c in deep['companies']:
        symbol=c['symbol']
        is_fund = c.get('asset_type') == 'fund'
        lines+=['','## '+esc(symbol)+' · '+esc(by_symbol[symbol].get('name','')),'',
                ('ETF·펀드' if is_fund else '기업 주식')+' · '+esc(c['sector']),'',
                '### 결론','',esc(conclusion_text(c)),'',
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
            lines+=['금액은 원 통화 기본단위. 단일분기·누적·연간·시점 값을 구분하며 통화 변환·연율화를 하지 않았습니다.','',
                '| 계정 | 시작 | 종료 | 기간 유형 | 범위 | 값 | 단위 | 근거 |',
                '|---|---|---|---|---|---:|---|---|']
            latest={}
            for r in sorted(c['records'],key=lambda r:(r['end'],r['start']),reverse=True):
                latest.setdefault((r['metric'],r['basis'],r['unit'],r['scope']),r)
            for r in latest.values():
                lines.append('| '+' | '.join([esc(LABELS.get(r['metric'],r['metric'])),esc(r['start'] or '시점'),r['end'],esc(period_name(r)),esc(r['scope']),amount(r['value']),r['unit'],evidence_ref(r['evidence_id'])])+' |')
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
            lines+=['| 지표 | 기간 | 유형 | 값 | 단위 | 근거 |','|---|---|---|---:|---|---|']
            for r in c['metrics']:
                lines.append('| '+' | '.join([esc(r['label']),esc((r['start']+' ~ ' if r['start'] else '')+r['end']),esc(period_name(r)),amount(r['value']),esc(r['unit']),evidence_ref(r['evidence_id'])])+' |')
            if any('fcf' in r.get('name','').lower() for r in c['metrics']):
                lines+=['','FCF 참고치는 영업현금흐름에서 유형자산 취득 현금유출만 차감합니다. 회사가 발표한 FCF와 다를 수 있습니다. 금융업 해석에는 별도 검토가 필요합니다.']
        elif not is_fund:lines+=['기간·통화·계정 조건이 맞는 계산 입력이 부족하거나 계산 적용 대상이 아닙니다.']
        lines+=['','### 검토를 통과한 투자 논점','']
        for item in c['insights']:
            refs = ', '.join(evidence_ref(e) for e in item['evidence_ids'])
            lines+=['#### '+esc(item['title']),'']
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
                    '- 근거 · '+', '.join(evidence_ref(e) for e in f['evidence_ids']),'']
        if not c['macro_links']:lines+=['실제 연결을 뒷받침하는 검토 통과 논점 없음.','']
        lines+=['### 재확인 조건','']
        checks = recheck_conditions(c)
        if checks:
            lines+=['- '+esc(x) for x in checks]
        else:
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
    lines+=['## 수집·분석 한계','',*('- '+esc(w) for w in list(dict.fromkeys(result['warnings']+deep.get('limits',[])))),'',
            '## 전체 근거 목록','', '공시 접수 목록은 본문 분석 근거와 구분됩니다. 전체 원문 발췌와 계산 입력은 동일 실행의 reports/*.json에 보존됩니다. 아래는 출처 색인입니다.','']
    for s in result['sources']:
        url=s['url'].replace(' ','%20').replace('(','%28').replace(')','%29')
        lines+=[f"<a id=\"{s['id'].lower()}\"></a>", '', f"### {s['id']} · {esc(s['title'])}",'',
                f"[{esc(s['provider'])}]({url}) / {esc(s.get('content_scope',s['kind']))}",'',
                '자료 날짜: '+esc(s.get('observed_at') or s.get('observation_period') or '미확인')+' / 수집: '+esc(s.get('retrieved_at')),'']
    return '\n'.join(lines)+'\n'
