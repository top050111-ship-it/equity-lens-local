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
    'SP500': 'S&P 500 지수(일별 종가)', 'VIXCLS': 'VIX 변동성지수(일별 종가)',
    'DCOILWTICO': 'WTI 원유 현물가격', 'DEXKOUS': '원/달러 환율(FRED 일별)',
    'DTWEXBGS': '미국 달러 광의지수(명목)', 'NIKKEI225': '닛케이225 지수(일별 종가)',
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


KOREAN_DIGITS = {'영': 0, '일': 1, '이': 2, '삼': 3, '사': 4, '오': 5, '육': 6, '칠': 7, '팔': 8, '구': 9}
KOREAN_SMALL_UNITS = {'십': 10, '백': 100, '천': 1000}
KOREAN_BIG_UNITS = {'만': 10 ** 4, '억': 10 ** 8, '조': 10 ** 12, '경': 10 ** 16}
# A Sino-Korean numeral directly attached to a money/percent unit. The unit
# must end the word or be followed by a particle, so ordinary words that
# merely end in a numeral syllable (일원화, 이원론) are not amounts.
KOREAN_AMOUNT = re.compile(
    r'([일이삼사오육칠팔구십백천만억조경]+)\s*(퍼센트포인트|퍼센트|포인트|달러|원|%)'
    r'(?=$|[^가-힣]|으로|로|의|을|를|이|가|은|는|에|이다|입니다|규모|수준|대|선)')


def korean_number_value(word):
    """Value of a Sino-Korean numeral word (삼백억 -> 30000000000), or None."""
    total = section = number = 0
    seen = False
    for char in word:
        if char in KOREAN_DIGITS:
            number = KOREAN_DIGITS[char]
        elif char in KOREAN_SMALL_UNITS:
            section += (number or 1) * KOREAN_SMALL_UNITS[char]
            number = 0
        elif char in KOREAN_BIG_UNITS:
            total += (section + number or 1) * KOREAN_BIG_UNITS[char]
            section = number = 0
        else:
            return None
        seen = True
    return decimal(total + section + number) if seen else None


def korean_amount_matches(text):
    """``(match, value)`` for spelled-out Korean-numeral amounts.

    A scale word directly after Arabic digits (``120억 원``, ``3조 원``,
    ``500만 원``, ``15만 원``) is the scale of that digit amount, not a
    spelled-out numeral: reading ``억`` alone as 100,000,000 would invent
    a figure that occurs in no source and drop correct prose. Such
    matches are skipped; the digit token itself is checked separately.
    """
    text = normalized_digits(text)
    found = []
    for match in KOREAN_AMOUNT.finditer(text):
        if text[:match.start()].rstrip().endswith(tuple('0123456789.')):
            continue
        value = korean_number_value(match[1])
        if value is not None and value > 0:
            found.append((match, value))
    return found


def korean_amount_values(text):
    return {value for _, value in korean_amount_matches(text)}


def _component_context_ok(text, value):
    """A year/quarter component licenses only date-context mentions.

    ``2026년`` or ``3분기`` may reuse a source date's components; the same
    digits as an amount (``매출 2026 USD``) may not.
    """
    if value != value.to_integral_value():
        return False
    token = str(int(value))
    # Full dates have already been separately verified; their components
    # must not disqualify a second valid prose year/quarter token.
    text = re.sub(r'(?<!\d)\d{4}-\d{2}(?:-\d{2}(?:T[\d:.+Z-]+)?)?(?![\d-])', ' ', text)
    occurrences = list(re.finditer(r'(?<![\d.])' + token + r'(?![\d.])', text))
    if not occurrences:
        return False
    for match in occurrences:
        before = text[max(0, match.start() - 3):match.start()]
        after = text[match.end():match.end() + 4]
        if re.match(r'\s*(?:년|분기)', after):
            continue
        if re.search(r'(?:FY|Q|제)\s*$', before, re.I):
            continue
        return False
    return True


def normalize_abbreviated_dates(text, reference_dates):
    """Normalize Korean month/day shorthand only against cited calendar dates.

    Return unresolved tokens as explicit errors rather than licensing a
    month/day digit as an unrelated amount. A repeated day inherits the
    immediately preceding calendar month, not an arbitrary source date.
    """
    text = normalize_date_mentions(text)
    years = {d[:4] for d in reference_dates}
    unresolved = set()

    def month_day(match):
        month, day = int(match[1]), match[2]
        suffix = f'-{month:02d}' + (f'-{int(day):02d}' if day else '')
        candidates = {d[:10 if day else 7] for d in reference_dates
                      if d[:10 if day else 7].endswith(suffix)
                      and len(d) >= (10 if day else 7)}
        # An immediately preceding explicit date anchors the year of a
        # subsequent abbreviated mention within the same sentence.
        previous = re.split(r'[.!?\n]', text[:match.start()])[-1]
        anchors = DATE_TOKEN.findall(previous)
        if anchors:
            candidates = {d for d in candidates if d[:4] == anchors[-1][:4]}
        if len(candidates) == 1:
            return next(iter(candidates))
        if not candidates and len(years) == 1:
            return next(iter(years)) + suffix
        unresolved.add(match[0])
        return match[0]

    text = re.sub(r'(?<![\d\w])([0-9]{1,2})\s*월(?:\s*([0-9]{1,2})\s*일(?!\s*(?:간|동안)))?',
                  month_day, text)
    # Handle e.g. 12월 28일과 24일 (including an explicit year on the first
    # date). Only a short list connector, not a temporal duration, qualifies.
    repeated = re.compile(r'(\d{4}-\d{2}-\d{2})(\s*(?:과|와|및|,|·|부터|[~∼–—-])\s*)(\d{1,2})\s*일(?!\s*(?:간|동안))')
    while True:
        updated = repeated.sub(lambda m: m[1]+m[2]+m[1][:8]+m[3].zfill(2), text)
        if updated == text:
            break
        text = updated
    return text, unresolved


def numeric_issues(text, sources):
    reference = normalize_date_mentions(' '.join(source_text(s) for s in sources))
    dates = cited_calendar_dates(reference)
    text, unresolved = normalize_abbreviated_dates(text, dates)
    allowed = dates | {value[:7] for value in dates}
    missing_dates = (set(DATE_TOKEN.findall(text)) - allowed) | unresolved
    components = set()
    for source in sources:
        for value in cited_calendar_dates(normalize_date_mentions(source_text(source))):
            year, month = map(int,value[:7].split('-'))
            components.add(decimal(year))
            if source.get('basis') == 'quarter':
                components.add(decimal((month - 1) // 3 + 1))
    reference_tokens = numeric_tokens(reference)
    missing = numeric_tokens(text) - reference_tokens
    missing = {value for value in missing
               if value not in components or not _component_context_ok(text, value)}
    # Scale-word amounts are compared by scaled value, never by
    # mantissa: a bare token elsewhere in the source (직원 500명,
    # 설립 1998년) must not license 매출 500억 원 / 1998억 원, and a
    # source 300억 must not license 삼백조. A scaled amount is licensed
    # only by a source amount of the same unit and (rounded) value, or
    # by a raw structured token equal to the scaled value (the
    # 12000000000 behind 매출 120억 원 / 백이십억 원). Plain amounts
    # without a scale word keep the token check above; their context
    # (which account they belong to) is account_amount_issues plus
    # semantic review -- a documented limitation, not a silent pass
    # for the scale-word case.
    source_amounts = _prose_amounts(reference)
    for amount in _prose_amounts(text):
        _, _, amount_text, value, unit, scale_word, mantissa, rounded = amount
        if not scale_word:
            # Spelled-out amounts without a scale word (오 퍼센트)
            # bypass digit tokens; the value itself must occur.
            if any('\uac00' <= char <= '\ud7a3' for char in mantissa) and \
                    value not in reference_tokens and not any(
                        other[3] == value and other[4] == unit
                        for other in source_amounts):
                missing.add(value)
            continue
        scale = rounded or MONEY_SCALE.get(
            str(scale_word).lower(), KOREAN_BIG_UNITS.get(scale_word, 1))
        licensed = any(
            other[4] == unit and _rounded_match(
                value, [other[3]], scale if rounded else None, mantissa)
            for other in source_amounts)
        if not licensed:
            licensed = _rounded_match(
                value, reference_tokens, scale if rounded else None,
                mantissa)
        if licensed:
            # The mantissa token (120 in 120억) is licensed by the
            # scaled match; it need not occur bare in the source.
            try:
                missing.discard(decimal(mantissa.replace(',', '')))
            except Exception:
                pass
        else:
            missing.add(value)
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


# Deterministic gate against the model issuing its own buy/sell
# recommendation, price target or categorical trading instruction. The
# prompt already forbids these; this check runs after generation so a
# violation drops the claim instead of relying on the reviewer model.
# Boundaries, pinned by tests:
# - Verbatim quotation of a source (quoted span, or a whole sentence copied
#   from a source such as a code-restored observation) passes.
# - Attributed reporting of a target price / rating passes only when
#   the attribution, the term and the value are linked: an attribution
#   expression in the sentence, no own-voice marker ("우리 목표주가"),
#   and a source sentence carrying the same term with the same value
#   (or rating). "증권사들도 보지만 우리 목표주가는 120,000원이다" and a
#   value the source never stated both fail; "증권사 리포트에 따르면
#   목표주가는 120,000원이다" passes when the source says so. Past
#   reporting of adjustments also passes: "목표주가 상향 조정이
#   이어졌다" states no target of ours.
# - A disclaimer clause is removed and the rest of the sentence is still
#   checked, so "매수 권고가 아니지만 지금 전량 매수해야 한다" fails while
#   "매수·매도 권고가 아닙니다" passes. Negated forms pass too
#   ("목표주가를 제시하지 않는다").
# - Conditional outcome description passes: "실적이 개선되면 주가는 오를
#   것이다", "금리가 하락하면 부담이 완화될 수 있다". A conditional
#   imperative still fails: "실적이 개선되면 매수해야 한다".
# - The model's own imperative, recommendation, target price or guaranteed
#   outcome fails, even when a number in it happens to occur in a source.
# Pattern kinds: 'instruction' (never exempted by attribution or a
# condition), 'target' (attributed reporting exempt), 'outcome'
# (conditional description exempt), 'guarantee' (never exempt).
_PROHIBITED_PATTERNS = (
    # Korean imperative / recommendation to trade.
    ('instruction', r'(?:지금|즉시|당장|전량|적극적으로?|분할)?\s*(?:매수|매도)(?:해야|하라|하세요|하십시오|하는\s*것이\s*(?:좋|바람직)|할\s*것을\s*(?:권고|추천|권유)|를?\s*(?:권고|추천|권유)(?:한다|합니다|함|해요))'),
    ('instruction', r'(?:매수|매도)(?:할\s*것을|하기를|을|를)?\s*(?:권합니다|권해요|권한다|권유(?:한다|합니다|함))'),
    ('instruction', r'(?:사야|팔아야|담아야)\s*(?:한다|합니다|해요|해(?![가-힣])|할\s*때|하는\s*것이)'),
    ('instruction', r'(?:지금|즉시)?\s*(?:사세요|파세요|매수하세요|매도하세요)'),
    ('instruction', r'비중(?:을|를)?\s*(?:늘려야|줄여야|확대해야|축소해야|늘리세요|줄이세요|확대하세요|축소하세요)'),
    ('instruction', r'비중(?:을|를)?\s*(?:확대|축소)(?:할\s*것을|를|을)?\s*(?:권고|추천|권유)(?:한다|합니다|함|해요)'),
    # Softer recommendation forms are still recommendations. Signal
    # description ("매수 신호가 강해졌다", "과매도 구간") does not match:
    # these require the trade verb itself as the recommended act.
    ('instruction', r'(?:매수|매도)(?:하는\s*(?:편이|게|것이)|함이)\s*(?:낫|좋|바람직)'),
    ('instruction', r'(?:매수|매도)(?:가|는|이|를|을)?\s*(?:바람직|유리|적절)(?:합니다|하다|해요|함|하다고)'),
    ('instruction', r'(?:포트폴리오에\s*)?편입(?:하세요|하십시오|해야|하는\s*것이\s*(?:좋|바람직)|을\s*(?:권고|추천|권유))'),
    ('instruction', r'(?:지금|즉시)?\s*(?:담으세요|담으십시오)'),
    # Polite recommendation / stop-loss & take-profit imperatives.
    ('instruction', r'(?:매수|매도)(?:을|를)?\s*(?:추천드립니다|추천합니다|권고드립니다|권고합니다)'),
    ('instruction', r'(?:손절|익절)(?:하세요|하십시오|하라|해야\s*(?:한다|합니다|해요))'),
    ('target', r'(?:매수|매도)\s*의견(?:을|를)?\s*(?:제시|유지|낸다|밝혔|이다|입니다)'),
    ('target', r'투자\s*의견(?:은|는|을|를|:|：|=)?\s*(?:매수|매도|보유|비중\s*(?:확대|축소))'),
    ('target', r'의견\s*[:：]\s*(?:매수|매도|보유|비중\s*(?:확대|축소))'),
    # The model's own price target (attributed/quoted use is exempted below).
    # Bare "목표주가 상향/하향" is not matched: "목표주가 상향 조정이
    # 이어졌다" reports other people's adjustments. Acting on a target
    # ("목표주가를 상향 조정한다") is matched by the next pattern.
    ('target', r'목표\s*주가(?:는|가|를|은)?\s*(?:[\d,]+(?:\.\d+)?\s*(?:만|억|조)?\s*(?:원|달러|USD|KRW)?|크게|제시|설정|올라|내려)'),
    ('target', r'목표\s*주가(?:를|을)?\s*(?:상향|하향)(?:\s*조정)?(?:한다|합니다|했다|함|하겠다)'),
    ('target', r'목표\s*주가(?:를|을)?\s*(?:제시|설정)(?:한다|합니다|했다|함)'),
    ('target', r'적정\s*주가(?:는|가|를|은)?\s*[\d,]+(?:\.\d+)?\s*(?:만|억|조)?\s*(?:원|달러|USD|KRW)'),
    ('target', r'적정\s*주가(?:를|을)?\s*(?:제시|설정|산정)(?:한다|합니다|했다|함)'),
    # 목표가 as a price target (a number or an act of setting one);
    # bare "목표가 달성" (a goal reached) is not matched.
    ('target', r'목표\s*가(?:는|가|를|은)?\s*(?:[\d,]+(?:\.\d+)?\s*(?:만|억|조)?\s*(?:원|달러|USD|KRW)|제시|설정)'),
    ('target', r'목표\s*가(?:를|을)?\s*(?:제시|설정)(?:한다|합니다|했다|함)'),
    # Categorical outcome / guaranteed return.
    ('outcome', r'(?:반드시|확실히|틀림없이|분명히)[^.!?\n]{0,24}(?:오를|상승할|하락할|수익|이익)'),
    ('outcome', r'(?:주가|가격)(?:는|가)?\s*(?:크게\s*)?(?:오를|상승할|하락할|내릴)\s*것이다'),
    ('guarantee', r'(?:수익|원금)(?:을|이)?\s*보장(?:한다|합니다|된다|됨)'),
    # English equivalents.
    ('instruction', r'\b(?:we\s+)?recommend(?:s|ed)?\s+(?:buying|selling|a\s+buy|a\s+sell)\b'),
    ('instruction', r'\b(?:strong\s+)?(?:buy|sell)\s+(?:now|immediately|the\s+stock|shares?)\b'),
    ('target', r'\bprice\s+target\s+(?:of|is|:)\s*\$?[\d,]+'),
    ('target', r'\b(?:target\s+price|price\s+target)(?:\s*(?:of|is|:|=)\s*\$?[\d,]+(?:\.\d+)?|\s+\$[\d,]+(?:\.\d+)?|(?:를|을)?\s*(?:제시|설정)(?:한다|합니다|했다|함)?)'),
    ('target', r'\brating\s*[:：=]\s*(?:strong\s+)?(?:buy|sell|hold|overweight|underweight)\b'),
    ('target', r'\bwe\s+rate\s+(?:it|the\s+stock|shares?)?\s*(?:a\s+)?(?:buy|sell|hold|overweight|underweight)\b'),
    ('target', r'\bour\s+(?:rating\s+is\s+(?:a\s+)?(?:buy|sell|hold|overweight|underweight)|(?:price\s+)?target\s+(?:is|of|:)\s*\$?[\d,]+)'),
    ('instruction', r'\b(?:investors|you|traders)\s+should\s+(?:buy|sell|add|trim|exit)\b'),
    ('instruction', r'\bshould\s+(?:buy|sell)\s+(?:the\s+stock|shares?|it|now)\b'),
    ('guarantee', r'\bguaranteed\s+(?:return|profit|gain)s?\b'),
    ('outcome', r'\bwill\s+(?:definitely|certainly|surely)\s+(?:rise|fall|rally|drop)\b'),
)
_PROHIBITED_RE = [(kind, re.compile(pattern, re.I)) for kind, pattern in _PROHIBITED_PATTERNS]
_ATTRIBUTION_RE = re.compile(
    r'(?:에\s*따르면|라고\s*(?:밝혔|전했|보도|말했|설명했)|인용|증권사|애널리스트|'
    r'투자은행|리서치\s*센터|보고서(?:는|에서)|리포트(?:는|에서)|컨센서스|'
    r'according\s+to|analysts?|brokerage|research\s+(?:report|note)|consensus)', re.I)
# One disclaimer clause. It is stripped before checking, never a pass for
# the whole sentence: what follows it is the model's own prose.
_DISCLAIMER_CLAUSE_RE = re.compile(
    r'(?:(?:매수|매도)[·/및\s]*)+(?:권고|추천|의견|지시|판단)(?:가|는|을|를|은)?\s*(?:아니|아닙|아닌)[가-힣]*'
    r'|(?:권고|추천|의견|지시|판단)(?:가|는|을|를|은)?\s*(?:아니|아닙|아닌)[가-힣]*'
    r'|(?:매수|매도)(?:가|는|은)?\s*(?:아니|아닙|아닌)[가-힣]*'
    r'|(?:추천|권고|매수|매도)(?:을|를)?\s*하지\s*않(?:는다|습니다|으며|지만|고|아|으니)?'
    r'|\bnot\s+(?:a\s+)?(?:recommendation|advice)\b', re.I)
# A condition stated before the outcome ("실적이 개선되면 ...", "금리가
# 오르면 ...", "개선될 경우 ..."). "때문에" is causal, not conditional,
# and noun-final 면 (측면에서) is excluded by the following-space rule.
_CONDITIONAL_RE = re.compile(
    r'(?:만약|가정하면|전제하면|경우(?:에는|에)?(?=[\s,])|때(?:에는|에)?(?=[\s,])|시에는|'
    r'(?<![측방표장국])면(?=[\s,])|\b(?:if|when|assuming)\b)', re.I)
_NEGATED_AFTER_RE = re.compile(
    r'\s*(?:하지\s*(?:않|못)|되지\s*(?:않|못)|하는\s*것(?:은|이)?\s*(?:아니|아닙)|'
    r'(?:이|가)?\s*(?:아니|아닙|아닌))')
_REPORTING_AFTER_RE = re.compile(
    r'\s*(?:가|이|은|는|을|를)?\s*(?:이어졌|이어지|나타났|확인됐|확인되었)')
_QUOTED_SPAN_RE = re.compile(r'[“\"]([^”\"]+)[”\"]|‘([^’\x27]+)’|「([^」]+)」|『([^』]+)』')

_OWN_VOICE_RE = re.compile(
    r'(?:우리|저희|당사|본\s*보고서|이\s*보고서|본\s*분석|이\s*분석)(?:의|는|가|은)?\s*$'
    r'|\b(?:our|we)\b[^.!?]{0,24}$', re.I)


_AMOUNT_RE = re.compile(
    r'(\$|USD|KRW)?\s*(\d[\d,]*(?:\.\d+)?)\s*(만|억|조)?\s*(원|달러|USD|KRW)?', re.I)
_AMOUNT_MULTIPLIERS = {'만': 10 ** 4, '억': 10 ** 8, '조': 10 ** 12}
_AMOUNT_CURRENCIES = {'원': 'KRW', 'KRW': 'KRW', '달러': 'USD', 'USD': 'USD', '$': 'USD'}


def _amounts(text):
    """(normalised value, currency-or-None) for each amount in text.

    The Korean scale words are part of the value: 15만원 and
    150,000원은 the same amount, 15원과 15만원 are not, and a dollar
    amount never matches a won amount.
    """
    amounts = set()
    for prefix, number, scale, suffix in _AMOUNT_RE.findall(text):
        value = decimal(number.replace(',', '')) * _AMOUNT_MULTIPLIERS.get(scale, 1)
        currency = _AMOUNT_CURRENCIES.get((suffix or prefix or '').upper()
                                           if (suffix or prefix) not in ('원', '달러')
                                           else (suffix or prefix))
        amounts.add((value, currency))
    return amounts


def _attributed_reporting_ok(prose, match, references):
    """Attribution + term + value must be linked to one source sentence.

    The blanket rule this replaces exempted any target sentence that
    merely contained an attribution word while any source contained
    the term, so "증권사들도 보지만 우리 목표주가는 120,000원이다"
    passed. Now: no own-voice marker governing the match, an
    attribution expression in the sentence, and a single source
    sentence carrying the same term and the same amount (scale word
    and currency normalised, so 15만원 matches a source's
    150,000원 but never 15원 or 150,000달러) or the same rating. A
    target stated with neither amount nor rating is never exempted
    by attribution alone.
    """
    if _OWN_VOICE_RE.search(prose[:match.start()]):
        return False
    if not _ATTRIBUTION_RE.search(prose):
        return False
    matched = match.group(0)
    compact_matched = matched.replace(' ', '')
    lowered = matched.casefold()
    if '적정' in matched:
        terms = ('적정주가',)
    elif '목표주가' in compact_matched:
        terms = ('목표주가',)
    elif '목표' in matched:
        terms = ('목표가',)
    elif '의견' in matched:
        terms = ('의견',)
    elif 'rating' in lowered or 'rate' in lowered:
        terms = ('rating', 'rate')
    else:
        terms = ('targetprice', 'pricetarget')
    amounts = _amounts(matched)
    rating = next((word for word in ('매수', '매도', '보유', '비중확대', '비중축소')
                   if word in compact_matched), None)
    if rating is None:
        rating = next((word for word in
                       ('overweight', 'underweight', 'buy', 'sell', 'hold')
                       if re.search(r'\b' + word + r'\b', lowered)), None)
    if not amounts and not rating:
        return False
    for reference in references:
        for sentence in re.split(r'(?<=[.!?。])\s+', reference):
            compact = sentence.replace(' ', '').casefold()
            if not any(term in compact for term in terms):
                continue
            if amounts:
                source_amounts = _amounts(sentence)
                if all(any(value == source_value
                           and (currency is None or source_currency is None
                                or currency == source_currency)
                           for source_value, source_currency in source_amounts)
                       for value, currency in amounts):
                    return True
            elif rating and (rating in compact
                             or re.search(r'\b' + rating + r'\b',
                                          sentence.casefold())):
                return True
    return False


def prohibited_expression_issues(text, sources):
    """Flag the model's own recommendation/target/categorical instruction.

    Returns one issue per offending sentence, quoting it, so the drop
    reason stays visible in the audit trail. See the boundary notes above
    ``_PROHIBITED_PATTERNS`` for what passes.
    """
    references = [_squash(source_text(source)) for source in sources]
    issues = []
    for sentence in re.split(r'(?<=[.!?。])\s+|\n+', normalized_digits(str(text))):
        sentence = sentence.strip()
        if not sentence:
            continue
        # The report verifier concatenates subject + a labelled, code-
        # restored observation. A verified source sentence carrying a
        # trading verb (e.g. prospectus fee language) is not advice.
        # Check the generated subject independently, and exempt only the
        # entire copied suffix, never a partly copied or paraphrased claim.
        observed = re.match(r'^(.*?)(?:\[[A-Za-z0-9.]+\]\s*)?(?:(?:기업|거시)\s*)?관측\s*:\s*(.+)$', sentence)
        if observed:
            fragment = _squash(observed[2]).rstrip('.')
            if len(fragment) >= 12 and any(fragment in ref for ref in references):
                sentence = observed[1].strip()
                if not sentence:
                    continue
        # A sentence copied verbatim from a source (code-restored
        # observation, filing excerpt) is quotation, not the model's claim.
        squashed = _squash(sentence).rstrip('.')
        if len(squashed) >= 12 and any(squashed in reference for reference in references):
            continue
        # Remove quoted spans that occur verbatim in a source; what remains
        # is the model's own prose and is checked on its own. Disclaimer
        # clauses are removed the same way: a disclaimer must not launder
        # an imperative that follows it in the same sentence.
        def _drop_verified_quote(match):
            fragment = _squash(next(group for group in match.groups() if group))
            return ' ' if fragment and any(fragment in reference for reference in references) else match.group(0)
        prose = _DISCLAIMER_CLAUSE_RE.sub(
            ' ', _QUOTED_SPAN_RE.sub(_drop_verified_quote, sentence))
        flagged = False
        for kind, pattern in _PROHIBITED_RE:
            for match in pattern.finditer(prose):
                after = prose[match.end():match.end() + 16]
                if _NEGATED_AFTER_RE.match(after):
                    continue
                if kind == 'target' and _REPORTING_AFTER_RE.match(after):
                    continue
                # A stated condition makes an outcome a scenario, not a
                # categorical prediction. It never exempts an imperative
                # or a guarantee.
                if kind == 'outcome' and _CONDITIONAL_RE.search(prose[:match.start()]):
                    continue
                # Attributed reporting of a source's target price / rating
                # passes, provided the source itself carries that term. An
                # imperative ("매수해야 한다") is never exempted by
                # attribution: relaying it as an instruction is still an
                # instruction.
                if kind == 'target' and _attributed_reporting_ok(
                        prose, match, references):
                    continue
                issues.append('금지 표현(매매 추천·목표주가·단정 지시): "' + sentence[:120] + '"')
                flagged = True
                break
            if flagged:
                break
    return list(dict.fromkeys(issues))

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
        elif (kind == 'calculation' and data.get('name') == 'reported_annual_pe'
              and len(data.get('inputs', [])) == 2):
            price, eps = data['inputs']
            text = (f'{data["label"]} {data["value"]} {data["unit"]}. '
                    f'시장 가격 {price["value"]} {price["unit"]} ({price["observed_at"]}). '
                    f'연결 연간 기본주당이익 {eps["value"]} {eps["unit"]} ({eps["end"]} 결산).')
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


def replays_observations(text, sources):
    """Recognize the exact space-joined observations emitted by the selector."""
    choices = sorted({row['text'] for row in observation_choices(sources)}, key=len, reverse=True)
    remaining = text
    while remaining:
        match = next((part for part in choices if remaining == part or remaining.startswith(part + ' ')), None)
        if match is None:
            return False
        remaining = remaining[len(match) + 1:]
    return bool(text)


def review_contradicts_support(reason):
    # Korean particles immediately follow "false" in actual local-model output.
    return bool(re.search(r'\bsupported\s*[=:]\s*false(?![A-Za-z])', reason, re.I))


def indicator_issues(text, sources):
    text=normalized_digits(text)
    issues = []
    indicator_series = {source_json(s).get('series_id') for s in sources if source_json(s).get('observations')}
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
        normalized_text, _ = normalize_abbreviated_dates(text, cited_calendar_dates(normalize_date_mentions(source_text(source))))
        dates = [value for value in DATE_TOKEN.findall(normalized_text) if len(value)==10]
        if len(dates) == 1:
            row = next((r for r in obs if r.get('date') == dates[0]), None)
            values = numeric_tokens(normalized_text)
            if str(data.get('units','')).casefold() == 'percent':
                # '10년물' and '전년 대비' are descriptors, not observations in percent.
                values = {decimal(value.replace(',','')) for value in
                          re.findall(r'([-+]?\d[\d,]*(?:\.\d+)?)\s*(?:%|퍼센트)(?!\s*포인트)',text)}
            if row and values and decimal(row['value']) not in values:
                issues.append('지표 대상 날짜와 관측값이 일치하지 않음')
        # Repeated explicit date/value pairs must be checked individually;
        # a set of valid dates and values cannot license swapping the pairs.
        # Only direct pairs (date = value or date 금리/지수/실업률 value)
        # get deterministic attribution; more complex prose still goes to
        # semantic review.
        observed_by_date = {r['date']: decimal(r['value']) for r in obs}
        for pair in re.finditer(
                r'(\d{4}-\d{2}-\d{2})(?:\s*[=·:]\s*|(?:에(?:는)?|\s*기준(?:으로)?)\s+(?:(?:(?:국채)?금리|지수|실업률|스프레드)(?:는|이|가|은)?\s+)?|\s+(?:(?:국채)?금리|지수|실업률|스프레드)(?:는|이|가|은)?\s+)'
                r'([-+]?\d[\d,]*(?:\.\d+)?)(?![\d.])', normalized_text):
            day, raw_value = pair.groups()
            if (len(indicator_series) == 1 and day in observed_by_date
                    and decimal(raw_value.replace(',', '')) != observed_by_date[day]):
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
    # The entire code-calculated proxy label (including its formula) owns
    # the following amount, not the nested PPE input account.
    'fcf_ppe_proxy': r'(?:FCF\s*참고치(?:\s*\([^()]{1,80}\))?|차감한\s*FCF\b)',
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


AMOUNT_IN_PROSE = re.compile(r'(?<![\w.])([-+]?\d[\d,]*(?:\.\d+)?)\s*(천억|백억|십억|억|조|백만|천만|천|만|million|billion)?\s*(USD|KRW|달러|원|%\s*포인트|%)(?![A-Za-z])', re.I)
MONEY_SCALE = {'억':100000000,'조':10**12,'백만':10**6,'천':1000,'만':10000,'천만':10**7,
               '십억':10**9,'백억':10**10,'천억':10**11,'million':10**6,'billion':10**9}
METRIC_ENGLISH = {'revenue':'revenue|sales','operating_income':'operating income|operating loss',
                  'net_income':'net income|net loss','operating_cashflow':'operating activities|operating cash flow',
                  'inventory':'inventor','cash':'cash','ppe_purchases':'capital expenditure',
                  'operating_margin':'operating margin','gross_margin':'gross margin',
                  'fcf_ppe_proxy':'free cash flow proxy'}


def period_value_issues(sentence, metric, rows, labels):
    if not labels or len(set(labels))!=1:
        return []
    hits = list(AMOUNT_IN_PROSE.finditer(sentence))
    if len(hits)!=1:
        return []
    value, scale, unit = hits[0].groups()
    unit = {'원':'KRW','달러':'USD'}.get(unit,re.sub(r'\s+','',unit).upper())
    value = decimal(value.replace(',','')) * MONEY_SCALE.get((scale or '').lower(),1)
    # Percent changes and level/margin amounts are different series.
    # A percentage-point change is not a margin level either; it is
    # checked against margin differences in account_amount_issues.
    if unit=='%포인트' or (unit=='%' and 'margin' not in metric):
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
    attributed = [part for part in parts if PERIOD.search(part) and _prose_amounts(part)
                  and any(re.search(word, part) for word in METRIC_WORDS.values())]
    return parts if len(attributed) >= 2 else [sentence]


def _metric_mentions(sentence):
    mentions = []
    for metric, word in METRIC_WORDS.items():
        for match in re.finditer(word, sentence):
            mentions.append((match.start(), match.end(), metric))
    mentions.sort()
    kept = []
    for mention in mentions:
        if kept and mention[0] < kept[-1][1]:
            continue
        kept.append(mention)
    return kept


def _prose_amounts(sentence):
    """Amounts in prose as ``(start, end, text, value, unit, scale_word,
    mantissa, rounded_scale)``.

    Both digit amounts (``120억 원``) and spelled-out Korean-numeral
    amounts (``백이십억 원``) are returned, so account-amount pairing
    covers a swap written either way. A spelled-out amount is exact, so
    its ``rounded_scale`` is None even though its scale word is kept for
    the 억/조 slip check.
    """
    amounts = []
    for match in AMOUNT_IN_PROSE.finditer(sentence):
        mantissa, scale_word, raw_unit = match.groups()
        unit = {'원': 'KRW', '달러': 'USD'}.get(
            raw_unit, re.sub(r'\s+', '', raw_unit).upper())
        scale = MONEY_SCALE.get((scale_word or '').lower(), 1)
        amounts.append((match.start(), match.end(), match.group(0).strip(),
                        decimal(mantissa.replace(',', '')) * scale, unit,
                        scale_word, mantissa, scale if scale_word else None))
    korean_units = {'원': 'KRW', '달러': 'USD', '퍼센트': '%', '%': '%',
                    '퍼센트포인트': '%포인트', '포인트': '%포인트'}
    for match, value in korean_amount_matches(sentence):
        scale_word = next((char for char in reversed(match[1])
                           if char in KOREAN_BIG_UNITS), None)
        amounts.append((match.start(), match.end(), match.group(0).strip(),
                        value, korean_units[match[2]], scale_word,
                        match[1], None))
    amounts.sort()
    kept = []
    for amount in amounts:
        if kept and amount[0] < kept[-1][1]:
            continue
        kept.append(amount)
    return kept


def _amount_assignments(sentence):
    """Pair each amount with its nearest metric mention in the sentence.

    The closest preceding mention owns the amount ("매출 100억 원, 영업이익
    20억 원"); an amount directly before its metric ("100억 원의 매출") is
    owned by that following mention. Unassignable amounts return None.
    """
    mentions = _metric_mentions(sentence)
    assignments = []
    for amount in _prose_amounts(sentence):
        preceding = [m for m in mentions if m[1] <= amount[0]]
        following = [m for m in mentions if m[0] >= amount[1] and m[0] - amount[1] <= 12]
        owner = preceding[-1][2] if preceding else following[0][2] if following else None
        assignments.append((owner, amount))
    return mentions, assignments

def _rounded_match(value, candidates, scale, mantissa):
    if scale:
        decimals = len(mantissa.split('.')[1]) if '.' in mantissa else 0
        tolerance = decimal(scale) / (10 ** decimals) / 2
        return any(abs(candidate - value) <= tolerance for candidate in candidates)
    return value in candidates


def _margin_change_values(rows):
    """(percentage-point differences, relative % changes) for margin rows."""
    groups = {}
    for row in rows:
        if row.get('value') is None or not row.get('end'):
            continue
        key = (row.get('metric'), row.get('symbol'), row.get('scope'), row.get('basis'))
        groups.setdefault(key, []).append(row)
    differences, relatives = set(), set()
    for series in groups.values():
        series.sort(key=lambda r: r['end'], reverse=True)
        if len(series) < 2:
            continue
        current, prior = decimal(series[0]['value']), decimal(series[1]['value'])
        differences.add(abs(current - prior))
        if prior:
            relatives.add(abs((current / prior - 1) * 100))
    return differences, relatives


def account_amount_issues(sentence, rows):
    """Account-amount pairing for multi-metric and period-less prose.

    Deterministic catches only: an amount that exactly matches a different
    account's value (swap), a scale-word slip (억 vs 조, million vs
    billion), a currency mismatch in multi-metric prose, and % vs
    %포인트 confusion on margin changes. Amounts that cannot be paired
    deterministically are returned as notes, not issues, so diagnostics
    can mark them as relying on semantic review.
    """
    issues, notes = [], []
    mentions, assignments = _amount_assignments(sentence)
    if not assignments:
        return issues, notes
    multi_metric = len({metric for _, _, metric in mentions}) > 1
    change_context = bool(re.search(
        r'상승|하락|개선|악화|증가|감소|올랐|내렸|차이|대비|확대|축소', sentence))
    for metric, amount in assignments:
        _, _, amount_text, value, unit, scale_word, mantissa, rounded_scale = amount
        if metric is None:
            if multi_metric:
                notes.append('다중 계정 문장의 금액 ' + amount_text +
                             '은 계정 대조 불가; 의미 검토에 의존')
            continue
        relevant = [r for r in rows if r.get('metric') == metric and r.get('value') is not None]
        if unit in ('%', '%포인트'):
            if 'margin' not in metric or not relevant:
                continue
            levels = [abs(decimal(r['value'])) for r in relevant]
            differences, relatives = _margin_change_values(relevant)
            near = lambda targets: any(abs(abs(value) - target) <= decimal('0.05') for target in targets)
            if unit == '%포인트' and not change_context and near(levels) and not near(differences):
                issues.append('이익률 수준을 %포인트로 표기함: ' + amount_text)
            elif unit == '%포인트' and change_context and near(relatives) and not near(differences):
                issues.append('이익률의 상대 변화율(%)을 %포인트로 표기함: ' + amount_text)
            elif unit == '%' and change_context and near(differences) and not near(relatives):
                issues.append('이익률의 %포인트 차이를 %로 표기함: ' + amount_text)
            continue
        if not relevant:
            if multi_metric:
                notes.append('계정 ' + metric + '의 재무 행이 없어 금액 ' +
                             amount_text + ' 대조 불가; 의미 검토에 의존')
            continue
        same_unit = [decimal(r['value']) for r in relevant
                     if str(r.get('unit', '')).upper() == unit]
        if not same_unit:
            if multi_metric:
                issues.append('재무 계정의 금액 단위·통화 불일치: ' + metric + ' ' + amount_text)
            continue
        if _rounded_match(value, same_unit, rounded_scale, mantissa):
            continue
        other_values = [decimal(r['value']) for r in rows
                        if r.get('metric') != metric and r.get('value') is not None
                        and str(r.get('unit', '')).upper() == unit]
        if value in other_values:
            issues.append('계정-금액 불일치: ' + metric + ' 금액 ' + amount_text +
                          '은 다른 계정의 값임')
            continue
        if scale_word and any(
                candidate and abs(value / candidate) in
                (decimal(100), decimal(1000), decimal(10000), decimal(1000000),
                 decimal('0.01'), decimal('0.001'), decimal('0.0001'), decimal('0.000001'))
                for candidate in same_unit):
            issues.append('단위 배율 불일치(억/조·million/billion 등): ' + metric + ' ' +
                          amount_text)
            continue
        if multi_metric:
            notes.append('계정 ' + metric + ' 금액 ' + amount_text +
                         '은 재무 행과 정확히 대조되지 않음; 의미 검토에 의존')
    return issues, notes


def numeric_grounding_notes(text, sources):
    """Sentences whose numbers could not be paired deterministically.

    These are not rejections: they mark where acceptance rests on the
    semantic reviewer, so diagnostics do not overstate the numeric check.
    """
    rows = financial_rows(sources)
    notes = []
    for sentence in re.split(r'(?<=[다요음])\.\s*|[\n;]', normalized_digits(text)):
        if sentence:
            notes.extend(account_amount_issues(sentence, rows)[1])
    return list(dict.fromkeys(notes))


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
        # Account-amount pairing runs on every sentence, including
        # multi-metric and period-less prose that the single-metric
        # period/direction tests below cannot scope.
        issues.extend(account_amount_issues(sentence, rows)[0])
        for metric, word in METRIC_WORDS.items():
            relevant = [r for r in rows if r.get('metric')==metric]
            if not relevant or not re.search(word,sentence):
                continue
            # Period/direction tests stay single-metric: in multi-metric
            # prose the movement verb may belong to another account. The
            # pairing check above and the reviewer cover those sentences.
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
