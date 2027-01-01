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
import json
from pathlib import Path
import re
from typing import Literal
from pydantic import BaseModel, ConfigDict
from common import age_seconds, now, request, write_private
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
    # A ratio/growth figure that cannot be computed because the paired
    # input or the comparison period does not exist in the official
    # filings is a disclosed blank, not a collection failure: the
    # inputs that do exist stay visible as facts, and no retry can
    # manufacture the missing pair.  (A genuinely absent official
    # filing still blocks via its own '공식 재무값 없음' warning.)
    '미계산 — 같은 기간·기준의 짝 입력',
    '미계산 — 같은 계정·기간 유형의 비교 기간 매출이 없거나 모호합니다',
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
    # Summary disclosure that the displayed valuation is a reference
    # figure.  The underlying gap (unverified manual price, failed FX
    # refresh, stale quote) is always recorded as its own per-symbol /
    # per-currency warning and judged on its own; this
    # sentence alone must not double-count it forever.
    '표시 평가금액은 최신 시장 시세·환율을 모두 검증한 금액이 아닌 참고치입니다.',
    '저장·가져온 평가금액의 현재 시세 또는 환율을 모두 검증할 수 없어 참고치로 표시합니다.',
})
_COLLECTION_INFO_PATTERNS = tuple(re.compile(pattern) for pattern in (
    r'[^\s:]+: SEC 최근 submissions 범위만 조회; 공시 본문 일부·첨부 일부 발췌\. 기업별 확장 태그·사업부 수치 자동 정규화 제외\.',
    r'[^\s:]+: DART (?:CFS|OFS) 단일 기준; 본문은 키워드 발췌, 주석·사업부 수치 완전 정규화 제외\.',
    r'[^\s:]+: 네이버 시세는 이번 조회에서 새로 수집했습니다 \(캐시 아님\)\.',
    r'[^\s:]+: Yahoo 시세 대체 확보 · 네이버페이 증권(?:\(미국\))?',
    # A current completed daily close / FX reference (the freshest
    # obtainable session, judged in market_sessions) is provenance,
    # not a collection gap. These patterns match only the exact
    # informational wording the producers emit for that case; the
    # older-close wording (누락/참고치) needs separate evidence, and
    # any failure marker in the same string still wins above.
    r'[^\s:]+: 실시간 시세 대신 .+ · [0-9]{4}-[0-9]{2}-[0-9]{2} 완료 일봉 종가(?: 참고치)? 사용 \(.+\)\.',
    r'[^\s:]+: [0-9]{4}-[0-9]{2}-[0-9]{2} 완료 일봉 종가 기준 평가 \(.+\)',
    r'USD/KRW: 실시간 환율 대신 .+ · [0-9]{4}-[0-9]{2}-[0-9]{2} 기준환율 사용 \(.+\)\.',
    r'USD/KRW [0-9]{4}-[0-9]{2}-[0-9]{2} 완료 기준환율 기준 환산 \(.+\)',
    r'표시 평가금액은 완료 일봉 종가·기준환율로 계산했습니다 \(실시간 시세 아님\)\.',
    # Explicit product-document opt-outs are the user's own choice,
    # disclosed as such; they are not collection failures. The
    # automatic SEC channel likewise stays optional when no
    # SEC_USER_AGENT identity is configured (like the FRED key):
    # the skip is named, never silently presented as collected.
    r'[^\s:]+: ETF/펀드 경로; 기업 재무비율 미적용\. 상품 공식문서 수집을 설정에서 건너뜀\.',
    r'[^\s:]+: ETF/펀드 경로; 기업 재무비율 미적용\. documents: \[\] 설정으로 상품 공식문서 자동 수집을 끔 \(opt-out\)\.',
    r'[^\s:]+: SEC_USER_AGENT 미설정으로 SEC 상품문서 동적 조회를 생략했습니다\..*',
    # NOTE: a "대체 채널 확보" fallback note is deliberately NOT an
    # informational pattern here. The wording alone proves nothing;
    # informational_collection_warning accepts it only with matching
    # delivered-source evidence for the same scope and datum.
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
    if not isinstance(warning, str):
        return None
    symbols = symbols or ()
    head = warning.split(':', 1)[0]
    korean_alias = re.fullmatch(r'([0-9][A-Z0-9]{5})\.(?:KS|KQ)', head)
    if korean_alias and korean_alias[1] in symbols:
        return korean_alias[1]
    for symbol in symbols:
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
    if '시세' in warning or '가격' in warning or '환율' in warning or '일봉' in warning:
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


# ---------------------------------------------------------------------------
# Channel-diversification offsets
# ---------------------------------------------------------------------------
#
# Collection runs over several channels (SEC/DART filings, issuer IR
# documents, Yahoo/Naver quotes, Yahoo RSS news, FRED and official
# central-bank feeds).  One channel failing while another channel
# delivered the *same datum* — same scope, same symbol/series/feed —
# is a completed collection with the substitute source on record.
# An unrelated success never offsets: a macro feed cannot cover a
# portfolio quote failure, a Bank of Korea headline cannot cover a
# KRW=X rate. Offset evidence must
# also be fresh (a stale quote/indicator/news item offsets nothing)
# and must not be a user-specified URL excerpt, whose official
# status is unverified.  Only when every channel for that datum
# failed does the gap stay partial/failed.

_OFFICIAL_KINDS = ('filing_excerpt', 'fund_document', 'financial')
# Macro quote symbols and the official daily series that may stand
# in for them (mirrors collectors.MACRO_SYMBOL_FRED; kept here so
# diagnostics stays import-light).  Treasury par yields are the same
# constant-maturity datum FRED redistributes as DGS*.
_MACRO_SUBSTITUTE_SERIES = {
    '^GSPC': ('SP500',), '^VIX': ('VIXCLS',),
    '^TNX': ('DGS10', 'UST_PAR_10Y'), 'CL=F': ('DCOILWTICO',),
    'KRW=X': ('DEXKOUS',), 'DX-Y.NYB': ('DTWEXBGS',),
    '^N225': ('NIKKEI225',),
}
_SERIES_EQUIVALENTS = {
    'DGS2': ('DGS2', 'UST_PAR_2Y'), 'DGS5': ('DGS5', 'UST_PAR_5Y'),
    'DGS10': ('DGS10', 'UST_PAR_10Y'), 'DGS30': ('DGS30', 'UST_PAR_30Y'),
}
_FEED_PUBLISHERS = ('Federal Reserve', 'ECB', 'Bank of Korea',
                    'Bank of Japan', '한국은행', '일본은행')
_FALLBACK_NOTE = re.compile(r'^(.+?): 대체 채널 확보 · (.+)$')


def _source_symbols(source):
    symbols = source.get('symbols') if isinstance(source, dict) else None
    return [s for s in symbols if isinstance(s, str)] if isinstance(symbols, list) else []


def _is_user_supplied(source):
    return '사용자 지정' in str(source.get('provider') or '')


def cached_valuation_reference(source):
    return (isinstance(source, dict) and source.get('kind') == 'quote'
            and source.get('completed_close') is True and source.get('fresh') is False
            and source.get('valuation_reference') is True
            and source.get('provider') in ('Yahoo Finance', '네이버페이 증권', '네이버페이 증권(미국)', 'Nasdaq')
            and isinstance(source.get('session_date'), str) and bool(_source_symbols(source)))


def _source_fresh(source):
    """Delivered evidence is current enough to offset a failure.

    Quotes/news are judged by observation age (a completed close
    judged not-current by market_sessions never offsets); indicators
    by their producer quality label (``최근 관측``), falling back to
    observation age only when no label exists; official documents
    may legitimately be months old, so only an explicit stale label
    disqualifies them.
    """
    quality = str(source.get('quality') or '')
    if any(marker in quality for marker in
           ('stale', '신선도 판정 불가', '시각 미확인', '미래 시각')):
        return False
    kind = source.get('kind')
    if kind in _OFFICIAL_KINDS:
        return True
    if kind == 'quote' and (source.get('fresh') is False or quality.startswith('오래된 관측')):
        return False
    if kind == 'indicator' and quality:
        return quality == '최근 관측'
    age = age_seconds(source.get('observed_at'))
    if age is None or age < -300:
        return False
    limit = {'quote': 7 * 86400, 'news': 14 * 86400,
             'indicator': 45 * 86400}.get(kind, 14 * 86400)
    return age <= limit


def _is_official_source(source):
    if not isinstance(source, dict) or _is_user_supplied(source):
        return False
    provider = str(source.get('provider') or '')
    if source.get('primary') is True and source.get('kind') in _OFFICIAL_KINDS:
        return _source_fresh(source)
    return (_provider_key(provider) in ('SEC', 'DART')
            and source.get('kind') in _OFFICIAL_KINDS
            and _source_fresh(source))


def _official_symbols(sources):
    return {symbol for source in sources or [] if _is_official_source(source)
            for symbol in _source_symbols(source)}


def _source_series_id(source):
    series = source.get('series_id')
    if isinstance(series, str) and series:
        return series
    content = source.get('content')
    if isinstance(content, str) and content.lstrip().startswith('{'):
        try:
            payload = json.loads(content)
        except ValueError:
            return None
        if isinstance(payload, dict) and isinstance(payload.get('series_id'), str):
            return payload['series_id']
    return None


def _channel_success(sources, symbol, kinds, *, exclude_provider=None):
    """A fresh delivered source of one of ``kinds`` for ``symbol``
    (any symbol when ``symbol`` is None), optionally from a different
    provider.  User-specified excerpts never offset."""
    for source in sources or []:
        if not isinstance(source, dict) or source.get('kind') not in kinds:
            continue
        if _is_user_supplied(source) or not _source_fresh(source):
            continue
        if symbol is not None and symbol not in _source_symbols(source):
            continue
        if exclude_provider and _provider_key(source.get('provider')) == exclude_provider:
            continue
        return source
    return None


def _macro_datum_evidence(head, sources):
    """Fresh evidence for exactly the macro datum ``head``: its
    registered substitute series, an equivalent series, a source
    recorded as ``substitute_for`` it, or a quote/indicator naming
    the symbol itself.  Anything else (another feed, another
    series) is not this datum."""
    substitutes = _MACRO_SUBSTITUTE_SERIES.get(head, ())
    equivalents = _SERIES_EQUIVALENTS.get(head, (head,))
    for source in sources or []:
        if not isinstance(source, dict) or _is_user_supplied(source) \
                or not _source_fresh(source):
            continue
        if source.get('kind') not in ('quote', 'indicator'):
            continue
        if source.get('substitute_for') == head:
            return source
        if head in _source_symbols(source):
            return source
        series = _source_series_id(source)
        if series and (series in substitutes or series in equivalents):
            return source
    return None


def optional_macro_warning(warning, sources):
    """Report the Hang Seng gap as supplemental when core observations arrived."""
    if not isinstance(warning, str) or not warning.startswith((
            '^HSI: 수집 실패 (', '^HSI: 거시 지표 수집 실패 (')):
        return False
    return (_channel_success(sources, None, ('indicator',)) is not None
            or any(_macro_datum_evidence(symbol, sources) is not None
                   for symbol in _MACRO_SUBSTITUTE_SERIES))


def _feed_publisher(name):
    for publisher in _FEED_PUBLISHERS:
        if name.startswith(publisher):
            return publisher
    return None


def _feed_evidence(head, sources, *, allow_gdelt=False):
    """Fresh news from the same publisher as feed ``head`` (another
    board of the same central bank counts; a different publisher
    does not), or a GDELT title search when the producer recorded
    that channel."""
    publisher = _feed_publisher(head)
    for source in sources or []:
        if not isinstance(source, dict) or source.get('kind') != 'news' \
                or _is_user_supplied(source) or not _source_fresh(source):
            continue
        provider = str(source.get('provider') or '')
        if publisher and provider.startswith(publisher):
            return source
        if allow_gdelt and provider == 'GDELT':
            return source
    return None


def _fallback_note_offset(text, scope, sources):
    """Evidence behind a producer "대체 채널 확보" note, or ``None``.

    The note's head names the datum and its channel names the
    substitute; both must match a delivered source.  A note with no
    matching source (trimmed sources, hand-edited report) is a gap,
    not provenance.
    """
    match = _FALLBACK_NOTE.match(text)
    if not match:
        return None
    head, channel = match.group(1).strip(), match.group(2).strip()
    if scope == 'macro':
        if _macro_datum_evidence(head, sources) is not None:
            return '대체 지표 근거 확인 (' + channel + ')'
        if _feed_evidence(head, sources,
                          allow_gdelt='GDELT' in channel) is not None:
            return '대체 피드 근거 확인 (' + channel + ')'
        return None
    # Portfolio scope: the head is the position symbol.  The channel
    # named in the note must match the evidence kind/provider.
    for source in sources or []:
        if not isinstance(source, dict) or head not in _source_symbols(source) \
                or not _source_fresh(source):
            continue
        kind = source.get('kind')
        provider = str(source.get('provider') or '')
        if 'GDELT' in channel:
            if provider == 'GDELT' and kind == 'news':
                return 'GDELT 뉴스 근거 확인'
            continue
        if 'SEC' in channel:
            if _is_official_source(source):
                return 'SEC 공식문서 근거 확인'
            continue
        if '공식문서 대체 URL' in channel:
            # The delivered document itself is the evidence; its
            # user-specified provenance stays labelled on the source
            # and it offsets only its own document channel.
            if kind in ('filing_excerpt', 'fund_document'):
                return '대체 URL 문서 근거 확인'
            continue
        if kind in ('quote', 'news', 'indicator') + _OFFICIAL_KINDS \
                and not _is_user_supplied(source):
            return '대체 채널 근거 확인 (' + channel + ')'
    return None


def collection_offset_reason(warning, symbols=(), *, scope='portfolio', sources=()):
    """Substitute-channel evidence offsetting ``warning``, or ``None``.

    Returns a short Korean record of which channel delivered instead.
    ``sources`` must be the bundle/report sources that actually
    arrived, in the same scope as the warning; without matching
    fresh evidence for the same datum nothing is offset.
    """
    if not isinstance(warning, str) or not warning.strip():
        return None
    text = warning.strip()
    sources = [s for s in sources or [] if isinstance(s, dict)]
    if not sources:
        return None
    if _FALLBACK_NOTE.match(text):
        return _fallback_note_offset(text, scope, sources)
    symbol = _warning_symbol(text, symbols)
    if scope == 'portfolio':
        for source in sources:
            if not cached_valuation_reference(source):
                continue
            ticker = symbol if symbol in _source_symbols(source) else _warning_symbol(text, _source_symbols(source))
            if ticker is None:
                continue
            quote_warning = text[len(ticker) + 1:].strip()
            close_note = (quote_warning.startswith(('실시간 시세 누락으로 ', '실시간 시세 누락; '))
                          and '완료 일봉 종가 참고치 사용' in quote_warning)
            if close_note or quote_warning in (
                    '완료 일봉 종가 참고치', 'Yahoo 시세 누락으로 네이버페이 증권 시세 사용',
                    'Yahoo 시세 누락으로 네이버페이 증권(미국) 시세 사용') or quote_warning.startswith((
                    '대체 완료 일봉 확인 실패 (',
                    'Yahoo chart 시세 실패 (', 'Yahoo 공급처 회로차단 중 (',
                    '네이버 대체 시세 실패 (', '네이버 대체 시세의 응답·종목·통화·관측 시각 확인 실패',
                    '공개 시세 시각이 오래됐거나 미확인; 완료 일봉 대체 조회.')):
                return '검증된 저장 종가로 참고 평가 (' + str(source['session_date']) + ')'
    official = _official_symbols(sources)
    head = text.split(':', 1)[0].strip()
    # ETF/fund prospectus substitute: emitted only after the SEC
    # prospectus sources were added; require that evidence anyway.
    if '상품 페이지 대신 SEC 투자설명서 사용' in text:
        if symbol in official or _channel_success(sources, symbol, ('fund_document',)):
            return 'SEC 투자설명서 대체 확보'
        return None
    # One official-document channel (issuer IR page) blocked/rate
    # limited while another *official* channel delivered for the
    # symbol.  A user-specified URL excerpt does not count here.
    if ' 추가 공식문서:' in text or ' 대체 상품문서:' in text:
        if symbol in official:
            return '다른 공식 채널로 공식문서 확보'
        return None
    # Yahoo RSS news failure: news is a supplementary channel.  An
    # official filing for the symbol, another fresh news channel for
    # the same symbol, or (macro scope) the symbol's own substitute
    # indicator means collection completed.
    if 'Yahoo RSS 뉴스 실패' in text:
        if scope == 'macro':
            if _macro_datum_evidence(head, sources) is not None:
                return '같은 지표의 공식 대체 시리즈 확보 (뉴스는 보조 채널)'
            if _channel_success(sources, head, ('news',),
                                exclude_provider='Yahoo Finance'):
                return '다른 뉴스 채널 확보'
            return None
        if symbol in official:
            return '공식 자료 확보 (뉴스는 보조 채널)'
        if symbol and _channel_success(sources, symbol, ('news',),
                                       exclude_provider='Yahoo Finance'):
            return '다른 뉴스 채널 확보'
        return None
    # Macro datum failure: only the same datum's substitute/equivalent
    # series, the same publisher's feed, or a GDELT search recorded
    # for that feed offsets it.  Unrelated official feeds and series
    # do not replace the requested datum.
    if scope == 'macro' and ('실패' in text or '거부' in text or '차단' in text):
        evidence = _macro_datum_evidence(head, sources)
        if evidence is not None:
            return ('같은 지표 대체 채널 확보 ('
                    + str(evidence.get('provider') or '지표') + ')')
        if _feed_publisher(head) and _feed_evidence(head, sources) is not None:
            return '같은 발행처 대체 피드 확보'
        return None
    # Quote channel failure with a substitute quote channel success
    # for the same symbol (Yahoo <-> Naver/Nasdaq completed close).
    if symbol and ('시세 실패' in text or '공개 시세 응답 없음' in text
                   or '공개 시세 갱신 실패' in text
                   or text.startswith((f'{symbol}: Yahoo 공급처 회로차단 중 (',
                                       f'{symbol}: 네이버 대체 시세의 응답·종목·통화·관측 시각 확인 실패'))):
        substitute = _channel_success(sources, symbol, ('quote',))
        if substitute is not None:
            return '대체 시세 채널 확보 (' + str(substitute.get('provider') or '시세') + ')'
        return None
    # Unverified manual price, but a market quote channel delivered a
    # fresh quote for the symbol in the same run: the valuation no
    # longer rests on the manual figure alone.  Without the quote it
    # stays a gap (see broker price_quality warnings).
    if symbol and '수기 입력 가격' in text and '미검증' in text:
        substitute = _channel_success(sources, symbol, ('quote',))
        if substitute is not None:
            return '시장 시세 채널 확보 (' + str(substitute.get('provider') or '시세') + ')'
        return None
    return None


def informational_collection_warning(warning, symbols=(), *, scope='portfolio',
                                     sources=()):
    """True when ``warning`` must not block ``complete``: known
    informational wording, or a channel failure offset by a substitute
    channel success evidenced in ``sources``."""
    if not isinstance(warning, str) or not warning.strip():
        return True
    if scope == 'macro' and optional_macro_warning(warning.strip(), sources):
        return True
    if classify_collection_warning(warning, symbols, scope=scope,
                                   assume_collection=True) is None:
        return True
    return collection_offset_reason(warning, symbols, scope=scope,
                                    sources=sources) is not None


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
            if scope == 'macro' and optional_macro_warning(warning, bundle.get('sources', [])):
                continue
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

    # Channel-diversification offsets: a failed channel whose material
    # another channel delivered (evidenced by the bundle's own sources)
    # is a completed collection.  The entry is kept as a success
    # record naming the substitute channel; only all-channel failures
    # stay partial/failed.
    bundle_sources = {scope: (bundle.get('sources') or [])
                      for scope, bundle in bundles if isinstance(bundle, dict)}
    for entry in entries:
        if entry['status'] == 'success':
            continue
        offset = collection_offset_reason(
            entry.get('warning') or entry['reason'],
            symbols if entry['scope'] == 'portfolio' else (),
            scope=entry['scope'],
            sources=bundle_sources.get(entry['scope'], []))
        if offset is not None:
            entry['status'] = 'success'
            entry['reason'] = entry['reason'] + ' (대체 채널 확보로 수집 완료: ' + offset + ')'
            entry['offset_by'] = offset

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
        if entry['scope'] == 'portfolio' and entry['symbol'] is None:
            entry['symbol'] = _warning_symbol(entry.get('warning') or entry['reason'], symbols)
        try:
            entry['sources'] = max(0, int(entry.get('sources') or 0))
        except (TypeError, ValueError, OverflowError):
            entry['sources'] = 0
        # The same warning stored as an entry and re-derived from the
        # warning list is one gap, even if the provider label differs.
        key = (entry['scope'], entry['symbol'],
               re.sub(r' \((?:대체 채널 확보로 수집 완료: .*|정보성 고지로 재분류)\)$',
                      '', entry['reason']))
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
                    # The stored section verdict rested on a warning
                    # that current classification treats as
                    # informational; re-judging the saved report
                    # resolves it instead of re-creating the gap.
                    continue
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
    scoped_warnings = {entry.get('warning') for entry in entries if isinstance(entry.get('warning'), str)}
    for warning in result.get('warnings') or []:
        if isinstance(warning, str) and any(
                marker in warning for marker in _ANALYSIS_NOTE_MARKERS):
            continue
        if isinstance(warning, str) and warning not in scoped_warnings:
            scope = _infer_gap_scope(warning, symbols)
            add(classify_collection_warning(warning, symbols if scope == 'portfolio' else (), scope=scope))
    sources = result.get('sources') or []
    # Saved-report re-judgement: a stored gap that current
    # classification treats as informational, or that a substitute
    # channel's delivered source offsets, resolves retroactively.
    # The entry stays on record as a success naming the offset; a gap
    # with no substitute evidence stays partial/failed.
    macro_sources = report_sources_for_scope(result, 'macro')
    portfolio_sources = report_sources_for_scope(result, 'portfolio')
    entries = [entry for entry in entries if not (entry['scope'] == 'macro' and optional_macro_warning(
        entry.get('warning') or entry['reason'], macro_sources))]
    for entry in entries:
        if entry['status'] == 'success':
            continue
        text = entry.get('warning') or entry['reason']
        # Same scope only: a portfolio gap is never re-judged as a
        # macro gap (or vice versa), so macro evidence cannot offset
        # a portfolio failure through the saved-report path.
        scope = entry['scope'] if entry['scope'] in ('portfolio', 'macro') \
            else 'portfolio'
        scope_sources = macro_sources if scope == 'macro' else portfolio_sources
        offset = collection_offset_reason(
            text, symbols if scope == 'portfolio' else (),
            scope=scope, sources=scope_sources)
        if offset is not None:
            entry['status'] = 'success'
            if '대체 채널 확보로 수집 완료' not in entry['reason']:
                entry['reason'] += ' (대체 채널 확보로 수집 완료: ' + offset + ')'
            entry['offset_by'] = offset
        elif informational_collection_warning(
                text, symbols if scope == 'portfolio' else (),
                scope=scope, sources=scope_sources):
            entry['status'] = 'success'
            entry['reason'] += ' (정보성 고지로 재분류)'
            entry['offset_by'] = '정보성 고지'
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


# A macro-link stage that ran to completion — model generation and
# evidence review both finished normally — and produced no verified
# link is an explicit "attempted, no link found" outcome, not an
# unfinished stage.  ``safe_analyze`` records it with this code; a
# stage that never ran, hit the usage limit, lacked context budget,
# or failed in the model/review call carries a different code (or
# none) and stays a blocking gap.  ``complete`` means every pipeline
# stage finished, not that a link exists for every holding — the
# same design as unmet coverage topics staying a checklist.
EMPTY_MACRO_LINK_CODE = 'EMPTY_SYNTHESIS'


def macro_link_attempted_empty(company):
    return (isinstance(company, dict)
            and company.get('macro_status') != 'ok'
            and company.get('macro_failure_code') == EMPTY_MACRO_LINK_CODE
            and not company.get('macro_links'))


def macro_link_complete(company):
    """Link stage finished: verified links, or attempted-empty.

    ``macro_status == 'ok'`` with no links is inconsistent (the deep
    validator rejects it) and never counts as finished."""
    return (isinstance(company, dict)
            and ((company.get('macro_status') == 'ok'
                  and bool(company.get('macro_links')))
                 or macro_link_attempted_empty(company)))


def _deep_companies(result):
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else {}
    return [c for c in deep.get('companies', []) if isinstance(c, dict)]


def report_sources_for_scope(result, scope):
    sources = result.get('sources') or []
    deep = result.get('research_v2')
    groups = deep.get('source_groups') if isinstance(deep, dict) else None
    if isinstance(groups, dict) and isinstance(groups.get(scope), list):
        ids = {item for item in groups[scope] if isinstance(item, str)}
        return [source for source in sources if isinstance(source, dict) and source.get('id') in ids]
    return sources


def _infer_gap_scope(text, symbols):
    """Scope of a stored gap reason when the caller does not know it.

    A held-symbol prefix is portfolio; a macro symbol/series/feed
    head is macro; everything else defaults to portfolio, the
    stricter reading (macro evidence then cannot offset it)."""
    head = text.split(':', 1)[0].strip()
    for prefix in ('수집 실패: ', '수집 부분 완료: '):
        if text.startswith(prefix):
            return _infer_gap_scope(text[len(prefix):], symbols)
    if head in symbols or head == 'USD/KRW':
        return 'portfolio'
    if head in _MACRO_SUBSTITUTE_SERIES or _feed_publisher(head) \
            or re.fullmatch(r'\^[A-Z0-9.\-]+|[A-Z0-9.\-]+(?:=[FX]|Y\.NYB)', head) \
            or head in _SERIES_EQUIVALENTS:
        return 'macro'
    return 'portfolio'


def resolved_gap_reason(reason, result, scope=None):
    """True when a stored gap reason no longer blocks ``complete``
    under current classification (informational wording, a substitute
    channel success evidenced by the report's sources, or an
    attempted-empty macro link).  Unknown reasons stay blocking.

    The reason is judged in exactly one scope — the caller's when
    known, otherwise inferred from its head — never in both, so a
    portfolio failure cannot be offset by macro evidence."""
    if not isinstance(reason, str) or not reason.strip():
        return False
    text = reason.strip()
    companies = _deep_companies(result)
    symbols = [c.get('symbol') for c in companies if c.get('symbol')]
    # Attempted-empty macro link, recorded as a stage/company reason.
    macro_open = [c for c in companies if c.get('macro_status') != 'ok']
    if macro_open and all(macro_link_attempted_empty(c) for c in macro_open):
        stripped = text
        for symbol in symbols:
            if stripped.startswith(symbol + ': '):
                stripped = stripped[len(symbol) + 2:]
        if stripped.startswith('거시 연결 실패:') or re.fullmatch(
                r'기업·거시 연결 \d+/\d+개 종목만 검토 통과', stripped):
            return True
    candidates = [text]
    for prefix in ('수집 실패: ', '수집 부분 완료: '):
        if text.startswith(prefix):
            candidates.append(text[len(prefix):])
    for symbol in symbols:
        if text.startswith(symbol + ': '):
            candidates.append(text[len(symbol) + 2:])
    # Offset suffix recorded on a re-judged collection entry.
    candidates = [re.sub(r' \(대체 채널 확보로 수집 완료: .*\)$', '', c)
                  for c in candidates]
    candidates = [re.sub(r' \(정보성 고지로 재분류\)$', '', c) for c in candidates]
    judged_scope = scope if scope in ('portfolio', 'macro') \
        else _infer_gap_scope(text, symbols)
    sources = report_sources_for_scope(result, judged_scope)
    return any(
        informational_collection_warning(
            candidate, symbols if judged_scope == 'portfolio' else (),
            scope=judged_scope, sources=sources)
        for candidate in candidates)


def checklist_items(result):
    """List unsettled topics, empty links, and supplemental index gaps.

    Coverage rows also remain in ``missing_items`` for existing consumers.
    """
    macro_sources = report_sources_for_scope(result, 'macro')
    items = [{'section': 'macro_observation', 'reason': warning}
             for warning in result.get('warnings', []) if optional_macro_warning(warning, macro_sources)]
    for company in _deep_companies(result):
        symbol = company.get('symbol', '')
        if macro_link_attempted_empty(company):
            items.append({'section': 'macro_link', 'symbol': symbol,
                          'reason': '거시 연결 시도 완료·연결 근거 없음: '
                                    + macro_link_failure_reason(company.get('macro_warnings'))})
        for row in company.get('coverage', []):
            if isinstance(row, dict) and row.get('status') != '검토 통과':
                items.append({'section': 'coverage', 'symbol': symbol,
                              'reason': '미충족 주제: ' + str(row.get('label', row.get('topic', ''))) +
                                        ' (' + str(row.get('reason', row.get('status', ''))) + ')'})
    return items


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
            # Stored gaps re-judged as informational / offset by a
            # substitute channel / attempted-empty macro link resolve
            # retroactively; coverage checklist rows stay.
            items.extend(dict(entry) for entry in stored
                         if isinstance(entry, dict) and entry.get('reason')
                         and (entry.get('section') == 'coverage'
                              or not resolved_gap_reason(
                                  str(entry['reason']), result,
                                  scope=('macro' if entry.get('section') in
                                         ('collection_macro', 'macro')
                                         else entry.get('scope')
                                         if entry.get('scope') in
                                         ('portfolio', 'macro')
                                         else None))))
    if diagnostics.get('pipeline_error'):
        items.append({'section': 'pipeline',
                      'reason': '분석 파이프라인 구조 검증 실패 (' + str(diagnostics['pipeline_error']) + '); 수집 출처는 보존됨'})
    collection = collection_status_for_result(result)
    items.extend(collection_missing_items(collection))
    companies = _deep_companies(result)
    for key in ('macro', 'synthesis'):
        summary = _stage_summary(result.get(key))
        if summary['status'] == 'completed':
            continue
        # A stage marked partial only because collection warnings
        # were gaps under the old classification, or a synthesis
        # aggregate with no findings because every link stage
        # finished attempted-empty, is not a missing item.
        if key == 'macro' and (result.get('macro') or {}).get('status') == 'ok' \
                and collection['status'] == 'completed':
            continue
        if key == 'synthesis' and companies and all(
                macro_link_complete(c) for c in companies):
            continue
        if resolved_gap_reason(str(summary.get('reason', '')), result,
                               scope='macro' if key == 'macro' else None):
            continue
        items.append({'section': key, 'reason': summary.get('reason', key + ' stage failed')})
    if deep is not None:
        for company in deep.get('companies', []):
            symbol = company.get('symbol', '')
            if company.get('status') != 'ok':
                items.append({'section': 'company', 'symbol': symbol,
                              'reason': '기업 분석 실패: ' + issuer_failure_reason(company)})
            if company.get('macro_status') != 'ok' \
                    and not macro_link_attempted_empty(company):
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


def _stored_gap_evidence(result, collection=None):
    """True when the stored report actually records why it was
    partial.  Promotion on re-judgement requires this: a report
    whose warnings/reasons were trimmed (or never recorded) has an
    unknown partial cause and must not silently become complete."""
    if any(isinstance(r, str) and r.strip()
           for r in result.get('partial_reasons', []) or []):
        return True
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else {}
    diagnostics = result.get('diagnostics') if isinstance(result.get('diagnostics'), dict) else {}
    for stored in (result.get('missing_items'), deep.get('missing_items'),
                   diagnostics.get('missing_items')):
        if isinstance(stored, list) and any(
                (isinstance(e, dict) and e.get('section') != 'coverage'
                 and e.get('reason'))
                or (isinstance(e, str) and e.strip()) for e in stored):
            return True
    for sections in (result.get('section_status'), deep.get('section_status'),
                     diagnostics.get('section_status')):
        if isinstance(sections, dict) and any(
                isinstance(v, dict) and v.get('status') in ('partial', 'failed')
                for v in sections.values()):
            return True
    if isinstance(collection, dict) and any(
            entry.get('offset_by') for entry in collection.get('entries', [])):
        return True
    return False


def _symbol_status_gate(value, companies, ok_statuses):
    """Technical/price-history gate: present, covering every
    company, and ok for each.  Absence is not completion."""
    if isinstance(value, dict):
        rows = value
    elif isinstance(value, list):
        rows = {row.get('symbol'): row for row in value
                if isinstance(row, dict) and row.get('symbol')}
    else:
        return False
    if not rows:
        return False
    symbols = [c.get('symbol') for c in companies if c.get('symbol')]
    if symbols and not set(symbols) <= set(rows):
        return False
    return all(isinstance(row, dict) and row.get('status') in ok_statuses
               for row in rows.values())


def rejudged_complete(result, collection, blocking, unresolved_reasons):
    """The one retroactive-promotion gate, shared by diagnostics
    and the server boundary.

    Every stage is re-verified from stored fields — companies,
    macro links (ok requires links), portfolio/macro findings,
    synthesis, collection, technical analysis, and price history
    when recorded — and the stored report must still show the gap
    that re-judgement resolved.  Any unverifiable gate, a missing
    technical stage, or lost warnings keep the report partial."""
    companies = _deep_companies(result)
    if not companies or not all(
            c.get('status') == 'ok' and macro_link_complete(c)
            for c in companies):
        return False
    for key in ('portfolio', 'macro'):
        stage = result.get(key) or {}
        if stage.get('status') != 'ok' \
                or not (stage.get('report') or {}).get('findings'):
            return False
    synthesis = result.get('synthesis') or {}
    if not (synthesis.get('report') or {}).get('findings') \
            and synthesis.get('status') != 'ok':
        # Empty synthesis is consistent only as attempted-empty
        # links, already verified per company above; a failed
        # synthesis stage with linked companies is not.
        if any(c.get('macro_status') == 'ok' for c in companies):
            return False
    if collection.get('status') != 'completed' or blocking \
            or unresolved_reasons or result.get('preliminary') \
            or (result.get('diagnostics') or {}).get('pipeline_error'):
        return False
    if not _symbol_status_gate(result.get('technical_analysis'),
                               companies, ('ok', 'completed')):
        return False
    if 'price_history_status' in result and not _symbol_status_gate(
            result.get('price_history_status'), companies, ('ok',)):
        return False
    return _stored_gap_evidence(result, collection)


def summarize_report(result):
    """Per-section diagnostics for one saved report dict.

    Returns ``{'complete', 'sections', 'companies', 'missing_items',
    'model_error_codes', 'quality'}``. ``sections`` maps each section name
    to ``{'status': 'completed'|'partial'|'failed', ...}`` with a short
    ``reason`` whenever it is not completed. This never relabels a partial
    report as complete: a stored ``complete=True`` is cleared by partial
    reasons, a preliminary save, partial/failed collection, or any
    non-coverage missing item.  Conversely, a saved report whose only
    gaps re-judge as informational, substitute-channel offsets, or
    attempted-empty macro links — with every stage gate re-verified
    from the stored fields — is complete on re-judgement.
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
                              'macro_status': 'completed' if macro_link_complete(company) else 'failed',
                              'macro_link_outcome': ('linked' if company.get('macro_status') == 'ok'
                                                     else 'no_link' if macro_link_attempted_empty(company)
                                                     else 'failed'),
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
    # Re-judged sections: collection sub-sections follow the derived
    # collection verdict, and synthesis/macro sections marked partial
    # only by now-resolved gaps return to completed.
    deep_companies = _deep_companies(result)
    if collection['status'] == 'completed':
        for key in ('collection_portfolio', 'collection_macro'):
            if isinstance(sections.get(key), dict) \
                    and sections[key].get('status') in ('partial', 'failed'):
                warnings = sections[key].get('warnings') or []
                key_scope = key.removeprefix('collection_')
                if (warnings or sections[key].get('reason')) \
                        and all(resolved_gap_reason(str(w), result,
                                                    scope=key_scope)
                                for w in warnings) \
                        and (not sections[key].get('reason')
                             or resolved_gap_reason(
                                 str(sections[key]['reason']), result,
                                 scope=key_scope)):
                    sections[key] = {**sections[key], 'status': 'completed'}
                    sections[key].pop('reason', None)
        macro_reason = str((sections.get('macro') or {}).get('reason') or '')
        if isinstance(sections.get('macro'), dict) \
                and sections['macro'].get('status') == 'partial' \
                and (result.get('macro') or {}).get('status') == 'ok' \
                and macro_reason.startswith('거시 수집이 부분 완료: ') \
                and resolved_gap_reason(
                    macro_reason.removeprefix('거시 수집이 부분 완료: '),
                    result, scope='macro'):
            sections['macro'] = {'status': 'completed'}
        companies_reason = str((sections.get('companies') or {}).get('reason') or '')
        if isinstance(sections.get('companies'), dict) \
                and sections['companies'].get('status') == 'partial' \
                and company_status == 'completed' \
                and companies_reason.startswith('기업 자료 수집이 부분 완료: ') \
                and resolved_gap_reason(
                    companies_reason.removeprefix('기업 자료 수집이 부분 완료: '),
                    result, scope='portfolio'):
            sections['companies'] = {**sections['companies'], 'status': 'completed'}
            sections['companies'].pop('reason', None)
    if deep_companies and all(macro_link_complete(c) for c in deep_companies) \
            and isinstance(sections.get('synthesis'), dict) \
            and sections['synthesis'].get('status') in ('partial', 'failed'):
        sections['synthesis'] = {'status': 'completed'}
    quality = (deep or {}).get('quality') if deep is not None else None
    missing = missing_items(result)
    # Coverage-topic gaps stay a checklist (see research_runtime); every
    # other missing item, and any partial/failed collection, clears
    # complete even in an older report that stored complete=True.
    blocking = [item for item in missing if item.get('section') != 'coverage']
    unresolved_reasons = [reason for reason in result.get('partial_reasons', [])
                          if not resolved_gap_reason(str(reason), result)]
    # Re-judgement promotion: the shared gate re-verifies every
    # stage (technical analysis included) and requires the stored
    # gap record that re-judgement resolved.
    rejudged = rejudged_complete(result, collection, blocking,
                                 unresolved_reasons)
    return {'at': now(),
            'complete': (bool(result.get('complete')) and not unresolved_reasons
                         and not result.get('preliminary')
                         and collection['status'] == 'completed' and not blocking)
                        or rejudged,
            'collection_status': collection,
            'partial_reasons': unresolved_reasons,
            'checklist_items': checklist_items(result),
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
