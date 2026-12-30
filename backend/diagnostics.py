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
import re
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
# Structured collection status
# ---------------------------------------------------------------------------
#
# Collectors historically reported gaps only as Korean warning strings.
# Those strings stay untouched for backward compatibility; the helpers
# below derive a structured per-symbol/per-provider status from them plus
# the sources that did arrive.  A warning that names a failed or partial
# collection attempt therefore reaches ``complete``/``missing_items``
# instead of being visible only in a free-text limitations list.

_COLLECTION_INFO_MARKERS = (
    '회 시도 만에 자료 확보',
    'ETF/펀드 경로; 기업 재무비율 미적용. 공식 상품문서 수집 시도',
    # Disclosure notes about material that *was* collected: an S-1
    # included as pre-listing context, a cash-conversion ratio that is
    # deliberately not computed for a loss-maker, and a quote served
    # from cache inside its TTL.  These must not make every report
    # partial forever; a real failure, stale data, or an expired-cache
    # fallback in the same string still wins (failure markers are
    # checked first in classify_collection_warning).
    '상장 전 등록신고서',
    '등록신고서를 주 공시로 사용합니다',
    '현금전환비율) 미계산 — 순손실이라 분모가 양수가 아니어서',
    '현금전환비율) 미계산 — 순손실이라 분모가 양수가 아닙니다.',
    '현금전환비율) 미계산 — 순이익 0이라 분모가 양수가 아니어서',
    '현금전환비율) 미계산 — 순이익 0이라 분모가 양수가 아닙니다.',
    '시세 캐시 사용',
    # Model-input trimming is an analysis-stage limit, not a
    # collection gap: the sources stay in the tables/evidence list.
    '문맥 예산으로',
    'AI 입력에서 제외',
)

# These exact statements are generated on successful, intentionally
# scoped collections or at input selection. They are provenance notes,
# not incomplete acquisitions; an unrelated suffix or failure message
# remains subject to normal fail-closed detection. Keep this allowlist
# tied to the actual producer wording, not generic terms like "발췌".
_COLLECTION_INFO_EXACT = frozenset({
    '수기 입력 수량 기준. 공개 시세를 확보하면 평가가격과 환율을 갱신합니다.',
})
_COLLECTION_INFO_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r'[^\s:]+: SEC 최근 submissions 범위만 조회; 공시 본문 일부·첨부 일부 발췌\. 기업별 확장 태그·사업부 수치 자동 정규화 제외\.',
    r'[^\s:]+: DART (?:CFS|OFS) 단일 기준; 본문은 키워드 발췌, 주석·사업부 수치 완전 정규화 제외\.',
    r'[^\s:]+: 네이버 시세는 이번 조회에서 새로 수집했습니다 \(캐시 아님\)\.',
    r'[^\s:]+: Yahoo 시세 대체 확보 · 네이버페이 증권(?:\(미국\))?',
))


def _known_collection_info(text):
    return (text in _COLLECTION_INFO_EXACT or
            any(pattern.fullmatch(text) for pattern in _COLLECTION_INFO_PATTERNS))

_COLLECTION_FAILED_MARKERS = (
    '수집 실패', '수집 단계 실패', '조회 실패', '갱신 실패', '확인 실패',
    '응답 없음', '자료 없음', '공식자료 수집 결과 없음',
    '정규화 가능한 공식 재무값 없음', 'FRED_API_KEY 미설정',
    '매핑을 설정해야', '시장 매핑 미지원', '자동 식별 불가',
    '설정하세요', '재무 정규화 생략', '본문 생략', '수집 생략', '실패',
    # Failure phrasings that carry no "실패" marker of their own.
    '응답 거부', '요청 거부', '거부됐', '거부당', '차단', '시간 초과',
    '타임아웃', '연결 오류', '연결 중단', '연결이 끊', '접근 제한',
    '요청 제한', '호출 제한', '호출 한도', '한도 초과', '인증 오류',
    '권한 없음', '찾을 수 없', '빈 응답', '응답이 없', '중단됐',
    'timeout', 'timed out', 'connection refused', 'forbidden',
    'rate limit', 'too many requests', 'unauthorized', 'not found',
    'http_403', 'http_429', 'http_5',
    # Official-collector exception warnings: "<symbol> <stage>: <error>".
    '재무 API:', '공시 목록:', '정기공시 목록:', '최근공시:', '실적 첨부:',
    '공식자료:', '추가 공식문서:', '대체 상품문서:', ' 본문:',
)
_COLLECTION_PARTIAL_MARKERS = (
    '일부 누락', '일부만', '부분 결과', '부분 수집', '상한으로', '제외했습니다',
    '제외;', '제외.', '대체', '범위만 조회', '발췌', '완전 정규화 제외',
    '보장하지 않음', '저장 가격', '저장 환율', '참고치', '생략했습니다',
    '생략;', '누락', '미확인', '캐시', '예산으로', '자료를 생략',
    '상충', '동일 기간', '일치 계정', '유지합니다', '유지.',
    # Stale observations and expired-cache fallbacks stay partial.
    'stale', '오래된 자료', '오래된 관측', '신선도 기준', '만료 캐시', '폴백',
)


def _provider_key(provider):
    text = str(provider or '').strip()
    upper = text.upper()
    if 'YAHOO' in upper:
        return 'Yahoo Finance'
    if upper == 'SEC' or upper.startswith('SEC ') or ' SEC' in upper:
        return 'SEC'
    if upper == 'DART' or upper.startswith('DART ') or ' DART' in upper:
        return 'DART'
    if 'FRED' in upper:
        return 'FRED'
    if '네이버' in text or 'NAVER' in upper:
        return '네이버페이 증권'
    if '공식문서' in text or '상품문서' in text or '투자설명서' in text:
        return '공식 상품문서'
    if 'EQUITY LENS' in upper:
        return '코드 계산·재구성'
    return text or '기타'


def _warning_symbol(warning, symbols):
    for symbol in symbols or ():
        if symbol and (warning.startswith(symbol + ':') or warning.startswith(symbol + ' ')):
            return symbol
    return None


def _warning_provider(warning, symbol=None, provider_hint=None):
    upper = warning.upper()
    if 'FRED' in upper:
        return 'FRED'
    if 'YAHOO' in upper:
        return 'Yahoo Finance'
    if '네이버' in warning or 'NAVER' in upper:
        return '네이버페이 증권'
    if 'SEC' in upper:
        return 'SEC'
    if 'DART' in upper:
        return 'DART'
    if '상품문서' in warning or '투자설명서' in warning or 'ETF/펀드' in warning:
        return '공식 상품문서'
    if '재무 API' in warning or '정규화 가능한 공식 재무값' in warning or '상충' in warning:
        return provider_hint or '공식 재무 API'
    if any(marker in warning for marker in ('공시', '정기공시', '최근공시', '공식자료')):
        return provider_hint or '공식 공시'
    if '시세' in warning or '환율' in warning:
        return '시세·환율'
    if '뉴스' in warning or 'RSS' in upper:
        return '뉴스/RSS'
    if '수집 단계' in warning or '수집' in warning:
        # Macro bundle warnings are "<feed/series>: 수집 실패 (...)".
        head = warning.split(':', 1)[0].strip()
        if head and head != symbol and len(head) <= 60 and ' ' not in head:
            return head
        return '수집 단계'
    return provider_hint or '기타'


def classify_collection_warning(warning, symbols=(), *, scope='portfolio',
                                provider_hint=None, assume_collection=False):
    """Classify one legacy warning string, or return ``None`` if informational.

    ``assume_collection`` is for bundle warning lists, whose every entry
    describes collection; an unrecognised bundle warning is partial
    (fail-closed) rather than silently ignored.  For mixed saved-report
    warning lists it stays off, so analysis notes are not mislabelled.
    """
    if not isinstance(warning, str) or not warning.strip():
        return None
    text = warning.strip()
    lowered = text.lower()
    # Failure markers win over informational ones: a note that both
    # discloses a cache/S-1 context and records a failed fetch is a
    # failure, never swallowed by the informational marker.
    if any(marker in lowered for marker in _COLLECTION_FAILED_MARKERS):
        status = 'failed'
    elif _known_collection_info(text) or any(marker in text for marker in _COLLECTION_INFO_MARKERS):
        return None
    elif any(marker in lowered for marker in _COLLECTION_PARTIAL_MARKERS):
        status = 'partial'
    elif assume_collection:
        status = 'partial'
    else:
        return None
    symbol = _warning_symbol(text, symbols)
    return {'scope': scope, 'symbol': symbol,
            'provider': _warning_provider(text, symbol, provider_hint),
            'status': status, 'reason': text, 'warning': text, 'sources': 0}


def _collection_summary(entries, source_count):
    counts = {status: sum(1 for entry in entries if entry['status'] == status)
              for status in ('success', 'partial', 'failed')}
    if not source_count:
        status = 'failed'
    elif counts['partial'] or counts['failed']:
        status = 'partial'
    else:
        status = 'completed'
    return {'status': status, 'entries': entries, 'summary': counts,
            'sources': source_count}


def build_collection_status(portfolio=None, macro=None, *, symbols=(), dossiers=None):
    """Structured collection status for the two collection bundles.

    Entries are keyed by (scope, symbol, provider): warning-derived
    partial/failed entries keep the original warning as their reason,
    and providers that delivered sources without a warning get a
    success entry.  ``status`` is ``completed`` only when sources exist
    and no partial/failed entry does.
    """
    dossiers_provided = dossiers is not None
    dossiers = dossiers or {}
    symbols = list(symbols or dossiers.keys())
    bundles = (('portfolio', portfolio), ('macro', macro))
    # Official-provider hint per symbol (SEC vs DART) from what arrived.
    hints = {}
    for symbol, dossier in dossiers.items():
        if isinstance(dossier, dict):
            for row in dossier.get('records', []) or []:
                if isinstance(row, dict) and row.get('provider') in ('SEC', 'DART'):
                    hints[symbol] = row['provider']
    all_sources = []
    for _scope, bundle in bundles:
        if isinstance(bundle, dict):
            all_sources.extend(bundle.get('sources') or [])
    for source in all_sources:
        if not isinstance(source, dict):
            continue
        provider = _provider_key(source.get('provider'))
        if provider in ('SEC', 'DART'):
            for symbol in source.get('symbols') or []:
                hints.setdefault(symbol, provider)

    entries = []
    seen_warnings = set()
    for scope, bundle in bundles:
        if not isinstance(bundle, dict):
            continue
        bundle_symbols = symbols if scope == 'portfolio' else ()
        warnings = list(bundle.get('warnings') or [])
        if scope == 'portfolio':
            for symbol in symbols:
                dossier = dossiers.get(symbol)
                if isinstance(dossier, dict):
                    warnings.extend(dossier.get('warnings') or [])
        for warning in warnings:
            if not isinstance(warning, str) or (scope, warning) in seen_warnings:
                continue
            seen_warnings.add((scope, warning))
            symbol = _warning_symbol(warning, bundle_symbols)
            entry = classify_collection_warning(
                warning, bundle_symbols, scope=scope,
                provider_hint=hints.get(symbol) if symbol else None,
                assume_collection=True)
            if entry is not None:
                entries.append(entry)
        if bundle.get('collection_error'):
            reason = str(bundle['collection_error'])
            if not any(entry['scope'] == scope and entry['reason'] == reason for entry in entries):
                entries.append({'scope': scope, 'symbol': None, 'provider': '수집 단계',
                                'status': 'failed', 'reason': reason,
                                'warning': reason, 'sources': 0})
        if not bundle.get('sources'):
            if not any(entry['scope'] == scope and entry['status'] == 'failed' for entry in entries):
                entries.append({'scope': scope, 'symbol': None, 'provider': '수집 단계',
                                'status': 'failed', 'reason': '수집된 출처 없음',
                                'warning': None, 'sources': 0})

    # A held symbol with no dossier at all is a collection failure even
    # when other symbols collected fine and no warning named it.
    if isinstance(portfolio, dict) and dossiers_provided:
        for symbol in symbols:
            if symbol not in dossiers and not any(
                    entry['symbol'] == symbol and entry['status'] in ('partial', 'failed')
                    for entry in entries):
                entries.append({'scope': 'portfolio', 'symbol': symbol,
                                'provider': '공식자료', 'status': 'failed',
                                'reason': '공식자료 수집 결과 없음',
                                'warning': None, 'sources': 0})

    # Success entries from delivered sources, unless a warning entry for
    # the same (scope, symbol, provider) already tells the story.
    warned = {(entry['scope'], entry['symbol'], _provider_key(entry['provider']))
              for entry in entries}
    success = {}
    for scope, bundle in bundles:
        if not isinstance(bundle, dict):
            continue
        for source in bundle.get('sources') or []:
            if not isinstance(source, dict):
                continue
            provider = _provider_key(source.get('provider'))
            source_symbols = [s for s in (source.get('symbols') or []) if s in symbols] \
                if scope == 'portfolio' else []
            for symbol in source_symbols or [None]:
                key = (scope, symbol, provider)
                if key in warned:
                    for entry in entries:
                        if (entry['scope'], entry['symbol'],
                                _provider_key(entry['provider'])) == key:
                            entry['sources'] += 1
                    continue
                success.setdefault(key, {'scope': scope, 'symbol': symbol,
                                         'provider': provider, 'status': 'success',
                                         'reason': '자료 확보', 'warning': None,
                                         'sources': 0})['sources'] += 1
    entries.extend(success.values())
    order = {'failed': 0, 'partial': 1, 'success': 2}
    entries.sort(key=lambda e: (order[e['status']], e['scope'],
                                e['symbol'] or '', e['provider'], e['reason']))
    return _collection_summary(entries, len(all_sources))


def _valid_collection_status(value):
    return (isinstance(value, dict)
            and value.get('status') in ('completed', 'partial', 'failed')
            and isinstance(value.get('entries'), list)
            and all(isinstance(entry, dict)
                    and entry.get('status') in ('success', 'partial', 'failed')
                    and isinstance(entry.get('reason'), str)
                    for entry in value['entries']))


# Analysis-stage notes that ride along in company warnings; they are
# not collection gaps and must not be re-derived as one.
_ANALYSIS_NOTE_MARKERS = (
    ' 제외:', '심층 생성/', 'Codex 사용량 제한', '검토를 통과한',
    '동일 모델의 별도', '중복 논점을 제외', '문맥 예산으로',
)


def collection_status_for_result(result):
    """Collection status for a saved report.

    A stored status is never trusted on its own: its entries are
    merged with entries re-derived from the saved warnings, and the
    worse verdict wins.  A stored "completed" therefore cannot hide
    a collection failure that only survives as a warning string, and
    stored gap entries survive even if the warning list was trimmed.
    """
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else {}
    diagnostics = result.get('diagnostics') if isinstance(result.get('diagnostics'), dict) else {}
    companies = deep.get('companies') or []
    symbols = [c.get('symbol') for c in companies if isinstance(c, dict) and c.get('symbol')]
    entries = []
    by_key = {}
    rank = {'success': 0, 'partial': 1, 'failed': 2}

    def add(entry):
        if entry is None:
            return
        entry = dict(entry)
        entry.setdefault('scope', 'portfolio')
        entry.setdefault('symbol', None)
        if not isinstance(entry['scope'], str) or not (
                entry['symbol'] is None or isinstance(entry['symbol'], str)):
            raise ValueError('invalid collection entry scope or symbol')
        entry['provider'] = str(entry.get('provider') or '기타')
        entry['reason'] = str(entry.get('reason') or '')
        entry.setdefault('warning', None)
        try:
            entry['sources'] = max(0, int(entry.get('sources') or 0))
        except (TypeError, ValueError, OverflowError):
            entry['sources'] = 0
        # The same warning stored as an entry and re-derived from the
        # warning list is one gap, even if the provider label differs.
        key = (entry['scope'], entry['symbol'], entry['reason'])
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = entry
            entries.append(entry)
        elif rank.get(entry['status'], 0) > rank.get(existing['status'], 0):
            existing['status'] = entry['status']
            existing['provider'] = entry['provider']

    for candidate in (result.get('collection_status'), deep.get('collection_status'),
                      diagnostics.get('collection_status')):
        if _valid_collection_status(candidate):
            for entry in candidate['entries']:
                add(entry)
    # Saved reports may disagree across these copies; merge every one
    # rather than allowing a stale top-level section to mask a nested gap.
    for sections in (result.get('section_status'), deep.get('section_status'),
                     diagnostics.get('section_status')):
        if not isinstance(sections, dict):
            continue
        for scope in ('portfolio', 'macro'):
            section = sections.get('collection_' + scope)
            if not isinstance(section, dict):
                continue
            for warning in section.get('warnings') or []:
                add(classify_collection_warning(
                    warning, symbols if scope == 'portfolio' else (),
                    scope=scope, assume_collection=True))
            if section.get('status') in ('partial', 'failed'):
                reason = str(section.get('reason') or '저장된 수집 단계 미완료')
                derived = classify_collection_warning(
                    reason, symbols if scope == 'portfolio' else (),
                    scope=scope, assume_collection=True)
                if derived is None:
                    derived = {'scope': scope, 'symbol': None, 'provider': '수집 단계',
                               'reason': reason, 'warning': None, 'sources': 0,
                               'status': section['status']}
                elif section['status'] == 'failed':
                    derived['status'] = 'failed'
                add(derived)
    for company in companies:
        if not isinstance(company, dict):
            continue
        stored = company.get('collection_status')
        if isinstance(stored, list):
            for entry in stored:
                if isinstance(entry, dict) and entry.get('status') in ('partial', 'failed'):
                    add({'scope': entry.get('scope', 'portfolio'),
                         'symbol': entry.get('symbol', company.get('symbol')),
                         'provider': str(entry.get('provider', '기타')),
                         'status': entry['status'],
                         'reason': str(entry.get('reason', '')),
                         'warning': entry.get('warning'),
                         'sources': entry.get('sources') or 0})
        for warning in company.get('warnings') or []:
            if isinstance(warning, str) and any(
                    marker in warning for marker in _ANALYSIS_NOTE_MARKERS):
                continue
            add(classify_collection_warning(warning, symbols, scope='portfolio'))
    for warning in result.get('warnings') or []:
        if isinstance(warning, str) and any(
                marker in warning for marker in _ANALYSIS_NOTE_MARKERS):
            continue
        add(classify_collection_warning(warning, symbols, scope='portfolio'))
    sources = result.get('sources') or []
    if sources and not entries:
        entries.append({'scope': 'portfolio', 'symbol': None, 'provider': '수집 단계',
                        'status': 'success', 'reason': '자료 확보',
                        'warning': None, 'sources': len(sources)})
    return _collection_summary(entries, len(sources))


def collection_missing_items(collection):
    """Missing-item rows for every partial/failed collection entry."""
    items = []
    for entry in collection.get('entries', []):
        if entry['status'] == 'success':
            continue
        item = {'section': 'collection', 'scope': entry.get('scope'),
                'provider': entry.get('provider'),
                'reason': '수집 ' + ('실패' if entry['status'] == 'failed' else '부분 완료')
                          + ': ' + entry['reason']}
        if entry.get('symbol'):
            item['symbol'] = entry['symbol']
        items.append(item)
    return items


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
    # Stored missing items are merged with freshly derived ones, never
    # trusted alone: an older stored list can predate collection
    # diagnostics and would otherwise hide a collection failure.
    for stored in (diagnostics.get('missing_items'), result.get('missing_items'),
                   (deep or {}).get('missing_items')):
        if isinstance(stored, list):
            items.extend(dict(entry) for entry in stored
                         if isinstance(entry, dict) and entry.get('reason'))
    if diagnostics.get('pipeline_error'):
        items.append({'section': 'pipeline',
                      'reason': '분석 파이프라인 구조 검증 실패 (' + str(diagnostics['pipeline_error']) + '); 수집 출처는 보존됨'})
    items.extend(collection_missing_items(collection_status_for_result(result)))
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
        technical_rows = technical.items()
    elif isinstance(technical, list):
        technical_rows = ((row.get('symbol', ''), row) for row in technical
                          if isinstance(row, dict))
    else:
        technical_rows = ()
    for symbol, value in technical_rows:
        if isinstance(value, dict) and value.get('status') not in ('ok', 'completed'):
            items.append({'section': 'technical_analysis', 'symbol': symbol,
                          'reason': str(value.get('reason', 'missing'))})
    deduped = []
    for item in items:
        reason = str(item.get('reason', ''))
        # The same gap recorded by the runtime (raw warning) and by the
        # structured collection status ("수집 실패: <warning>") is one item.
        if any(existing.get('section') == item.get('section')
               and existing.get('symbol') == item.get('symbol')
               and (str(existing.get('reason', '')) == reason
                    or str(existing.get('reason', '')).endswith(': ' + reason)
                    or reason.endswith(': ' + str(existing.get('reason', ''))))
               for existing in deduped):
            continue
        # Collection rows also duplicate stored collection_* rows.
        if item.get('section') == 'collection' and any(
                str(existing.get('section', '')).startswith('collection')
                and reason.endswith(': ' + str(existing.get('reason', '')))
                for existing in deduped):
            continue
        deduped.append(item)
    return deduped


def summarize_report(result):
    """Per-section diagnostics for one saved report dict.

    Returns ``{'complete', 'sections', 'companies', 'missing_items',
    'model_error_codes', 'quality'}``. ``sections`` maps each section name
    to ``{'status': 'completed'|'partial'|'failed', ...}`` with a short
    ``reason`` whenever it is not completed. This never relabels a partial
    report as complete: a stored ``complete=True`` is cleared by partial
    reasons, a preliminary save, partial/failed collection, or any
    non-coverage missing item.
    """
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else None
    collection = collection_status_for_result(result)
    companies = []
    if deep is not None:
        for company in deep.get('companies', []):
            unmet = [str(row.get('label', row.get('topic', ''))) for row in company.get('coverage', [])
                     if row.get('status') != '검토 통과']
            symbol_entries = [entry for entry in collection['entries']
                              if entry.get('symbol') == company.get('symbol')]
            symbol_status = ('failed' if symbol_entries and all(
                                 entry['status'] == 'failed' for entry in symbol_entries)
                             else 'partial' if any(entry['status'] != 'success'
                                                   for entry in symbol_entries)
                             else 'completed' if symbol_entries
                             or collection['status'] == 'completed' else 'partial')
            companies.append({'symbol': company.get('symbol', ''),
                              'status': 'completed' if company.get('status') == 'ok' else 'failed',
                              'macro_status': 'completed' if company.get('macro_status') == 'ok' else 'failed',
                              'collection_status': symbol_status,
                              'collection_entries': symbol_entries,
                              'insights': len(company.get('insights', [])),
                              'macro_links': len(company.get('macro_links', [])),
                              'unmet_topics': unmet})
    company_status = ('completed' if companies and all(
        c['status'] == 'completed' for c in companies)
        else 'partial' if any(c['status'] == 'completed' for c in companies) else 'failed')
    technical = result.get('technical_analysis')
    if isinstance(technical, list):
        technical = {row.get('symbol', ''): row for row in technical
                     if isinstance(row, dict) and row.get('symbol')}
    if isinstance(technical, dict) and technical:
        missing_tech = sorted(s for s, v in technical.items()
                              if isinstance(v, dict) and v.get('status') not in ('ok', 'completed'))
        done_tech = sorted(s for s, v in technical.items()
                           if isinstance(v, dict) and v.get('status') in ('ok', 'completed'))
        tech_status = ('completed' if not missing_tech else
                       'failed' if not done_tech else 'partial')
    else:
        missing_tech, done_tech, tech_status = [], [], 'failed'
    collection_section = {'status': collection['status'],
                          'sources': len(result.get('sources') or []),
                          'summary': collection['summary'],
                          'entries': collection['entries']}
    gaps = [entry for entry in collection['entries'] if entry['status'] != 'success']
    if gaps:
        collection_section['reason'] = gaps[0]['reason']
    sections = {
        'collection': collection_section,
        'macro': _stage_summary(result.get('macro')),
        'companies': {'status': company_status, 'count': len(companies)},
        'synthesis': _stage_summary(result.get('synthesis')),
        'technical_analysis': {'status': tech_status,
                               'completed_symbols': done_tech, 'missing_symbols': missing_tech},
    }
    if isinstance(result.get('section_status'), dict):
        # Stored sections may add collection_portfolio/collection_macro
        # detail, but must not overwrite the derived collection status
        # with a stale "completed because sources exist" verdict.
        for key, value in result['section_status'].items():
            if key != 'collection':
                sections[key] = value
    quality = (deep or {}).get('quality') if deep is not None else None
    missing = missing_items(result)
    # Coverage-topic gaps stay a checklist (see research_runtime); every
    # other missing item, and any partial/failed collection, clears
    # complete even in an older report that stored complete=True.
    blocking = [item for item in missing if item.get('section') != 'coverage']
    return {'at': now(),
            'complete': bool(result.get('complete')) and not result.get('partial_reasons')
                        and not result.get('preliminary')
                        and collection['status'] == 'completed' and not blocking,
            'collection_status': collection,
            'partial_reasons': list(result.get('partial_reasons', [])),
            'preliminary': bool(result.get('preliminary')),
            'usage': result.get('usage'),
            'run_id': result.get('run_id'),
            'created_at': result.get('created_at'),
            'sections': sections,
            'companies': companies,
            'missing_items': missing,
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
