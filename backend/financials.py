# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Period-safe financial normalization. All arithmetic uses Decimal, never an LLM.
No TTM synthesis, automatic annualization, consensus or valuation estimates.
"""
from __future__ import annotations
from collections import defaultdict
from datetime import date, timedelta
import json
import re
from common import decimal, evidence

# Ordered, exact standard concepts. Do not infer a company-extension's meaning.
SEC_TAGS = {
    'revenue': ['us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax',
                'us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax',
                'us-gaap:Revenues', 'us-gaap:SalesRevenueNet', 'ifrs-full:Revenue'],
    'operating_income': ['us-gaap:OperatingIncomeLoss', 'ifrs-full:ProfitLossFromOperatingActivities'],
    'net_income': ['us-gaap:ProfitLoss', 'us-gaap:NetIncomeLoss', 'ifrs-full:ProfitLoss'],
    'basic_eps': ['us-gaap:EarningsPerShareBasic', 'ifrs-full:BasicEarningsLossPerShare'],
    'gross_profit': ['us-gaap:GrossProfit', 'ifrs-full:GrossProfit'],
    'cost_of_revenue': ['us-gaap:CostOfRevenue'],
    'operating_cashflow': ['us-gaap:NetCashProvidedByUsedInOperatingActivities',
                           'ifrs-full:CashFlowsFromUsedInOperatingActivities'],
    'ppe_purchases': ['us-gaap:PaymentsToAcquirePropertyPlantAndEquipment',
                      'ifrs-full:PurchaseOfPropertyPlantAndEquipment'],
    'cash': ['us-gaap:CashAndCashEquivalentsAtCarryingValue', 'ifrs-full:CashAndCashEquivalents'],
    'assets': ['us-gaap:Assets', 'ifrs-full:Assets'],
    'liabilities': ['us-gaap:Liabilities', 'ifrs-full:Liabilities'],
    'equity': ['us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest',
               'us-gaap:StockholdersEquity', 'ifrs-full:Equity'],
    'current_assets': ['us-gaap:AssetsCurrent', 'ifrs-full:CurrentAssets'],
    'current_liabilities': ['us-gaap:LiabilitiesCurrent', 'ifrs-full:CurrentLiabilities'],
    'inventory': ['us-gaap:InventoryNet', 'ifrs-full:Inventories'],
}
INSTANT = {'cash', 'assets', 'liabilities', 'equity', 'current_assets', 'current_liabilities', 'inventory'}
# Periodic reports plus registration statements. A newly listed issuer
# (for example an S-1 IPO) may have no 10-K/10-Q yet; excluding S-1/F-1
# facts made its pre-listing financials silently absent instead of
# included with their registration-statement provenance named.
SEC_PERIODIC_FORMS = ('10-K', '10-Q', '20-F', '40-F',
                      '10-K/A', '10-Q/A', '20-F/A', '40-F/A')
SEC_REGISTRATION_FORMS = ('S-1', 'S-1/A', 'F-1', 'F-1/A')
SEC_INTERIM_FORMS = ('6-K', '6-K/A')
SEC_FINANCIAL_FORMS = SEC_PERIODIC_FORMS + SEC_INTERIM_FORMS + SEC_REGISTRATION_FORMS

def sec_form_rank(record):
    # Tagged interim disclosures are usable, but periodic reports supersede
    # them for the same period; registrations remain the last resort.
    if record.get('registration_statement'):
        return 2
    return 1 if record.get('form') in SEC_INTERIM_FORMS else 0
LABELS = {'revenue': '매출액', 'operating_income': '영업이익', 'net_income': '당기순이익',
          'basic_eps': '기본주당이익', 'gross_profit': '매출총이익', 'cost_of_revenue': '매출원가', 'operating_cashflow': '영업현금흐름',
          'ppe_purchases': '유형자산 취득 현금유출', 'cash': '현금및현금성자산',
          'assets': '자산총계', 'liabilities': '부채총계', 'equity': '자본총계',
          'current_assets': '유동자산', 'current_liabilities': '유동부채', 'inventory': '재고자산'}
DART_NAMES = {
    'revenue': ['매출액', '수익(매출액)', '영업수익'],
    'operating_income': ['영업이익', '영업이익(손실)', '영업손익'],
    'net_income': ['당기순이익', '당기순이익(손실)', '분기순이익', '분기순이익(손실)',
                   '반기순이익', '반기순이익(손실)'],
    'gross_profit': ['매출총이익', '매출총이익(손실)'],
    'cost_of_revenue': [],  # exact SEC concept only; no inferred DART alias
    'operating_cashflow': ['영업활동현금흐름', '영업활동으로인한현금흐름', '영업활동으로부터의현금흐름'],
    'ppe_purchases': ['유형자산의취득', '유형자산취득'],
    'cash': ['현금및현금성자산'], 'assets': ['자산총계'], 'liabilities': ['부채총계'],
    'equity': ['자본총계'], 'current_assets': ['유동자산'],
    'current_liabilities': ['유동부채'], 'inventory': ['재고자산'],
}


def iso(value):
    return date.fromisoformat(str(value)[:10])


def number(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace(',', '')
    if text in ('', '-', '.', 'N/A'):
        return None
    if text.startswith('(') and text.endswith(')'):
        text = '-' + text[1:-1]
    try:
        return str(decimal(text))
    except ValueError:
        return None


def duration_basis(start, end):
    days = (iso(end) - iso(start)).days + 1
    if 70 <= days <= 105:
        return 'quarter'
    if 150 <= days <= 205 or 240 <= days <= 300:
        return 'ytd'
    if 330 <= days <= 380:
        return 'annual'
    return None


def sec_records(payload, symbol, currency='USD', cutoff=None):
    cutoff = cutoff or date.today().isoformat()
    candidates, warnings = defaultdict(list), []
    for metric, tags in SEC_TAGS.items():
        unit = currency + '/shares' if metric == 'basic_eps' else currency
        for priority, full_tag in enumerate(tags):
            taxonomy, tag = full_tag.split(':', 1)
            units = payload.get('facts', {}).get(taxonomy, {}).get(tag, {}).get('units', {})
            for row in units.get(unit, []):
                try:
                    end, filed = iso(row['end']).isoformat(), iso(row['filed']).isoformat()
                    if filed > cutoff or end > cutoff or row.get('form') not in SEC_FINANCIAL_FORMS:
                        continue
                    # Only exact standard IFRS concepts in a tagged foreign
                    # issuer interim report. Untagged exhibits stay excerpts.
                    if row.get('form') in SEC_INTERIM_FORMS and taxonomy != 'ifrs-full':
                        continue
                    start = row.get('start')
                    basis = 'instant' if metric in INSTANT and not start else duration_basis(start, end) if start else None
                    value = number(row.get('val'))
                    accession = str(row.get('accn', ''))
                    if (not basis or value is None or not re.fullmatch(r'\d{10}-\d{2}-\d{6}', accession)
                            or (metric == 'basic_eps' and basis != 'annual')):
                        continue
                    record = dict(symbol=symbol, metric=metric, value=value, unit=unit,
                                  start=start or '', end=end, basis=basis, scope='consolidated',
                                  tag=full_tag, filed=filed, accession=accession, provider='SEC',
                                  form=row.get('form'),
                                  registration_statement=row.get('form') in SEC_REGISTRATION_FORMS)
                    candidates[(metric, start or '', end, basis, unit)].append((priority, record))
                except (ValueError, TypeError, KeyError):
                    continue
    records = []
    for key, items in candidates.items():
        # Form precedence applies across standard concept aliases. A
        # preferred tag from an older registration cannot mask a subsequent
        # periodic disclosure under another accepted standard concept.
        rank = min(sec_form_rank(r) for _, r in items)
        top = [(p, r) for p, r in items if sec_form_rank(r) == rank]
        priority = min(p for p, _ in top)
        if any(p < priority for p, _ in items):
            warnings.append(f'{symbol} {key[0]} {key[2]}: 공시 양식 우선순위로 다른 표준 계정 태그 선택; 태그 간 의미 차이 확인 필요')
        same = [r for p, r in top if p == priority]
        latest = max(r['filed'] for r in same)
        same = [r for r in same if r['filed'] == latest]
        if len({decimal(r['value']) for r in same}) != 1:
            warnings.append(f'{symbol} {key[0]} {key[2]}: 동일 기간·공시일의 상충 값 제외')
            continue
        records.append(sorted(same, key=lambda r: r['accession'])[-1])
    registration = [r for r in records if r.get('registration_statement')]
    if registration:
        forms = ', '.join(sorted({r['form'] for r in registration}))
        warnings.append(
            f'{symbol}: 상장 전 등록신고서({forms}) 재무 {len(registration)}건을 포함했습니다. '
            '상장 후 정기보고서(10-K/10-Q 등)가 아니므로 공모·프로포마 조정, 자본구조 변경과 '
            '후속 정기보고서에서의 수정 가능성을 함께 확인해야 합니다.')
    return records, warnings


def clean_name(value):
    return re.sub(r'\s+', '', value or '')


def dart_records(rows, symbol, year, code, scope, currency='KRW'):
    """DART IS/CIS amount=3 months; add_amount=YTD. CF amount=YTD.
    Comparative CF is deliberately not guessed from ambiguous prior-year labels.
    Non-December fiscal years are rejected by the caller.
    """
    month = {'11013': 3, '11012': 6, '11014': 9, '11011': 12}[code]
    end = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    start_q = date(year, month - 2, 1)
    start_y = date(year, 1, 1)
    chosen, warnings = {}, []
    for metric in SEC_TAGS:
        if metric == 'basic_eps' and month != 12:
            continue
        accepted = []
        for row in rows:
            sj = row.get('sj_div')
            if sj not in (('BS',) if metric in INSTANT else ('CF',) if metric in ('operating_cashflow','ppe_purchases') else ('IS','CIS')):
                continue
            if row.get('currency') != currency:
                continue
            account_id = str(row.get('account_id', '')).replace('ifrs-full_', 'ifrs-full:')
            allowed_ids = {t for t in SEC_TAGS[metric] if t.startswith('ifrs-full:')}
            if metric == 'basic_eps' and clean_name(str(row.get('account_detail') or '')) not in (
                    '', '-', '보통주', '보통주[구성요소]'):
                continue
            # Operating income is a DART extension of IFRS.
            if metric == 'operating_income':
                allowed_ids.add('dart:OperatingIncomeLoss')
                account_id = account_id.replace('dart_', 'dart:')
            score = 0 if account_id in allowed_ids else 1 if clean_name(row.get('account_nm')) in DART_NAMES.get(metric, ()) else None
            if score is not None:
                accepted.append((score, row))
        if not accepted:
            continue
        best = min(p for p, _ in accepted)
        matched = [r for p, r in accepted if p == best]
        fields = ('thstrm_amount','thstrm_add_amount','frmtrm_amount','frmtrm_q_amount','frmtrm_add_amount')
        if len({tuple(decimal(n) if (n:=number(r.get(k))) is not None else None for k in fields) for r in matched}) != 1:
            warnings.append(f'{symbol} {metric}: 일치 계정이 여러 개이고 금액이 달라 제외')
            continue
        chosen[metric] = matched[0]
    result = []
    for metric, row in chosen.items():
        rcp = str(row.get('rcept_no', ''))
        if not re.fullmatch(r'\d{14}', rcp):
            continue
        filed = f'{rcp[:4]}-{rcp[4:6]}-{rcp[6:8]}'
        def add(field, start, finish, basis):
            value = number(row.get(field))
            if value is not None:
                unit = currency + '/shares' if metric == 'basic_eps' else currency
                result.append(dict(symbol=symbol, metric=metric, value=value, unit=unit,
                                   start=start.isoformat() if start else '', end=finish.isoformat(),
                                   basis=basis, scope=scope, tag=row.get('account_id') or row.get('account_nm'),
                                   filed=filed, accession=rcp, provider='DART', amount_field=field))
        if metric in INSTANT:
            add('thstrm_amount', None, end, 'instant')
            # Prior BS is the preceding fiscal year-end, not preceding quarter.
            add('frmtrm_amount', None, date(year-1,12,31), 'instant')
        elif metric in ('operating_cashflow','ppe_purchases'):
            add('thstrm_amount', start_y, end, 'annual' if month == 12 else 'ytd' if month > 3 else 'quarter')
        elif month == 12:
            add('thstrm_amount', start_y, end, 'annual')
            add('frmtrm_amount', date(year-1,1,1), date(year-1,12,31), 'annual')
        else:
            add('thstrm_amount', start_q, end, 'quarter')
            add('frmtrm_q_amount', date(year-1,month-2,1), end.replace(year=year-1), 'quarter')
            if month > 3:
                add('thstrm_add_amount', start_y, end, 'ytd')
                add('frmtrm_add_amount', date(year-1,1,1), end.replace(year=year-1), 'ytd')
    return result, warnings


def registration_mismatch(a, b):
    """True when one side is a registration statement and the other is not.

    DART records carry no form and are never registration statements,
    so a DART/SEC pair is a provider difference (already excluded by
    the comparability keys), not a form mismatch.
    """
    return sec_form_rank(a) != sec_form_rank(b)


def form_mismatch_note(a, b):
    """Display note for a comparison spanning S-1 vs periodic forms."""
    if not registration_mismatch(a, b):
        return None
    def describe(row):
        if row.get('registration_statement'):
            return f"상장 전 등록신고서({row.get('form')})"
        if row.get('form') in SEC_INTERIM_FORMS:
            return f"외국 발행사 수시·중간보고({row.get('form')})"
        return f"정기보고서({row.get('form')})"
    return (f"공시 양식 차이: {describe(a)}와 {describe(b)} 기준입니다. "
            '재무보고 범위·공모·프로포마 조정과 자본구조 변경이 비교에 섞일 수 있습니다.')


def deduplicate_records(records):
    groups, result, warnings = defaultdict(list), [], []
    for r in records:
        groups[tuple(r[k] for k in ('symbol','metric','unit','start','end','basis','scope'))].append(r)
    for key, rows in groups.items():
        # Same rule as sec_records, applied again because records can
        # arrive merged from several collections: a periodic report
        # supersedes a registration statement for the same period
        # regardless of filing date; latest wins within the kind.
        def rank_key(r): return (sec_form_rank(r), r.get('source_kind') == 'official_interim_table')
        rank = min(rank_key(r) for r in rows)
        rows = [r for r in rows if rank_key(r) == rank]
        latest = max(r['filed'] for r in rows)
        rows = [r for r in rows if r['filed'] == latest]
        if len({decimal(r['value']) for r in rows}) != 1:
            warnings.append(f'{key[0]} {key[1]} {key[4]}: 상충 재무값 제외')
        else:
            result.append(rows[-1])
    return result, warnings


def fact_display(value, unit):
    if unit.endswith('/shares'):
        return f'{value} {unit}'
    divisor, suffix = ('100000000', '억') if unit == 'KRW' else ('1000000', 'million')
    amount = (decimal(value) / decimal(divisor)).quantize(decimal('0.01'))
    return f'{amount} {suffix} {unit}'


def financial_evidence(records, symbol, cik=None):
    """Group short facts by exact filing and period. Each value gets a real citation."""
    groups, sources = defaultdict(list), []
    for r in records:
        groups[tuple(r.get(k) for k in ('provider','accession','start','end','basis','scope','unit','form','source_url'))].append(r)
    for (provider, acc, start, end, basis, scope, unit, form, source_url), rows in sorted(groups.items(), key=lambda kv: kv[0][3], reverse=True):
        url = source_url or ('https://www.sec.gov/Archives/edgar/data/' + str(int(cik)) + '/' + acc.replace('-','') + '/' + acc + '-index.html') if provider == 'SEC' else 'https://dart.fss.or.kr/dsaf001/main.do?rcpNo=' + acc
        # Split groups to keep content under common.evidence's 1600-character bound.
        for offset in range(0,len(rows),2):
            batch = rows[offset:offset+2]
            body = dict(symbol=symbol, period_start=start or None, period_end=end, basis=basis,
                        scope=scope, unit=unit, filed=batch[0]['filed'], accession=acc,
                        form=form,
                        registration_statement=bool(batch[0].get('registration_statement')),
                        source_note=('상장 전 등록신고서 재무; 상장 후 정기보고서가 아님'
                                     if batch[0].get('registration_statement') else 'SEC 6-K 중간 재무공시; 정기보고서와 구분' if form in SEC_INTERIM_FORMS else None),
                        period_label=('3개월 단일분기' if basis=='quarter' else ('누적 '+str(((iso(end).year-iso(start).year)*12+iso(end).month-iso(start).month+1))+'개월' if basis=='ytd' else '연간' if basis=='annual' else '기말 시점')),
                        facts=[{**{k:r.get(k) for k in ('metric','value','tag','amount_field','source_row','source_header') if k in r or k == 'amount_field'},
                                'display': fact_display(r['value'], unit)} for r in batch])
            content = json.dumps(body, ensure_ascii=False, separators=(',', ':'))
            if len(content) > 1500:
                raise ValueError('financial evidence chunk too large')
            s = evidence(provider, f'{symbol} 재무수치 {end} {basis} {offset//2+1}', url,
                         content, batch[0]['filed']+'T00:00:00+00:00', kind='financial', symbols=[symbol],
                         primary=True, content_scope=('공식 6-K 미감사 연결 중간재무표; EUR 천 단위를 기본 단위로 환산. 유형자산 취득 현금유출은 표시된 음수 지출의 크기.' if source_url else 'API 재무수치; 공시일은 날짜 정밀도, 현재 조회 수정치 포함'),
                         period_end=end, period_start=start, basis=basis, accession=acc,
                         **({'source_kind': 'official_interim_table'} if source_url else {}))
            sources.append(s)
            for r in batch:
                r['evidence_id'] = s['id']
    return sources


def comparable_period(current, records, mode='yoy'):
    """Find one unambiguous prior observation of the same accounting concept.

    Fiscal calendars can move by a week. Test both boundaries and the
    duration so that a change in reporting period cannot look like growth.

    Form is recognised, not ignored: when both a same-kind candidate
    (periodic vs periodic, registration vs registration) and a
    cross-kind candidate (S-1 prior vs periodic current, or the
    reverse) match, the same-kind one is the comparison base. A lone
    cross-kind candidate is still returned -- the growth across the
    listing boundary is real information -- but callers must flag it
    with :func:`form_mismatch_note` instead of presenting it as a
    like-for-like periodic comparison.
    """
    keys = ('symbol', 'provider', 'metric', 'tag', 'basis', 'scope', 'unit')
    if not all(current.get(k) for k in keys) or mode not in ('yoy', 'qoq'):
        return None
    if mode == 'qoq' and current['basis'] != 'quarter':
        return None
    low, high = (357, 374) if mode == 'yoy' else (70, 110)
    candidates = []
    for prior in records:
        if any(prior.get(k) != current[k] for k in keys):
            continue
        end_gap = (iso(current['end']) - iso(prior['end'])).days
        if not low <= end_gap <= high:
            continue
        if current['basis'] != 'instant':
            start = iso(current['start'])
            start_gap = (start - iso(prior['start'])).days
            if abs(start_gap - end_gap) > 8 or start <= iso(prior['end']):
                continue
            if mode == 'yoy' and not 357 <= start_gap <= 374:
                continue
            if mode == 'qoq' and (start - iso(prior['end'])).days != 1:
                continue
        candidates.append(prior)
    same_kind = [p for p in candidates if not registration_mismatch(current, p)]
    if len(same_kind) == 1:
        return same_kind[0]
    if same_kind:
        return None  # ambiguous within the same form kind
    return candidates[0] if len(candidates) == 1 else None


def compute_metrics(records, symbol, warnings=None):
    # ``warnings`` (optional list) receives explicit reasons for ratios
    # that are deliberately not computed (loss-making cash conversion,
    # unverified capex sign), so a missing metric is a named partial
    # gap instead of a silent absence. Return shape is unchanged.
    """Compare only matching currency, consolidation, duration and concepts.
    Up to 8-day fiscal-calendar movement is permitted for 52/53-week issuers.
    """
    output, sources = [], []
    rows = sorted(records, key=lambda r:(r['end'],r['start']), reverse=True)
    def pair(a,metric):
        keys = ('symbol','provider','unit','scope','basis','start','end')
        return next((b for b in rows if b['metric']==metric and all(a[k]==b[k] for k in keys)), None)
    def warn(message):
        if warnings is not None and message not in warnings:
            warnings.append(message)
    def emit(name,label,a,b,value,unit,formula,note=None):
        # form/registration_statement travel with each input so a
        # calculation spanning an S-1 and a periodic report cannot
        # look like a like-for-like periodic calculation downstream.
        inputs = [{**{k:r.get(k) for k in ('metric','value','unit','start','end','basis','scope','tag','evidence_id','form')},
                   'registration_statement': bool(r.get('registration_statement'))} for r in (a,b)]
        mismatch = form_mismatch_note(a, b)
        if mismatch:
            note = ' · '.join(filter(None, (note, mismatch)))
            warn(f"{symbol} {a['end']} {a['basis']}: {label} — {mismatch}")
        quantified = value.quantize(decimal('0.01'))
        # Normalised sign display: ASCII '-' prefix, never parentheses,
        # so a negative value cannot be misread as a positive amount.
        record = dict(name=name,label=label,value=str(quantified),unit=unit,
                      display_value=f'{quantified} {unit}',
                      sign=('negative' if quantified < 0 else 'positive' if quantified > 0 else 'zero'),
                      note=note,
                      start=a['start'],end=a['end'],basis=a['basis'],scope=a['scope'],formula=formula,inputs=inputs)
        content=json.dumps(record,ensure_ascii=False,separators=(',',':'))
        s=evidence('EQUITY LENS · Decimal 계산',f'{symbol} {label} {a["end"]} {a["basis"]}',
                   'https://dart.fss.or.kr/dsaf001/main.do?rcpNo='+a['accession'] if a['provider']=='DART' else
                   'https://www.sec.gov/Archives/edgar/data/' + a.get('cik','0') + '/' + a['accession'].replace('-','') + '/' + a['accession']+'-index.html',
                   content,a['filed']+'T00:00:00+00:00',kind='calculation',symbols=[symbol],primary=False,
                   content_scope='원자료를 코드로 계산; 공식기관 발표 지표가 아님',period_end=a['end'],
                   input_evidence_ids=list(dict.fromkeys(r['evidence_id'] for r in (a,b))))
        if len(content)>1500:
            raise ValueError('calculation evidence too large')
        record['evidence_id']=s['id']; output.append(record); sources.append(s)
    latest={}
    for a in rows:
        latest.setdefault((a['metric'],a['basis'],a['unit'],a['scope']),a)
    ratios = [
        ('operating_income','revenue','operating_margin','영업이익률'),
        ('gross_profit','revenue','gross_margin','매출총이익률'),
        ('net_income','revenue','net_margin','순이익률'),
        ('operating_cashflow','net_income','cash_conversion','영업현금흐름/순이익'),
        ('current_assets','current_liabilities','current_ratio','유동비율'),
        ('liabilities','equity','liabilities_equity','부채총계/자본총계')]
    for a in latest.values():
        for num,den,name,label in ratios:
            if a['metric']!=num:
                continue
            b=pair(a,den)
            if b and decimal(b['value'])>0:
                emit(name,label,a,b,decimal(a['value'])/decimal(b['value'])*100,'%',num+'/'+den+'*100')
            elif b:
                # Denominator <= 0: the ratio would flip sign or be
                # undefined (loss-making cash conversion, negative
                # equity, zero revenue) and read as quality when it
                # is not. Name the reason for every ratio, not only
                # cash conversion; both inputs stay visible as facts.
                detail = ('순손실이라 분모가 양수가 아니어서' if name == 'cash_conversion'
                          and decimal(b['value']) < 0 else
                          '순이익 0이라 분모가 양수가 아니어서' if name == 'cash_conversion'
                          else f"분모 {LABELS.get(den, den)}이(가) 양수가 아니어서")
                warn(
                    f"{symbol} {a['end']} {a['basis']}: {label}"
                    f"{'(현금전환비율)' if name == 'cash_conversion' else ''} 미계산 — "
                    f"{detail} 비율의 부호·크기를 품질로 해석할 수 없습니다 "
                    f"(분모 {LABELS.get(den, den)} {b['value']} {b['unit']}; "
                    f"분자 {LABELS.get(num, num)} {a['value']} {a['unit']}).")
            else:
                # The paired input itself is absent for this exact
                # period/basis/scope/unit: the blank still gets a
                # reason instead of a silent absence.
                warn(
                    f"{symbol} {a['end']} {a['basis']}: {label}"
                    f"{'(현금전환비율)' if name == 'cash_conversion' else ''} 미계산 — "
                    f"같은 기간·기준의 짝 입력 {LABELS.get(den, den)}이(가) 없습니다 "
                    f"(분자 {LABELS.get(num, num)} {a['value']} {a['unit']}만 확인).")
        if a['metric']=='operating_cashflow':
            b=pair(a,'ppe_purchases')
            if b and decimal(b['value'])>=0:
                ocf, capex = decimal(a['value']), decimal(b['value'])
                fcf = ocf - capex
                note = None
                if fcf < 0:
                    # Name each real cause once: with capex == 0 the
                    # outflow cannot "exceed" anything, and with
                    # ocf < 0 a positive capex adds to the shortfall
                    # rather than independently exceeding a positive
                    # operating inflow.
                    causes = []
                    if ocf < 0:
                        causes.append('영업현금흐름 자체가 음수')
                    if capex > 0 and ocf >= 0 and capex > ocf:
                        causes.append('유형자산 취득 현금유출이 영업현금흐름을 초과')
                    elif capex > 0 and ocf < 0:
                        causes.append('유형자산 취득 현금유출이 음수 영업현금흐름에 더해짐')
                    note = ('FCF 참고치가 음수입니다: ' + ' · '.join(causes) +
                            f" (영업현금흐름 {a['value']} {a['unit']}, "
                            f"유형자산 취득 {b['value']} {b['unit']}). "
                            '음수는 괄호가 아닌 - 부호로 표기합니다.')
                emit('fcf_ppe_proxy','FCF 참고치(영업CF-유형자산취득)',a,b,fcf,a['unit'],
                     'operating_cashflow-ppe_purchases; 무형자산 취득 등 제외, 회사 공표 FCF와 다를 수 있음',
                     note=note)
            elif b:
                # Negative capex: sign convention (outflow shown as a
                # negative, a disposal/refund, or a tagging error) is
                # unverified, so do not silently take abs() — that
                # would invent an outflow magnitude. Name the gap.
                warn(
                    f"{symbol} {a['end']} {a['basis']}: FCF 참고치 미계산 — 유형자산 취득 값이 "
                    f"음수({b['value']} {b['unit']})라 현금유출 부호 규약을 확인할 수 없어 "
                    '절댓값으로 정규화하지 않았습니다.')
            else:
                warn(
                    f"{symbol} {a['end']} {a['basis']}: FCF 참고치 미계산 — "
                    '같은 기간·기준의 짝 입력 유형자산 취득 현금유출이 없습니다 '
                    f"(영업현금흐름 {a['value']} {a['unit']}만 확인).")
        if a['metric']!='revenue' or a['basis']=='instant':
            continue
        for mode in ('yoy', 'qoq'):
            if mode == 'qoq' and a['basis'] != 'quarter':
                continue
            label = '매출 '+('전년 동기' if mode=='yoy' else '전분기')+' 대비 증감률'
            b = comparable_period(a, rows, mode)
            if b and decimal(b['value']) > 0:
                emit('revenue_'+mode,label,a,b,
                     (decimal(a['value'])/decimal(b['value'])-1)*100,'%', '(current_revenue/prior_revenue-1)*100')
            elif b:
                warn(f"{symbol} {a['end']} {a['basis']}: {label} 미계산 — "
                     f"비교 기간 매출이 양수가 아닙니다 ({b['value']} {b['unit']}).")
            else:
                warn(f"{symbol} {a['end']} {a['basis']}: {label} 미계산 — "
                     '같은 계정·기간 유형의 비교 기간 매출이 없거나 모호합니다.')
    # Gross margin can be calculated from exact standard revenue and cost
    # facts in the same SEC filing, not from an invented GrossProfit tag.
    # Different accessions can differ by restatement or accounting scope.
    derived_gross = set()
    for revenue in latest.values():
        if revenue['metric'] != 'revenue' or revenue['provider'] != 'SEC' or not revenue['tag'].startswith('us-gaap:'):
            continue
        if (('gross_profit', revenue['basis'], revenue['unit'], revenue['scope']) in latest
                or decimal(revenue['value']) <= 0):
            continue
        cost = pair(revenue, 'cost_of_revenue')
        if (not cost or cost['tag'] != 'us-gaap:CostOfRevenue' or cost['accession'] != revenue['accession']
                or cost['filed'] != revenue['filed'] or decimal(cost['value']) < 0):
            continue
        emit('gross_margin','매출총이익률(매출액-매출원가 계산)',revenue,cost,
             (decimal(revenue['value'])-decimal(cost['value'])) / decimal(revenue['value'])*100,
             '%','(revenue-cost_of_revenue)/revenue*100',
             note='같은 SEC 공시의 매출액과 매출원가로 계산; 공식 매출총이익 태그나 공표 비율 아님')
        derived_gross.add((revenue['basis'],revenue['unit'],revenue['scope']))
    # Numerator side absent entirely: a denominator with no paired
    # numerator is the same blank from the other side. Only when the
    # numerator metric has no latest row on this basis/unit/scope at
    # all, so a period mismatch already named above is not duplicated.
    for num,den,name,label in ratios:
        for a in latest.values():
            if a['metric'] != den:
                continue
            if (num, a['basis'], a['unit'], a['scope']) in latest:
                continue
            if name == 'gross_margin' and (a['basis'],a['unit'],a['scope']) in derived_gross:
                continue
            if name == 'cash_conversion' and decimal(a['value']) <= 0:
                detail = '순손실이라' if decimal(a['value']) < 0 else '순이익 0이라'
                warn(f"{symbol} {a['end']} {a['basis']}: {label}(현금전환비율) 미계산 — "
                     f"{detail} 분모가 양수가 아니어서 현금전환비율은 적용 대상이 아닙니다 "
                     f"(분모 {LABELS.get(den, den)} {a['value']} {a['unit']}; 분자 미확보).")
                continue
            warn(f"{symbol} {a['end']} {a['basis']}: {label} 미계산 — "
                 f"같은 기간·기준의 짝 입력 {LABELS.get(num, num)}이(가) 없습니다 "
                 f"(분모 {LABELS.get(den, den)} {a['value']} {a['unit']}만 확인).")
    for a in latest.values():
        if a['metric'] == 'ppe_purchases' and \
                ('operating_cashflow', a['basis'], a['unit'], a['scope']) not in latest:
            warn(f"{symbol} {a['end']} {a['basis']}: FCF 참고치 미계산 — "
                 '같은 기간·기준의 짝 입력 영업현금흐름이 없습니다 '
                 f"(유형자산 취득 {a['value']} {a['unit']}만 확인).")
    return output,sources


def financial_summaries(records,symbol):
    """Compact latest-period data for small-model context; original facts remain linked."""
    latest={}
    for r in records:
        k=(r['basis'],r['scope'],r['unit'])
        latest[k]=max(latest.get(k,''),r['end'])
    grouped=defaultdict(list)
    for r in records:
        if r['end']==latest[(r['basis'],r['scope'],r['unit'])]:
            grouped[tuple(r[k] for k in ('start','end','basis','scope','unit'))].append(r)
    sources=[]
    for (start,end,basis,scope,unit),rows in grouped.items():
        # Greedy batches under the evidence size bound: carrying
        # form/registration_statement per fact must not push a
        # six-fact summary over the limit and fail the collection.
        batches, batch = [], []
        def render(candidate):
            return json.dumps(dict(symbol=symbol,start=start,end=end,basis=basis,scope=scope,unit=unit,
                forms=sorted({r.get('form') for r in candidate if r.get('form')}),
                registration_statement=any(r.get('registration_statement') for r in candidate),
                facts=[{'metric':r['metric'],'value':r['value'],'filed':r['filed'],
                        'form':r.get('form'),
                        'registration_statement':bool(r.get('registration_statement')),
                        **({'source_kind':'official_interim_table'} if r.get('source_kind')=='official_interim_table' else {})}
                       for r in candidate],
                note=(('공식 공시표·API 값을 코드로 재배열; 원자료의 공시일·계정·출처를 별도 보존. 빈 계정은 0이 아님.' if any(r.get('source_kind')=='official_interim_table' for r in candidate) else '공식 API 값을 코드로 재배열; 원자료의 공시일·계정·출처를 별도 보존. 빈 계정은 0이 아님.')
                      + (' 상장 전 등록신고서 재무 포함; 정기보고서와 양식이 다릅니다.'
                         if any(r.get('registration_statement') for r in candidate) else ''))),
                ensure_ascii=False,separators=(',',':'))
        for row in rows:
            if batch and len(render([*batch, row])) > 1500:
                batches.append(batch)
                batch = []
            batch.append(row)
        if batch:
            batches.append(batch)
        for index, batch in enumerate(batches):
            inputs=list(dict.fromkeys(r['evidence_id'] for r in batch))
            content=render(batch)
            if len(content)>1500:raise ValueError('summary evidence too large')
            original_provider=batch[0]['provider']
            url=('https://dart.fss.or.kr/dsaf001/main.do?rcpNo='+batch[0]['accession'] if original_provider=='DART' else
                 'https://www.sec.gov/Archives/edgar/data/'+str(int(batch[0]['cik']))+'/'+batch[0]['accession'].replace('-','')+'/'+batch[0]['accession']+'-index.html')
            sources.append(evidence('EQUITY LENS · 공식 재무 재구성',f'{symbol} 최신 {basis} 재무 묶음 {index+1}',url,content,
                max(r['filed'] for r in batch)+'T00:00:00+00:00',kind='financial_summary',symbols=[symbol],primary=False,
                period_end=end,period_start=start,basis=basis,input_evidence_ids=inputs,
                content_scope='공식 재무수치 재배열; 원자료 API 계정·기간을 별도 보존'))
    return sources
