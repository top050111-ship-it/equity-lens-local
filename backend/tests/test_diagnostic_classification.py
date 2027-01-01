# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Diagnostic classification: informational notes and substitute-channel
offsets must not force partial; all-channel failures and real gaps must.
Macro-link attempted-empty (EMPTY_SYNTHESIS) is a finished stage.
Offline fixtures only; no model or network calls.
"""
import copy
import unittest

from agents import Report
from common import evidence, now
from deep_research import run_deep_research, validate_deep_result
from diagnostics import (build_collection_status, checklist_items,
                         classify_collection_warning, collection_offset_reason,
                         informational_collection_warning, macro_link_complete,
                         missing_items, summarize_report)
from research_runtime import build_section_status, record_section_status
from tests.test_research import FixtureModel, bundles


def source(eid, kind='financial', provider='SEC', primary=True, **extra):
    row = dict(id=eid, kind=kind, provider=provider, primary=primary,
               title=eid, content='content ' + eid,
               url='https://example.com/' + eid, observed_at=now(),
               retrieved_at=now(), symbols=[], quality='최근 관측')
    row.update(extra)
    return row


OFFICIAL = source('EOFF', symbols=['TEST'])
FRED = source('EFRED', kind='indicator', provider='FRED', primary=None)

INFO_WARNINGS = [
    'TEST 2026-01-01 annual: 유동비율 미계산 — 같은 기간·기준의 짝 입력 유동부채이(가) 없습니다 (분자 유동자산 10 USD만 확인).',
    'TEST 2026-01-01 annual: 매출 전년 동기 대비 증감률 미계산 — 같은 계정·기간 유형의 비교 기간 매출이 없거나 모호합니다.',
    '표시 평가금액은 최신 시장 시세·환율을 모두 검증한 금액이 아닌 참고치입니다.',
]


class InformationalClassificationTests(unittest.TestCase):
    def test_saved_price_age_is_not_attributed_to_dart(self):
        warning = '000660: 제공처 가격 기준이 저장 시각보다 과거라 갱신 실패; 저장 가격 유지.'
        entry = classify_collection_warning(
            warning, ['000660'], provider_hint='DART', assume_collection=True)
        self.assertEqual((entry['symbol'], entry['provider'], entry['status']),
                         ('000660', '시세·환율', 'failed'))

    def test_uncomputable_and_reference_notes_are_informational(self):
        for warning in INFO_WARNINGS:
            self.assertIsNone(classify_collection_warning(
                warning, ['TEST'], assume_collection=True), warning)

    def test_info_only_collection_completes(self):
        portfolio = {'sources': [OFFICIAL], 'warnings': list(INFO_WARNINGS)}
        macro = {'sources': [FRED], 'warnings': []}
        status = build_collection_status(
            portfolio, macro, symbols=['TEST'],
            dossiers={'TEST': {'symbol': 'TEST', 'warnings': [], 'records': []}})
        self.assertEqual(status['status'], 'completed')

    def test_reference_note_does_not_hide_real_gap(self):
        # The valuation reference disclosure is informational, but the
        # unverified manual price behind it keeps blocking on its own.
        portfolio = {'sources': [OFFICIAL], 'warnings': [
            INFO_WARNINGS[-1], 'TEST: 수기 입력 가격 · 시장 시세 미검증']}
        status = build_collection_status(
            portfolio, {'sources': [FRED], 'warnings': []}, symbols=['TEST'],
            dossiers={'TEST': {'symbol': 'TEST', 'warnings': [], 'records': []}})
        self.assertEqual(status['status'], 'partial')


class ChannelOffsetTests(unittest.TestCase):
    def _status(self, portfolio_warnings, portfolio_sources,
                macro_warnings=(), macro_sources=(FRED,)):
        return build_collection_status(
            {'sources': list(portfolio_sources),
             'warnings': list(portfolio_warnings)},
            {'sources': list(macro_sources), 'warnings': list(macro_warnings)},
            symbols=['TEST'],
            dossiers={'TEST': {'symbol': 'TEST', 'warnings': [], 'records': []}})

    def test_substitute_channel_success_completes_with_record(self):
        cases = [
            # IR document blocked, SEC filing delivered.
            (['TEST 추가 공식문서: HTTP_403'], [OFFICIAL], (), (FRED,)),
            (['TEST 추가 공식문서: HTTP_429'], [OFFICIAL], (), (FRED,)),
            # ETF prospectus substitute delivered.
            (['TEST: 상품 페이지 대신 SEC 투자설명서 사용; 문서 기준일 2026-01-01; '
              '최신 편입비중을 보장하지 않음'],
             [source('EFUND', kind='fund_document', symbols=['TEST'])], (), (FRED,)),
            # Yahoo RSS news failed, official filing delivered.
            (['TEST: Yahoo RSS 뉴스 실패 (HTTP_429)'], [OFFICIAL], (), (FRED,)),
            # Yahoo quote failed, Naver quote delivered.
            (['TEST: Yahoo chart 시세 실패 (HTTP_429)'],
             [OFFICIAL, source('EQ', kind='quote', provider='네이버페이 증권',
                               primary=None, symbols=['TEST'])], (), (FRED,)),
            # Manual price unverified, market quote delivered.
            (['TEST: 수기 입력 가격 · 시장 시세 미검증'],
             [OFFICIAL, source('EQ', kind='quote', provider='Yahoo Finance',
                               primary=None, symbols=['TEST'])], (), (FRED,)),
            # Macro Yahoo index failed, its own substitute series
            # (SP500 for ^GSPC) delivered.
            ([], [OFFICIAL], ['^GSPC: 수집 실패 (HTTP_429)'],
             (source('ESPX', kind='indicator', provider='FRED',
                     primary=None, substitute_for='^GSPC',
                     content='{"series_id": "SP500"}'),)),
            # KRW=X failed, its DEXKOUS substitute delivered.
            ([], [OFFICIAL], ['KRW=X: Yahoo chart 시세 실패 (HTTP_429)'],
             (source('EDEX', kind='indicator', provider='FRED',
                     primary=None, substitute_for='KRW=X',
                     content='{"series_id": "DEXKOUS"}'),)),
        ]
        for warnings, sources, macro_warnings, macro_sources in cases:
            with self.subTest(warnings=warnings, macro_warnings=macro_warnings):
                status = self._status(warnings, sources, macro_warnings,
                                      macro_sources)
                self.assertEqual(status['status'], 'completed')
                # The offset is on record, not silently dropped.
                self.assertTrue(any('대체 채널 확보로 수집 완료' in e['reason']
                                    for e in status['entries']))

    def test_all_channels_failed_stays_partial(self):
        news_only = [source('EN', kind='news', provider='Yahoo Finance',
                            primary=None, symbols=['TEST'])]
        cases = [
            (['TEST 추가 공식문서: HTTP_403'], news_only, (), (FRED,)),
            (['TEST: Yahoo RSS 뉴스 실패 (HTTP_429)'], news_only, (), (FRED,)),
            (['TEST: Yahoo chart 시세 실패 (HTTP_429)'], [OFFICIAL], (), (FRED,)),
            (['TEST: 수기 입력 가격 · 시장 시세 미검증'], [OFFICIAL], (), (FRED,)),
            ([], [OFFICIAL], ['^GSPC: 수집 실패 (HTTP_429)'],
             (source('EY', kind='quote', provider='Yahoo Finance',
                     primary=None),)),
            # An unrelated official feed/series never offsets a
            # macro datum: a BOK headline is not a KRW=X rate, a
            # generic FRED series is not ^GSPC. News alone is also
            # insufficient when the only requested index failed.
            ([], [OFFICIAL], ['KRW=X: Yahoo chart 시세 실패 (HTTP_429)'],
             (source('EBOK', kind='news', provider='Bank of Korea 정책',
                     primary=None),)),
            ([], [OFFICIAL], ['^GSPC: 수집 실패 (HTTP_429)'], (FRED,)),
            ([], [OFFICIAL], ['^HSI: 수집 실패 (HTTP_429)'],
             (source('ENEWS', kind='news', provider='Yahoo Finance', primary=None),)),
            # A FRED series / official feed failure is not offset by
            # other official feeds succeeding.
            ([], [OFFICIAL], ['DGS10: 수집 실패 (HTTP_429)'], (FRED,)),
            ([], [OFFICIAL], ['Federal Reserve: 수집 실패 (HTTP_403)'], (FRED,)),
        ]
        for warnings, sources, macro_warnings, macro_sources in cases:
            with self.subTest(warnings=warnings, macro_warnings=macro_warnings):
                status = self._status(warnings, sources, macro_warnings,
                                      macro_sources)
                self.assertEqual(status['status'], 'partial')

    def test_real_gaps_stay_partial(self):
        for warning in (
                'TEST: 정규화 가능한 공식 재무값 없음; 뉴스로 재무 수치 대체 금지',
                'TEST 공식자료: HTTP_403',
                'FRED DGS10: 최신 관측이 신선도 기준을 초과한 stale 자료입니다.',
                'SEC: 라이브 조회 실패로 만료 캐시 사용 (약 30시간 전 수집, TTL 만료).'):
            self.assertFalse(informational_collection_warning(
                warning, ['TEST'], sources=[OFFICIAL, FRED]), warning)
            self.assertIsNone(collection_offset_reason(
                warning, ['TEST'], sources=[OFFICIAL, FRED]), warning)

    def test_korean_rss_warning_matches_only_the_same_issuers_official_source(self):
        official = {**OFFICIAL, 'provider': 'DART', 'symbols': ['000660']}
        for ticker in ('000660.KS', '000660.KQ'):
            warning = f'{ticker}: Yahoo RSS 뉴스 실패 (HTTP 429) · GDELT 대체도 확보 못함 (timeout)'
            self.assertTrue(informational_collection_warning(warning, ['000660'], sources=[official]))
            self.assertFalse(informational_collection_warning(warning, ['000660'], sources=[OFFICIAL]))

    def test_macro_warning_is_not_duplicated_as_portfolio_failure_on_read(self):
        warning = '^HSI: 수집 실패 (Yahoo Finance ^HSI: Yahoo RSS 뉴스 실패 (HTTP 429))'
        from diagnostics import collection_status_for_result
        result = {'sources': [OFFICIAL, FRED], 'warnings': [warning], 'research_v2': {
            'source_groups': {'portfolio': ['EOFF'], 'macro': ['EFRED']}}}
        self.assertEqual(collection_status_for_result(result)['status'], 'completed')
        result['research_v2']['source_groups']['macro'] = []
        status = collection_status_for_result(result)
        self.assertEqual(status['status'], 'partial')
        self.assertEqual([(entry['scope'], entry['reason']) for entry in status['entries']], [('macro', warning)])

    def test_attached_pattern_reproduction_completes(self):
        # The recurring partial pattern: uncomputable ratios, RSS and
        # IR channel failures with official material present, macro
        # Yahoo index failure with FRED present, valuation reference.
        snapshot, portfolio, macro = bundles()
        portfolio['sources'].append(evidence(
            'SEC', 'TEST 공시', 'https://example.com/filing',
            'TEST filing content', now(), kind='filing_excerpt',
            symbols=['TEST'], primary=True))
        portfolio['warnings'] = INFO_WARNINGS + [
            'TEST: Yahoo RSS 뉴스 실패 (HTTP_429)',
            'TEST 추가 공식문서: HTTP_403',
        ]
        macro['sources'].append(evidence(
            'FRED', 'S&P 500', 'https://example.com/fred',
            {'series_id': 'SP500'}, now(), kind='indicator',
            structured=True, quality='최근 관측', substitute_for='^GSPC'))
        macro['warnings'] = ['^GSPC: 수집 실패 (HTTP_429)']
        result = run_deep_research(FixtureModel(), snapshot, portfolio, macro)
        self.assertTrue(result['complete'])
        self.assertEqual(result['collection_status']['status'], 'completed')
        result['technical_analysis'] = {'TEST': {'status': 'ok'}}
        result['price_history_status'] = {'TEST': {'status': 'ok'}}
        record_section_status(result, portfolio, macro,
                              expected_symbols=['TEST'])
        self.assertTrue(result['complete'], result['partial_reasons'])
        self.assertEqual(result['partial_reasons'], [])


class EmptySynthesisModel(FixtureModel):
    def analyze(self, role, payload):
        if role == 'synthesis':
            return Report(summary='', findings=[], conflicts=[],
                          watchlist=[], limitations=[])
        return super().analyze(role, payload)


class RejectSynthesisModel(FixtureModel):
    def review(self, role, payload):
        if role == 'synthesis':
            self.reject = True
            try:
                return super().review(role, payload)
            finally:
                self.reject = False
        return super().review(role, payload)


class MacroLinkOutcomeTests(unittest.TestCase):
    def _run(self, model):
        snapshot, portfolio, macro = bundles()
        result = run_deep_research(model, snapshot, portfolio, macro)
        result['technical_analysis'] = {'TEST': {'status': 'ok'}}
        result['price_history_status'] = {'TEST': {'status': 'ok'}}
        record_section_status(result, portfolio, macro,
                              expected_symbols=['TEST'])
        return result

    def test_attempted_empty_link_completes_as_checklist(self):
        for model in (EmptySynthesisModel(), RejectSynthesisModel()):
            with self.subTest(model=type(model).__name__):
                result = self._run(model)
                company = result['research_v2']['companies'][0]
                self.assertEqual(company['macro_status'], 'failed')
                self.assertEqual(company['macro_failure_code'],
                                 'EMPTY_SYNTHESIS')
                self.assertTrue(macro_link_complete(company))
                self.assertTrue(result['complete'], result['partial_reasons'])
                self.assertEqual(result['partial_reasons'], [])
                self.assertTrue(any(
                    item['section'] == 'macro_link'
                    for item in result['checklist_items']))
                self.assertFalse(any(
                    item['section'] == 'macro_link'
                    for item in result['missing_items']))
                validate_deep_result(
                    result['research_v2'],
                    {s['id'] for s in result['sources']})

    def test_unattempted_or_failed_link_stays_partial(self):
        class ExplodingSynthesis(FixtureModel):
            def analyze(self, role, payload):
                if role == 'synthesis':
                    raise ValueError('fixture synthesis failure')
                return super().analyze(role, payload)

        result = self._run(ExplodingSynthesis())
        company = result['research_v2']['companies'][0]
        self.assertNotEqual(company.get('macro_failure_code'),
                            'EMPTY_SYNTHESIS')
        self.assertFalse(result['complete'])
        self.assertTrue(any(item['section'] == 'macro_link'
                            for item in result['missing_items']))

        # Usage-limit / never-attempted codes stay blocking in
        # diagnostics even with empty links.
        for code in ('CODEX_USAGE_LIMIT', None):
            saved = copy.deepcopy(result)
            saved_company = saved['research_v2']['companies'][0]
            if code:
                saved_company['macro_failure_code'] = code
            else:
                saved_company.pop('macro_failure_code', None)
            self.assertFalse(macro_link_complete(saved_company))
            self.assertTrue(any(item['section'] == 'macro_link'
                                for item in missing_items(saved)))

    def test_validate_rejects_empty_code_with_links(self):
        result = self._run(FixtureModel())
        deep = copy.deepcopy(result['research_v2'])
        deep['companies'][0]['macro_failure_code'] = 'EMPTY_SYNTHESIS'
        with self.assertRaises(ValueError):
            validate_deep_result(deep, {s['id'] for s in result['sources']})


class SavedReportRejudgementTests(unittest.TestCase):
    def test_saved_partial_resolves_retroactively(self):
        snapshot, portfolio, macro = bundles()
        portfolio['sources'].append(evidence(
            'SEC', 'TEST 공시', 'https://example.com/filing',
            'TEST filing content', now(), kind='filing_excerpt',
            symbols=['TEST'], primary=True))
        result = run_deep_research(EmptySynthesisModel(), snapshot,
                                   portfolio, macro)
        result['technical_analysis'] = {'TEST': {'status': 'ok'}}
        result['price_history_status'] = {'TEST': {'status': 'ok'}}
        record_section_status(result, portfolio, macro,
                              expected_symbols=['TEST'])
        self.assertTrue(result['complete'])
        # Rewrite as the old classification would have saved it.
        saved = copy.deepcopy(result)
        saved['complete'] = False
        saved['report_status'] = 'partial'
        saved['partial_reasons'] = [
            'TEST: Yahoo RSS 뉴스 실패 (HTTP_429)',
            '거시 연결 실패: 통과한 주장이 없어 이 단계를 실패로 표시합니다.',
        ]
        saved['missing_items'] = [
            {'section': 'collection_portfolio',
             'reason': 'TEST: Yahoo RSS 뉴스 실패 (HTTP_429)'},
            {'section': 'macro_link', 'symbol': 'TEST',
             'reason': '거시 연결 실패: 통과한 주장이 없어 이 단계를 실패로 표시합니다.'},
        ]
        saved['collection_status'] = {
            'status': 'partial',
            'entries': [{'scope': 'portfolio', 'symbol': 'TEST',
                         'provider': '뉴스/RSS', 'status': 'failed',
                         'reason': 'TEST: Yahoo RSS 뉴스 실패 (HTTP_429)',
                         'warning': 'TEST: Yahoo RSS 뉴스 실패 (HTTP_429)',
                         'sources': 0}],
            'summary': {'success': 0, 'partial': 0, 'failed': 1},
            'sources': len(saved['sources'])}
        saved['research_v2']['collection_status'] = copy.deepcopy(
            saved['collection_status'])
        summary = summarize_report(saved)
        self.assertTrue(summary['complete'], summary['missing_items'])
        self.assertEqual(summary['collection_status']['status'], 'completed')
        self.assertTrue(any(item['section'] == 'macro_link'
                            for item in summary['checklist_items']))
        import server
        parsed = server.report(saved)
        self.assertTrue(parsed['complete'])
        self.assertEqual(parsed['partial_reasons'], [])
        self.assertTrue(server.report(parsed)['complete'])

    def test_saved_real_gap_stays_partial(self):
        snapshot, portfolio, macro = bundles()
        result = run_deep_research(FixtureModel(), snapshot, portfolio, macro)
        result['technical_analysis'] = {'TEST': {'status': 'ok'}}
        result['price_history_status'] = {'TEST': {'status': 'ok'}}
        record_section_status(result, portfolio, macro,
                              expected_symbols=['TEST'])
        saved = copy.deepcopy(result)
        saved['complete'] = False
        saved['partial_reasons'] = ['TEST: 정규화 가능한 공식 재무값 없음']
        saved['missing_items'] = [{'section': 'collection_portfolio',
                                   'reason': 'TEST: 정규화 가능한 공식 재무값 없음'}]
        self.assertFalse(summarize_report(saved)['complete'])
        import server
        self.assertFalse(server.report(saved)['complete'])


class ScopeAndEvidenceTests(unittest.TestCase):
    """Cross-review regressions: scope leak, unrelated-macro offset,
    stale/user-supplied offset evidence, evidence-free fallback
    notes, and promotion gates."""

    def _status(self, portfolio_warnings, portfolio_sources,
                macro_warnings=(), macro_sources=(FRED,)):
        return build_collection_status(
            {'sources': list(portfolio_sources),
             'warnings': list(portfolio_warnings)},
            {'sources': list(macro_sources), 'warnings': list(macro_warnings)},
            symbols=['TEST'],
            dossiers={'TEST': {'symbol': 'TEST', 'warnings': [], 'records': []}})

    def test_portfolio_quote_failure_not_offset_by_macro_evidence(self):
        # Saved-report path: the portfolio warning must not be
        # re-judged in macro scope against macro sources.
        from diagnostics import collection_status_for_result, resolved_gap_reason
        result = {
            'research_v2': {'companies': [{'symbol': 'TEST'}]},
            'sources': [OFFICIAL,
                        source('ESPX', kind='indicator', provider='FRED',
                               primary=None, substitute_for='^GSPC',
                               content='{"series_id": "SP500"}')],
            'warnings': ['TEST: Yahoo chart 시세 실패 (HTTP_429)'],
            'collection_status': {
                'status': 'partial',
                'entries': [{'scope': 'portfolio', 'symbol': 'TEST',
                             'provider': 'Yahoo Finance', 'status': 'failed',
                             'reason': 'TEST: Yahoo chart 시세 실패 (HTTP_429)',
                             'warning': 'TEST: Yahoo chart 시세 실패 (HTTP_429)',
                             'sources': 0}],
                'summary': {'success': 0, 'partial': 0, 'failed': 1},
                'sources': 2},
        }
        self.assertEqual(collection_status_for_result(result)['status'],
                         'partial')
        self.assertFalse(resolved_gap_reason(
            'TEST: Yahoo chart 시세 실패 (HTTP_429)', result))
        self.assertFalse(resolved_gap_reason(
            'TEST: Yahoo chart 시세 실패 (HTTP_429)', result,
            scope='portfolio'))

    def test_stale_quote_does_not_offset(self):
        from datetime import datetime, timedelta, timezone
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        status = self._status(
            ['TEST: Yahoo chart 시세 실패 (HTTP_429)'],
            [OFFICIAL, source('EQ', kind='quote',
                              provider='네이버페이 증권', primary=None,
                              symbols=['TEST'], observed_at=old)])
        self.assertEqual(status['status'], 'partial')
        delayed = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        status = self._status(
            ['TEST: Yahoo chart 시세 실패 (HTTP_429)'],
            [OFFICIAL, source('EQ', kind='quote', provider='네이버페이 증권',
                              primary=None, symbols=['TEST'], observed_at=delayed,
                              quality='오래된 관측 또는 휴장')])
        self.assertEqual(status['status'], 'partial')
        # A completed close judged not-current never offsets either.
        status = self._status(
            ['TEST: Yahoo chart 시세 실패 (HTTP_429)'],
            [OFFICIAL, source('EQ', kind='quote', provider='Nasdaq',
                              primary=None, symbols=['TEST'],
                              completed_close=True, fresh=False)])
        self.assertEqual(status['status'], 'partial')

    def test_user_supplied_excerpt_is_not_official_evidence(self):
        status = self._status(
            ['TEST 추가 공식문서: HTTP_403'],
            [source('EUSER', kind='filing_excerpt',
                    provider='사용자 지정 공식문서', primary=True,
                    symbols=['TEST'])])
        self.assertEqual(status['status'], 'partial')

    def test_fallback_note_requires_matching_evidence(self):
        note = 'TEST: 대체 채널 확보 · GDELT 뉴스 제목 1건'
        self.assertFalse(informational_collection_warning(
            note, ['TEST'], sources=[OFFICIAL]))
        gdelt = source('EG', kind='news', provider='GDELT', primary=None,
                       symbols=['TEST'])
        self.assertTrue(informational_collection_warning(
            note, ['TEST'], sources=[OFFICIAL, gdelt]))
        # The wording alone classifies as a gap (fail-closed).
        self.assertIsNotNone(classify_collection_warning(
            note, ['TEST'], assume_collection=True))

    def _complete_saved(self):
        snapshot, portfolio, macro = bundles()
        portfolio['sources'].append(evidence(
            'SEC', 'TEST 공시', 'https://example.com/filing',
            'TEST filing content', now(), kind='filing_excerpt',
            symbols=['TEST'], primary=True))
        result = run_deep_research(FixtureModel(), snapshot,
                                   portfolio, macro)
        result['technical_analysis'] = {'TEST': {'status': 'ok'}}
        result['price_history_status'] = {'TEST': {'status': 'ok'}}
        record_section_status(result, portfolio, macro,
                              expected_symbols=['TEST'])
        self.assertTrue(result['complete'], result['partial_reasons'])
        return result

    def test_promotion_requires_technical_analysis(self):
        saved = copy.deepcopy(self._complete_saved())
        saved['complete'] = False
        saved['partial_reasons'] = ['TEST: Yahoo RSS 뉴스 실패 (HTTP_429)']
        del saved['technical_analysis']
        self.assertFalse(summarize_report(saved)['complete'])
        import server
        self.assertFalse(server.report(saved)['complete'])

    def test_promotion_requires_stored_gap_record(self):
        saved = copy.deepcopy(self._complete_saved())
        saved['complete'] = False
        saved['partial_reasons'] = []
        saved['missing_items'] = []
        saved['section_status'] = {}
        saved['diagnostics'] = {}
        saved['research_v2'].pop('missing_items', None)
        saved['research_v2'].pop('section_status', None)
        saved.pop('collection_status', None)
        saved['research_v2'].pop('collection_status', None)
        self.assertFalse(summarize_report(saved)['complete'])
        import server
        self.assertFalse(server.report(saved)['complete'])

    def test_macro_status_ok_without_links_is_not_complete(self):
        self.assertFalse(macro_link_complete(
            {'macro_status': 'ok', 'macro_links': []}))
        self.assertTrue(macro_link_complete(
            {'macro_status': 'ok', 'macro_links': [{'claim': 'x'}]}))


if __name__ == '__main__':
    unittest.main()
