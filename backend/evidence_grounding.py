"""Deterministic observations and conservative checks; never substitute for semantic review."""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date
from common import decimal
from financials import LABELS
from typing import Annotated
from pydantic import StringConstraints

# Observed numbers are restored by code. Small models supply qualitative text only.
QualitativeText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]

TOPIC_FOLLOWUPS = {
    'growth': '다음 실적에서 동일 기간 매출과 수요 관련 설명을 확인합니다.',
    'profitability': '다음 실적에서 같은 기준의 이익률과 원가 변화를 확인합니다.',
    'cashflow': '다음 공시에서 영업현금흐름과 투자지출을 같은 기간으로 비교합니다.',
    'balance_sheet': '다음 공시에서 현금과 유동부채 및 차입 조건을 확인합니다.',
    'business': '다음 사업보고서에서 해당 사업·고객·계약의 변화를 확인합니다.',
    'capital_allocation': '다음 공시에서 투자지출·증자·배당 등 자본배분을 확인합니다.',
    'catalyst': '다음 공식 발표에서 해당 이정표의 진행 여부를 확인합니다.',
    'risk': '다음 공식 공시에서 해당 위험의 변화와 대응을 확인합니다.',
    'valuation': '같은 시점의 가격과 비교 가능한 실적 자료가 함께 확보되면 재검토합니다.',
    'fund_structure': '다음 공식 상품문서에서 운용 목표·비용·주요 위험의 변경을 확인합니다.',
}


def followup_for(topic):
    return TOPIC_FOLLOWUPS.get(topic, '다음 공식 자료에서 동일 항목을 재확인합니다.')


FRED_LABELS = {
    'DGS2': '미국 2년물 국채금리', 'DGS5': '미국 5년물 국채금리', 'DGS10': '미국 10년물 국채금리',
    'DGS30': '미국 30년물 국채금리', 'DFF': '미국 연방기금 실효금리(일별)',
    'DFII10': '미국 10년물 실질금리(TIPS)',
    'FEDFUNDS': '미국 연방기금 실효금리(월평균)', 'CPIAUCSL': '미국 소비자물가지수(CPI)',
    'PCEPI': '미국 PCE 물가지수', 'PCEPILFE': '미국 근원 PCE 물가지수(식품·에너지 제외)',
    'UNRATE': '미국 실업률', 'GDPC1': '미국 실질 GDP',
    'T10YIE': '미국 10년 기대인플레이션율', 'BAMLH0A0HYM2': '미국 하이일드 옵션조정 스프레드',
}


def source_json(source):
    try:
        result = json.loads(source.get('content', ''))
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


DATE_TOKEN = re.compile(r'(?<!\d)\d{4}-\d{2}(?:-\d{2})?(?![\d-])')
KOREAN_MONTH_RANGE = re.compile(
    r'(?<!\d)(\d{4})\s*년\s*(\d{1,2})\s*월\s*(?:부터|[~∼–—-])\s*(\d{1,2})\s*월')
KOREAN_DATE = re.compile(
    r'(?<!\d)(\d{4})\s*년\s*(\d{1,2})\s*월'
    r'(?:\s*(\d{1,2})\s*일(?!\s*(?:간|동안))'
    r'(?:\s*(?:부터|[~∼–—-])\s*(\d{1,2})\s*일(?!\s*(?:간|동안)))?)?')
MONTH_NAMES = ('January','February','March','April','May','June',
               'July','August','September','October','November','December')
ENGLISH_DATE = re.compile(r'\b('+'|'.join(MONTH_NAMES)+r')\s+(\d{1,2}),\s*(\d{4})(?!\d)',re.I)


def normalize_date_mentions(text):
    """Use the same date representation for prose and structured evidence."""
    def months(match):
        year, first, last = map(int,match.groups())
        return f'{year:04d}-{first:02d} ~ {year:04d}-{last:02d}'

    def korean(match):
        year, month = int(match[1]), int(match[2])
        prefix = f'{year:04d}-{month:02d}'
        start = prefix+'-'+match[3].zfill(2) if match[3] else prefix
        return start+' ~ '+prefix+'-'+match[4].zfill(2) if match[4] else start

    def english(match):
        month = MONTH_NAMES.index(match[1].title())+1
        return f'{match[3]}-{month:02d}-{int(match[2]):02d}'

    text = KOREAN_MONTH_RANGE.sub(months,normalized_digits(text))
    text = KOREAN_DATE.sub(korean,text)
    return ENGLISH_DATE.sub(english,text)


def cited_calendar_dates(text):
    valid = set()
    for value in DATE_TOKEN.findall(text):
        try:
            date.fromisoformat(value if len(value)==10 else value+'-01')
        except ValueError:
            continue
        valid.add(value)
    return valid


def numeric_tokens(text):
    text = normalize_date_mentions(text)
    # A calendar date must not license a separate numeric claim.
    text = re.sub(r'(?<!\d)\d{4}-\d{2}(?:-\d{2}(?:T[\d:.+Z-]+)?)?(?![\d-])', ' ', text)
    tokens = re.findall(r'(?<![A-Za-z0-9_.])[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?![0-9_.])', text)
    return {decimal(t.replace(',', '')) for t in tokens}


def normalized_digits(text):
    text=unicodedata.normalize('NFKC',str(text))
    return ''.join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in text)


def source_text(source):
    fields = ('title', 'content', 'observed_at', 'period_start', 'period_end',
              'observation_period', 'basis', 'document_date', 'filed')
    return ' '.join(str(source.get(k) or '') for k in fields)


def numeric_issues(text, sources):
    text = normalize_date_mentions(text)
    reference = normalize_date_mentions(' '.join(source_text(s) for s in sources))
    dates = cited_calendar_dates(reference)
    allowed = dates | {value[:7] for value in dates}
    missing_dates = set(DATE_TOKEN.findall(text)) - allowed
    components = set()
    for source in sources:
        for value in cited_calendar_dates(normalize_date_mentions(source_text(source))):
            year, month = map(int,value[:7].split('-'))
            components.add(decimal(year))
            if source.get('basis') == 'quarter':
                components.add(decimal((month - 1) // 3 + 1))
    missing = numeric_tokens(text) - numeric_tokens(reference) - components
    return ([f'원문에 없는 수치: {", ".join(str(n) for n in sorted(missing))}'] if missing else []) + (
        ['원문에 없는 날짜: ' + ', '.join(sorted(missing_dates))] if missing_dates else [])


def financial_period_issues(text,sources):
    """Reject explicit single-quarter labels unsupported by structured periods.

    Calendar-quarter labels are checked only for exact calendar-quarter inputs;
    non-calendar fiscal quarters are left to semantic review. YTD is never Q1.
    """
    text=normalized_digits(text)
    named=list(re.finditer(r'(\d{4})\s*년\s*(?:제\s*)?([1-4])\s*분기',text))
    if not named:return []
    periods=[]
    for s in sources:
        if s.get('kind') not in ('financial','financial_summary','calculation'):continue
        data=source_json(s)
        if data.get('basis'):
            periods.append(data)
        for row in data.get('inputs',[]):
            if isinstance(row,dict) and row.get('basis'):periods.append(row)
    if not periods:return []
    quarters=[p for p in periods if p.get('basis')=='quarter']
    calendar=set();uncertain=False
    for p in quarters:
        start=p.get('start',p.get('period_start','')) or ''
        end=p.get('end',p.get('period_end','')) or ''
        pairs={'01-01':'03-31','04-01':'06-30','07-01':'09-30','10-01':'12-31'}
        if len(start)>=10 and len(end)>=10 and pairs.get(start[5:])==end[5:] and start[:4]==end[:4]:
            calendar.add((int(end[:4]),(int(end[5:7])-1)//3+1))
        else:uncertain=True
    for match in named:
        # "3분기 누적" describes YTD, not a single quarter.
        if re.match(r'\s*(?:까지의?\s*)?(?:누적|YTD)',text[match.end():],re.I):continue
        if not quarters:return ['누적·연간 재무값을 근거 없는 단일분기로 설명함']
        if calendar and not uncertain and (int(match[1]),int(match[2])) not in calendar:
            return ['출처 기간과 다른 단일분기 표기']
    return []


BUSINESS_TERMS = {
    '수주잔고':r'수주\s*잔고|backlog|order\s*book',
    '고정가격 계약':r'고정\s*가격|fixed[\s-]*price',
    '발사사업':r'발사\s*(?:사업|서비스)|launch\s*(?:service|business|vehicle)',
    'HBM':r'\bHBM\w*\b|고대역폭\s*메모리',
    'DRAM':r'\bDRAM\b|디램',
}


QUOTE_RE = re.compile(r"[“\"]([^”\"]{12,})[”\"]|‘([^’\x27]{12,})’")
EVIDENCE_REF_RE = re.compile(r'E[0-9a-f]{12}(?![0-9a-f])')


def _squash(text):
    return re.sub(r'\s+', ' ', normalized_digits(str(text))).strip()


def citation_issues(text, sources):
    """Check that quoted fragments and evidence ids actually occur in the sources.

    Only long (>=12 chars) quoted fragments are checked: short phrases and
    paraphrases go through semantic review. A quote is accepted when its
    whitespace-normalised form is a substring of any source text.
    """
    issues = []
    references = [_squash(source_text(source)) for source in sources]
    for match in QUOTE_RE.finditer(text):
        fragment = _squash(match.group(1) or match.group(2) or '')
        if fragment and not any(fragment in reference for reference in references):
            issues.append('인용 구절이 원문에 없음: "' + fragment[:60] + '"')
    known = {s.get('id') for s in sources}
    unknown = sorted(set(EVIDENCE_REF_RE.findall(text)) - known)
    if unknown:
        issues.append('존재하지 않는 근거 식별자 인용: ' + ', '.join(unknown))
    return issues


def _recent_price_declines(data):
    observations = {}
    for row in data.get('observations') or []:
        if not isinstance(row, dict) or not isinstance(row.get('date'), str):
            continue
        try:
            day = date.fromisoformat(row['date'])
        except ValueError:
            continue
        try:
            value = decimal(row.get('value'))
        except (TypeError, ValueError, ArithmeticError):
            continue
        if value.is_finite() and value > 0:
            observations[day] = value
    latest = [observations[day] for day in sorted(observations)[-3:]]
    return len(latest) == 3 and latest[0] > latest[1] > latest[2]


def causal_scope_issues(text, sources):
    """Narrow guards against single-observation causal leaps and reversed causality.

    A single data point cannot establish a trend, a recession, or deflation,
    and a rate cut does not by itself depress demand (the mirror image of the
    rate-rise-stimulates error already guarded in evidence_scope_issues).
    """
    issues = []
    indicators = {}
    for source in sources:
        if source.get('kind') != 'indicator':
            continue
        data = source_json(source)
        if data.get('series_id'):
            indicators[data['series_id']] = data
    # (a) Trend / persistence claims from one or two observations only.
    trend_claim = re.search(r'(?:추세|지속|이어지|확산)(?:가|는|이|을|를)?\s*(?:나타나|보이|이어|확인|형성)', text)
    if trend_claim:
        counts = [len(d.get('observations') or []) for d in indicators.values()]
        if indicators and counts and max(counts) < 3:
            issues.append('관측 2개 이하만으로 추세·지속을 단정함; 최소 3개 이상의 관측 필요')
    # Limit this deterministic check to assertions. Scenarios, questions and
    # alternative explanations remain subject to the normal source review.
    for sentence in re.split(r'[.!?;\n]', text):
        if re.search(r'가능성|위험|우려|가정|시나리오|만약|경우|여부|아니|\b(?:risk|could|may|if|not)\b',
                     sentence, re.I):
            continue
        deflation = re.search(r'디플레이션(?:이|이란)?\s*(?:발생|시작|진입|확인)|'
                              r'디플레이션에\s*(?:진입|빠졌)|\bdeflation (?:has )?(?:begun|started)\b',
                              sentence, re.I)
        recession = re.search(r'경기\s*침체(?:가|에)?\s*(?:발생|시작|진입|확인|빠졌)|'
                              r'\brecession (?:has )?(?:begun|started)\b', sentence, re.I)
        if deflation:
            price_series = ('CPIAUCSL', 'PCEPI', 'PCEPILFE')
            if not any(_recent_price_declines(indicators.get(series, {})) for series in price_series):
                issues.append('디플레이션 단정에 필요한 최근 연속 물가 하락의 근거 부족')
        if recession and indicators and set(indicators) <= {'UNRATE'}:
            issues.append('실업률만으로 경기침체를 단정함; 다른 경기 지표 또는 침체 판정 원문 필요')
    # (c) Mirror image of the rate-rise error: a cut does not by itself depress demand.
    if indicators.keys() & {'FEDFUNDS', 'DFF', 'DGS2', 'DGS5', 'DGS10', 'DGS30', 'DFII10'}:
        cut = re.search(r'금리[^.!?\n]{0,12}(?:인하|하락)(?:이|은|가|으로)'
                        r'[^.!?\n]{0,24}(?:수요|소비|경제\s*활동|총수요)[^.!?\n]{0,10}'
                        r'(?:위축|감소|둔화|줄[이여])(?:하|한|해|할|시)', text)
        if cut and not re.search(r'않|못|없|불구|반영', cut.group(0)) and not re.search(
                r'지\s*(?:않|못)', text[cut.end():cut.end() + 8]):
            issues.append('표준 금리 전달 경로와 반대되는 직접 인과; 금리 인하 자체를 수요 위축 원인으로 설명함')
    # (d) "A 때문에 B" with only one of the two series in the sources.
    if re.search(r'(?:때문에|으로\s*인해|탓에|영향으로)[^.!?\n]{0,20}(?:상승|하락|증가|감소)', text):
        if len(indicators) <= 1 and re.search(r'(?:물가|실업|성장|금리).{0,12}(?:때문에|으로\s*인해)', text):
            issues.append('인과 연결의 한쪽 근거만 확보됨; 두 지표의 관측이 함께 필요함')
    return issues


def evidence_scope_issues(text,sources):
    """Narrow guards for observed small-model false positives, not a truth oracle."""
    reference=' '.join(source_text(s) for s in sources)
    issues=[]
    for label,pattern in BUSINESS_TERMS.items():
        if re.search(pattern,text,re.I) and not re.search(pattern,reference,re.I):
            issues.append('사업용어 근거 미확인: '+label+'; 관련 공시 본문 인용 필요')
    # A segment revenue figure cannot establish a change in launch cadence.
    launch_claim = r'발사\s*(?:활동|빈도|횟수|건수)(?:의|이|가)?\s*(?:활발|증가|확대|늘어|늘었|가속)'
    launch_source = (r'발사\s*(?:활동|빈도|횟수|건수)|'
                     r'launch(?:es)?\s+(?:activity|cadence|frequency|count|rates?)|'
                     r'(?:more|fewer|[0-9]+|higher)\s+(?:orbital\s+)?launches')
    if re.search(launch_claim,text,re.I) and not re.search(launch_source,reference,re.I):
        issues.append('사업용어 근거 미확인: 발사 활동·빈도. 부문 매출만으로 발사 활동 변화를 확인할 수 없음')
    test_claim = r'시험\s*(?:프로세스|이정표|과정)?(?:의|이|가)?\s*(?:성공적\s*완료가\s*지속|성공했|완료됐|완료되었|완료했다)'
    test_source = r'(?:completed|passed)\s+(?:[^.!?]{0,36})?test|test(?:ing)?\s+(?:was |is |has been )?(?:completed|passed)|시험[^.!?]{0,30}(?:완료했다|완료됐다|통과했다)'
    if re.search(test_claim,text,re.I) and not re.search(test_source,reference,re.I):
        issues.append('촉매 실현 근거 미확인: 예정된 시험과 완료된 시험을 구분해야 함')
    prerequisite = re.search(r'(?:first|initial) launch[^.]{0,80}(?:pending|following|after)[^.]{0,120}qualification test',reference,re.I)
    reversed_order = re.search(
        r'첫(?:\s*번째)?\s*발사(?:가|를|의)?\s*(?:(?:성공적(?:으로)?\s*)?완료\s*(?:된\s*)?)?'
        r'(?:이후|후에?|뒤에?|되면)[^.!?\n]{0,36}(?:자격|인수|인증|시험|품질\s*검증|수락)'
        r'[^.!?\n]{0,35}(?:완료|통과|실시|진행)',text)
    if prerequisite and reversed_order:
        issues.append('촉매의 선행 조건이 뒤바뀜: 인용 원문에서 시험 완료는 첫 발사의 전제 조건')
    # A rise may SIGNAL stronger demand. It does not by itself STIMULATE it.
    # Restrict this rule to explicit direct-causal language and rate evidence.
    series={source_json(s).get('series_id') for s in sources if s.get('kind')=='indicator'}
    if series & {'FEDFUNDS','DFF','DGS2','DGS5','DGS10','DGS30','DFII10'}:
        pattern=(r'금리[^.!?\n]{0,12}(?:상승|인상)(?:이|은|가|으로)'
                 r'[^.!?\n]{0,24}(?:경제\s*활동|총수요|소비|설비투자)[^.!?\n]{0,10}'
                 r'(?:촉진|부양)(?:해|하여|하고|하는|한다|할)')
        if re.search(pattern,text):issues.append('표준 금리 전달 경로와 반대되는 직접 인과; 금리 상승 자체를 경기 부양 원인으로 설명함')
        # '금리 인상이 수요를 늘린다'류의 직접 인과도 같은 오류다.
        # 부정·반영·불구 표현이 있으면 직접 인과로 보지 않는다.
        extra=(r'금리[^.!?\n]{0,12}(?:상승|인상)(?:이|은|가|으로)'
               r'[^.!?\n]{0,24}(?:수요|소비|경제\s*활동|총수요)[^.!?\n]{0,10}'
               r'(?:늘[리릴린려]|이끌|이끈|자극(?:하|한|해|할))')
        match=re.search(extra,text)
        if match and not re.search(r'않|못|없|불구|반영',match.group(0)) and not re.match(r'\s*지\s*(?:않|못)',text[match.end():match.end()+8]):
            issues.append('표준 금리 전달 경로와 반대되는 직접 인과; 금리 상승 자체를 수요 확대 원인으로 설명함')
        english=(r'(?:higher|rising|increased?)\s+(?:interest\s+)?rates?\b'
                 r'[^.!?\n]{0,40}(?:boost|stimulate|drive|increase|expand)\s+'
                 r'(?:economic\s+activity|aggregate\s+demand|consumption|demand|growth|sales)')
        match=re.search(english,text,re.I)
        if match and not re.search(r"\b(not|n't|never|despite|reflect|unlikely)\b",match.group(0),re.I):
            issues.append('표준 금리 전달 경로와 반대되는 직접 인과; 금리 상승 자체를 경기 부양 원인으로 설명함')
    issues.extend(causal_scope_issues(text, sources))
    issues.extend(citation_issues(text, sources))
    return issues


def observation_choices(sources):
    choices = []
    for source in sources:
        if source.get('kind') in ('quote', 'filing_index'):
            continue
        data = source_json(source)
        kind = source.get('kind')
        if kind in ('financial', 'financial_summary') and data.get('facts'):
            start = data.get('start', data.get('period_start')) or '시점'
            end = data.get('end', data.get('period_end'))
            values = '; '.join(f'{LABELS.get(f["metric"], f["metric"])} {f["value"]} {data.get("unit", "")}'
                               for f in data['facts'])
            text = f'{start} ~ {end} / {data.get("basis")} / {data.get("scope")}: {values}.'
        elif kind == 'calculation' and 'value' in data:
            text = (f'{data.get("start") or "시점"} ~ {data.get("end")} / {data.get("basis")} / '
                    f'{data.get("scope")}: {data.get("label", source["title"])} {data["value"]} {data.get("unit", "")}.')
        elif kind == 'indicator' and data.get('observations'):
            label = FRED_LABELS.get(data.get('series_id'), source['title'])
            obs = data['observations'][:3]
            text = label + ' / ' + str(data.get('units', '단위 미확인')) + ': ' + '; '.join(
                f'{r["date"]} = {r["value"]}' for r in obs) + '. 관측일은 대상 기간이며 발표 시각이 아님.'
        else:
            # Copy an actual contiguous source excerpt; do not invent a business observation.
            text = str(source.get('content') or source.get('title') or '')[:1000]
            if kind == 'news' and (len(text) < 80 or text.strip() == str(source.get('title', '')).strip()):
                continue
        if text.strip():
            choices.append({'observation_id': 'O' + str(len(choices)), 'evidence_id': source['id'], 'text': text})
    return choices


def review_contradicts_support(reason):
    # Korean particles immediately follow "false" in actual local-model output.
    return bool(re.search(r'\bsupported\s*[=:]\s*false(?![A-Za-z])', reason, re.I))


def indicator_issues(text, sources):
    text=normalized_digits(text)
    issues = []
    for source in sources:
        data = source_json(source)
        sid = data.get('series_id')
        obs = data.get('observations', [])
        if not sid or not obs:
            continue
        if sid in ('PCEPI', 'PCEPILFE') and re.search(r'실질\s*소비|real consumption', text, re.I):
            issues.append('PCE 물가지수를 실질 소비량/소비지출로 해석함')
        if sid in ('DGS2', 'DGS5', 'DGS10', 'DGS30') and re.search(r'(?:미국\s*)?(?:2|5|10|30)년물\s*(?:정책금리|기준금리)', text):
            issues.append('국채금리를 정책금리로 표시함')
        # Reject a complete observed-date/value mismatch even when both occur elsewhere in the series.
        dates = [value for value in DATE_TOKEN.findall(normalize_date_mentions(text)) if len(value)==10]
        if len(dates) == 1:
            row = next((r for r in obs if r.get('date') == dates[0]), None)
            values = numeric_tokens(text)
            if str(data.get('units','')).casefold() == 'percent':
                # '10년물' and '전년 대비' are descriptors, not observations in percent.
                values = {decimal(value.replace(',','')) for value in
                          re.findall(r'([-+]?\d[\d,]*(?:\.\d+)?)\s*(?:%|퍼센트)(?!\s*포인트)',text)}
            if row and values and decimal(row['value']) not in values:
                issues.append('지표 대상 날짜와 관측값이 일치하지 않음')
        frequency = str(data.get('frequency', '')).lower()
        duration = re.search(r'(\d+)\s*일\s*(?:간|동안)',text)
        if duration and 'daily' in frequency and len(obs)>=2:
            dates_used = sorted({r['date'] for r in obs[:3] if r.get('date')})
            if len(dates_used)>=2:
                elapsed = (date.fromisoformat(dates_used[-1])-date.fromisoformat(dates_used[0])).days
                if int(duration[1]) not in (elapsed,elapsed+1):
                    issues.append('관측 횟수를 실제 경과 일수로 잘못 표시함')
        if 'daily' in frequency and re.search(r'3개월|three.month', text, re.I):
            issues.append('제공된 일별 관측만으로 3개월 추세를 판단함')
    return issues

# Additional gates apply to explicit assertions. Conditional scenarios and questions
# still go through the original citation and semantic review.
METRIC_WORDS = {
    'revenue': r'매출(?:액)?(?!총이익|채권|원가|이익률)',
    'operating_income': r'영업이익(?!률)', 'net_income': r'(?:당기)?순이익(?!률)',
    'operating_cashflow': r'영업\s*현금\s*흐름', 'inventory': r'재고(?:자산)?',
    'cash': r'현금(?:및현금성자산|성자산|잔액)', 'ppe_purchases': r'유형자산\s*취득',
    'operating_margin': r'영업이익률', 'gross_margin': r'매출총이익률',
}
CHANGE = re.compile(r'(증가|상승|확대|개선|감소|하락|축소|악화)(?:했|됐|되었|하였다|했다|세를\s*보였)|'
                    r'(늘었|줄었|올랐|내렸)')
UP = {'증가','상승','확대','개선','늘었','올랐'}
PERIOD = re.compile(r'(?:[1-4]\s*분기\s*(?:까지(?:의)?\s*)?누적|(?:12|[369])\s*개월\s*누적|(?:12|[369])\s*개월|상반기|하반기|반기|'
                    r'연간|온기|\bFY\s*\d{4}|\bH[12]\b|\bQ[1-4]\b|(?:제\s*)?[1-4]\s*분기|단일\s*분기)',re.I)


def financial_rows(sources):
    rows = []
    for s in sources:
        data = source_json(s)
        base = dict(symbol=data.get('symbol') or tuple(s.get('symbols',[])),
                    start=data.get('start') or data.get('period_start'),
                    end=data.get('end') or data.get('period_end'), basis=data.get('basis'),
                    scope=data.get('scope'), unit=data.get('unit'))
        if s.get('kind') in ('financial','financial_summary'):
            rows.extend({**base,**fact} for fact in data.get('facts',[]) if isinstance(fact,dict))
        elif s.get('kind') == 'calculation':
            rows.append({**base,'metric':data.get('name'),'value':data.get('value')})
            rows.extend({**base,**item} for item in data.get('inputs',[]) if isinstance(item,dict))
    return rows


def period_fits(label, row):
    basis = row.get('basis')
    label = label.strip().upper()
    if label in ('연간','온기') or label.startswith('FY'):
        return basis == 'annual'
    start, end = row.get('start'), row.get('end')
    if '누적' in label or '개월' in label or '반기' in label or label in ('H1','H2'):
        if not start or not end:
            return False
        start, end = date.fromisoformat(start), date.fromisoformat(end)
        days = (end - start).days + 1
        match = re.search(r'([1-4])\s*분기|((?:12|[369]))\s*개월', label)
        months = int(match[1])*3 if match and match[1] else int(match[2]) if match else 6
        if label in ('하반기','H2') and (start.month,start.day)==(1,1):
            return False
        if label in ('상반기','H1') and (start.month,start.day)==(7,1):
            return False
        valid_basis = basis == 'ytd' or (months==3 and basis=='quarter') or (months==12 and basis=='annual')
        return valid_basis and abs(days-months*30.44) <= 15
    if basis != 'quarter':
        return False
    # For an actual calendar quarter, tie the value to its own named quarter.
    # Non-calendar fiscal labels require fiscal-year metadata and semantic review.
    match = re.search(r'Q([1-4])|([1-4])\s*분기',label)
    if match and start and end:
        calendar = {'01-01':'03-31','04-01':'06-30','07-01':'09-30','10-01':'12-31'}
        if start[:4]==end[:4] and calendar.get(start[5:])==end[5:]:
            return (int(end[5:7])-1)//3+1 == int(match[1] or match[2])
    return True


def change_signs(rows, sentence):
    """Use the most recent comparable pair for each explicitly requested basis."""
    labels = PERIOD.findall(sentence)
    if labels:
        rows = [r for r in rows if any(period_fits(label,r) for label in labels) or
                (r.get('basis')=='quarter' and re.search(r'전\s*분기|직전\s*분기|QoQ',sentence,re.I))]
    year = re.search(r'(\d{4})\s*년|\bFY\s*(\d{4})',sentence,re.I)
    yoy = re.search(r'전년|작년|YoY',sentence,re.I)
    qoq = re.search(r'전\s*분기|직전\s*분기|QoQ',sentence,re.I)
    groups = {}
    for row in rows:
        if not row.get('end') or row.get('value') is None:
            continue
        key = (row.get('metric'),row.get('symbol'),row.get('scope'),row.get('basis'),row.get('unit'))
        groups.setdefault(key,[]).append(row)
    signs = set()
    for series in groups.values():
        series.sort(key=lambda r:r['end'],reverse=True)
        current = next((r for r in series if (not year or r['end'].startswith(year[1] or year[2]))
                        and (not labels or any(period_fits(label,r) for label in labels))),None)
        if current is None:
            continue
        for prior in series:
            gap = (date.fromisoformat(current['end'])-date.fromisoformat(prior['end'])).days
            if gap<=0 or (yoy and not 357<=gap<=374) or (qoq and (current['basis']!='quarter' or not 70<=gap<=110)):
                continue
            if current.get('start') and prior.get('start'):
                start_gap = (date.fromisoformat(current['start'])-date.fromisoformat(prior['start'])).days
                if abs(gap-start_gap)>8:
                    continue
            delta = decimal(current['value']) - decimal(prior['value'])
            signs.add((delta>0)-(delta<0))
            break
    return signs


AMOUNT_IN_PROSE = re.compile(r'(?<![\w.])([-+]?\d[\d,]*(?:\.\d+)?)\s*(억|조|백만|천|million|billion)?\s*(USD|KRW|달러|원|%)(?![A-Za-z])', re.I)
MONEY_SCALE = {'억':100000000,'조':10**12,'백만':10**6,'천':1000,'million':10**6,'billion':10**9}
METRIC_ENGLISH = {'revenue':'revenue|sales','operating_income':'operating income|operating loss',
                  'net_income':'net income|net loss','operating_cashflow':'operating activities|operating cash flow',
                  'inventory':'inventor','cash':'cash','ppe_purchases':'capital expenditure',
                  'operating_margin':'operating margin','gross_margin':'gross margin'}


def period_value_issues(sentence, metric, rows, labels):
    if not labels or len(set(labels))!=1:
        return []
    hits = list(AMOUNT_IN_PROSE.finditer(sentence))
    if len(hits)!=1:
        return []
    value, scale, unit = hits[0].groups()
    unit = {'원':'KRW','달러':'USD'}.get(unit,unit.upper())
    value = decimal(value.replace(',','')) * MONEY_SCALE.get((scale or '').lower(),1)
    # Percent changes and level/margin amounts are different series.
    if unit=='%' and 'margin' not in metric:
        return []
    same_unit = [r for r in rows if str(r.get('unit','')).upper()==unit]
    if not same_unit:
        return ['재무 계정의 금액 단위·통화 불일치']
    matching = [r for r in same_unit if decimal(r['value'])==value]
    if not matching:
        # Rounded display values without a matched raw amount go through numeric and semantic review.
        return [] if scale else ['인용한 계정과 수치가 일치하지 않음']
    year = re.search(r'(\d{4})\s*년|\bFY\s*(\d{4})',sentence,re.I)
    valid = [r for r in matching if period_fits(labels[0],r)]
    if year:
        valid = [r for r in valid if str(r.get('end','')).startswith(year[1] or year[2])]
    if not valid:
        return ['해당 수치는 인용한 계정의 다른 기간 값임']
    return []


def explicit_narrative_change(sources, metric, signed):
    words = METRIC_WORDS[metric]+'|'+METRIC_ENGLISH[metric]
    direction = r'increas|grew|growth|rose|증가|상승|확대' if signed==1 else r'decreas|declin|fell|감소|하락|축소'
    for source in sources:
        if source.get('kind') not in ('filing_excerpt','news'):
            continue
        for sentence in re.split(r'(?<=[.!?])\s+',source.get('content','')):
            if re.search(words,sentence,re.I) and re.search(direction,sentence,re.I):
                return True
    return False


def financial_clauses(sentence):
    """Keep explicitly attributed period/metric/amount pairs separate."""
    parts = re.split(r'(?:(?<=이고)|(?<=이며)|(?<=였고)|(?<=였으며)|(?<=,))\s+', sentence)
    attributed = [part for part in parts if PERIOD.search(part) and AMOUNT_IN_PROSE.search(part)
                  and any(re.search(word, part) for word in METRIC_WORDS.values())]
    return parts if len(attributed) >= 2 else [sentence]


def interpretation_issues(text, sources, asset_type=None, topic=None):
    if asset_type == 'fund':
        if topic is not None and topic not in ('fund_structure','risk','catalyst','valuation'):
            return ['ETF 논점에 기업 재무·사업 주제를 적용함']
        fund_subject = r'(?:(?:이\s*|해당\s*|본\s*)?(?:펀드|ETF|상품)(?:\s*자체)?|(?:the\s+)?(?:fund|etf))'
        fund_metric = (r'(?:영업이익|순이익|당기순이익|매출|매출총이익|영업이익률|매출총이익률|'
                       r'수주잔고|영업현금흐름|현금흐름표|재고자산|설비투자|영업마진'
                       r'|revenue|sales|operating\s+income|net\s+income|operating\s+cash\s+flow)')
        if re.search(fund_subject + r"(?:의|는|가|에서|'s|’s)?\s*(?:자체\s*)?" + fund_metric, text, re.I):
            return ['ETF 자체를 영업 실적의 주체로 표시함']
        # A fund's own documents cannot establish a portfolio company's earnings.
        if any(re.search(word, text) for word in METRIC_WORDS.values()) and not any(
                s.get('kind') in ('financial', 'financial_summary', 'calculation') for s in sources):
            return ['기업 재무 수치를 뒷받침할 재무 근거 없음; ETF 상품 문서만으로 기업 실적을 서술함']
    if asset_type == 'company' and topic == 'fund_structure':
        return ['기업 주식에 ETF 상품 구조 논점을 적용함']
    if topic in ('business','catalyst','fund_structure') and not any(
            s.get('kind') in ('filing_excerpt','fund_document','news') for s in sources):
        return ['사업·경쟁·촉매 또는 상품 구조를 뒷받침할 본문 근거 없음']
    rows = financial_rows(sources)
    issues = []
    sentences = re.split(r'(?<=[다요음])\.\s*|[\n;]', normalized_digits(text))
    for sentence in (clause for line in sentences for clause in financial_clauses(line)):
        if not sentence:
            continue
        for metric, word in METRIC_WORDS.items():
            relevant = [r for r in rows if r.get('metric')==metric]
            if not relevant or not re.search(word,sentence):
                continue
            # Scope each test to a single metric. Multi-metric prose is also checked by the reviewer.
            if sum(bool(re.search(w,sentence)) for w in METRIC_WORDS.values()) > 1:
                continue
            labels = PERIOD.findall(sentence)
            observation = re.search(r'기록|집계|였|이고|이며|이다(?:\.|$)|나타났|달했|^[^:]*관측',sentence)
            movement = CHANGE.search(sentence)
            if not observation and not movement:
                continue
            issues.extend(period_value_issues(sentence,metric,relevant,labels))
            for label in labels:
                if not any(period_fits(label,r) for r in relevant):
                    issues.append('출처 기간과 다른 재무 계정 기간 표기')
                    break
            if movement:
                signed = 1 if (movement[1] or movement[2]) in UP else -1
                signs = change_signs(relevant,sentence)
                if signs != {signed}:
                    # A filing excerpt can itself establish a comparison. Semantic review
                    # must check its language and the applicable comparison period.
                    if signs or not explicit_narrative_change(sources,metric,signed):
                        issues.append('현재 수준을 근거 없는 증감 방향으로 서술했거나 비교 방향이 상반됨')
        rate_data = [source_json(s) for s in sources if s.get('kind') == 'indicator'
                     and source_json(s).get('series_id') in ('DGS2','DGS5','DGS10','DGS30','FEDFUNDS','DFF','DFII10')]
        rate_change = re.search(r'(?:국채금리|금리|수익률)(?:가|는|이|은)?\s*(상승|하락|올랐|내렸)(?:했|하였다|다|습니다)', sentence)
        if rate_change and len(rate_data)==1:
            obs = sorted(rate_data[0].get('observations',[]), key=lambda r:r['date'])
            if len(obs)<2 or ((decimal(obs[-1]['value'])-decimal(obs[-2]['value'])) *
                              (1 if rate_change[1] in ('상승','올랐') else -1)) <= 0:
                issues.append('거시 지표의 현재 수준과 최근 증감 방향 불일치')
    return list(dict.fromkeys(issues))
