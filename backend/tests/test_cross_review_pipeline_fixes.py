# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regression tests for the cross-review pipeline findings.

Covers: repair of saved selection audit/diagnostic, opposite-fact
deduplication, collection-failure bypasses, informational warnings
not forcing partial, confidence/source-nature honesty, conclusion
ranking, cross-review reason attribution, and synthesis selection
balance.  Offline fixtures only.
"""
import copy
import unittest

from agents import (Finding, Report, deduplicate_texts, evidence_confidence,
                    is_similar_text, normalized, rebuild_summary,
                    source_strength)
from deep_research import _finding_importance, synthesis_evidence
from diagnostics import (build_collection_status, classify_collection_warning,
                         collection_status_for_result)
from research_cross_review import cross_review_diagnostic
from research_render import (conclusion_text, evidence_refs,
                             partial_summary_lines, source_nature)
from research_runtime import build_section_status


def source(eid, kind='financial', provider='SEC', primary=True, **extra):
    row = dict(id=eid, kind=kind, provider=provider, primary=primary,
               title=eid, content='content ' + eid,
               url='https://example.com/' + eid, observed_at=None,
               retrieved_at=None, symbols=[])
    row.update(extra)
    return row


class RepairLinkFieldsTests(unittest.TestCase):
    def test_selection_audit_and_diagnostic_refreshed(self):
        from repair_saved_links import LINK_FIELDS, repair_result
        from tests import test_remaining_fixes as fixtures
        self.assertIn('synthesis_selection_audit', LINK_FIELDS)
        self.assertIn('cross_review_diagnostic', LINK_FIELDS)
        fixture = fixtures.SavedReportScopeTests()
        fixture.setUp()
        company = fixture.previous['research_v2']['companies'][0]
        company['synthesis_selection_audit'] = [
            {'side': 'portfolio', 'index': 0, 'subject': 'stale',
             'selected': False, 'score': 1, 'reasons': []}]
        company['cross_review_diagnostic'] = {
            'status': 'empty', 'comparison_count': 0, 'checked_links': 0,
            'rejected': [{'link_index': None, 'reason_code': 'stale',
                          'reason': 'stale'}],
            'empty_reasons': ['stale']}
        fixed = repair_result(fixture.previous, fixture.model)
        updated = fixed['research_v2']['companies'][0]
        self.assertNotEqual(updated['synthesis_selection_audit'],
                            company['synthesis_selection_audit'])
        self.assertTrue(updated['synthesis_selection_audit'])
        self.assertNotIn('stale',
                         updated['cross_review_diagnostic']['empty_reasons'])
        self.assertEqual(
            updated['cross_review_diagnostic']['checked_links'],
            len(updated['macro_links']))


class OppositeFactDedupTests(unittest.TestCase):
    def test_sign_preserved(self):
        self.assertNotEqual(normalized('수익률 -5%'), normalized('수익률 5%'))
        self.assertFalse(is_similar_text(
            '분기 수익률은 -5%였습니다.', '분기 수익률은 5%였습니다.'))
        self.assertFalse(is_similar_text(
            '분기 수익률은 −5%였습니다.', '분기 수익률은 5%였습니다.'))

    def test_opposite_direction_and_degree_kept(self):
        pairs = [
            ('영업이익이 흑자였습니다.', '영업이익이 적자였습니다.'),
            ('실적이 시장 예상을 상회했습니다.', '실적이 시장 예상을 하회했습니다.'),
            ('마진이 전년보다 높습니다.', '마진이 전년보다 낮습니다.'),
            ('마진이 크게 개선됐습니다.', '마진이 소폭 개선됐습니다.'),
            ('현금흐름이 순이익을 웃돌았습니다.', '현금흐름이 순이익을 밑돌았습니다.'),
        ]
        for left, right in pairs:
            self.assertFalse(is_similar_text(left, right), (left, right))
            self.assertEqual(len(deduplicate_texts([left, right])), 2)
        self.assertTrue(is_similar_text(
            '영업이익이 흑자였습니다.', '영업이익이 흑자였습니다!'))

    def test_opposite_comparison_conditions_are_not_duplicates(self):
        left = '다음 보고서에서 영업현금흐름 > 0 여부를 확인합니다.'
        right = '다음 보고서에서 영업현금흐름 < 0 여부를 확인합니다.'
        self.assertNotEqual(normalized(left), normalized(right))
        self.assertFalse(is_similar_text(left, right))
        self.assertEqual(len(deduplicate_texts([left, right])), 2)
        self.assertEqual(
            len(deduplicate_texts([
                '부채비율 ≥ 100%이면 확인합니다.',
                '부채비율 ≤ 100%이면 확인합니다.',
            ])), 2)
        # ASCII spellings are the same operators, and "≥" differs
        # from a bare ">" condition.
        self.assertEqual(normalized('부채비율 >= 100%'),
                         normalized('부채비율 ≥ 100%'))
        self.assertFalse(is_similar_text(
            '부채비율 ≥ 100%이면 확인합니다.',
            '부채비율 > 100%이면 확인합니다.'))
        # The same condition with different spacing still dedupes.
        self.assertTrue(is_similar_text(
            '영업현금흐름>0 여부를 확인합니다.',
            '영업현금흐름 > 0 여부를 확인합니다!'))


INFO_WARNINGS = [
    'TEST: 상장 전 등록신고서(S-1) 재무 3건을 포함했습니다. 상장 후 정기보고서가 아니므로 확인해야 합니다.',
    'TEST 2026-01-01 annual: 영업현금흐름/순이익(현금전환비율) 미계산 — 순손실이라 분모가 양수가 아닙니다.',
    'TEST: 시세 캐시 사용 (약 30초 전 수집, TTL 300초); 신선도는 관측 시각 기준입니다.',
    'TEST: ETF/펀드 경로; 기업 재무비율 미적용. 공식 상품문서 수집 시도.',
]


class CollectionClassificationTests(unittest.TestCase):
    def test_informational_warnings_do_not_block_complete(self):
        for warning in INFO_WARNINGS:
            self.assertIsNone(classify_collection_warning(
                warning, ['TEST'], assume_collection=True), warning)
        portfolio = {'sources': [source('E1', symbols=['TEST'])],
                     'warnings': list(INFO_WARNINGS)}
        macro = {'sources': [source('E2', kind='indicator',
                                     provider='FRED', primary=None)],
                 'warnings': []}
        status = build_collection_status(
            portfolio, macro, symbols=['TEST'],
            dossiers={'TEST': {'symbol': 'TEST', 'warnings': [],
                               'records': []}})
        self.assertEqual(status['status'], 'completed')
        # Runtime gap judgement agrees: no partial reasons from these.
        result = {'macro': {'status': 'ok', 'report': {'findings': [{}]}},
                  'synthesis': {'status': 'ok', 'report': {'findings': [{}]}},
                  'portfolio': {'status': 'ok', 'report': {'findings': [{}]}}}
        sections = build_section_status(result, portfolio, macro)['sections']
        self.assertEqual(sections['collection_portfolio']['status'],
                         'completed')

    def test_real_failures_stale_and_expired_cache_stay_partial(self):
        for warning in (
                'TEST: Yahoo 수집 실패 (HTTP_429)',
                'FRED DGS10: 최신 관측이 신선도 기준을 초과한 stale 자료입니다.',
                'SEC: 라이브 조회 실패로 만료 캐시 사용 (약 30시간 전 수집, TTL 만료).'):
            entry = classify_collection_warning(
                warning, ['TEST'], assume_collection=True)
            self.assertIsNotNone(entry, warning)
            self.assertIn(entry['status'], ('partial', 'failed'))

    def test_failure_marker_beats_informational_marker(self):
        entry = classify_collection_warning(
            'TEST: 시세 캐시 사용 중 조회 실패가 발생했습니다.', ['TEST'],
            assume_collection=True)
        self.assertEqual(entry['status'], 'failed')
        entry = classify_collection_warning(
            'TEST: ETF/펀드 경로; 기업 재무비율 미적용. 상품 공식문서 URL을 설정하세요.',
            ['TEST'], assume_collection=True)
        self.assertEqual(entry['status'], 'failed')

    def test_unmarked_failure_phrasings_recognised(self):
        for warning in ('TEST: 서버가 응답 거부했습니다.',
                        'TEST: 연결 시간 초과로 자료를 받지 못했습니다.',
                        'TEST: 접근이 차단됐습니다 (HTTP_403).'):
            entry = classify_collection_warning(warning, ['TEST'])
            self.assertIsNotNone(entry, warning)
            self.assertEqual(entry['status'], 'failed')

    def test_stored_completed_merged_with_warning_derivation(self):
        result = {
            'complete': True, 'sources': [source('E1')],
            'collection_status': {
                'status': 'completed',
                'entries': [{'scope': 'portfolio', 'symbol': 'TEST',
                             'provider': 'SEC', 'status': 'success',
                             'reason': '자료 확보', 'warning': None,
                             'sources': 1}],
                'summary': {'success': 1, 'partial': 0, 'failed': 0},
                'sources': 1},
            'warnings': ['TEST: Yahoo 수집 실패 (HTTP_429)'],
            'research_v2': {'companies': [{
                'symbol': 'TEST', 'status': 'ok', 'macro_status': 'ok',
                'insights': [{}], 'macro_links': [{}], 'coverage': [],
                'warnings': []}]},
        }
        status = collection_status_for_result(result)
        self.assertEqual(status['status'], 'partial')
        lines = partial_summary_lines(result)
        self.assertTrue(any('부분 완료' in line for line in lines))
        self.assertTrue(any('HTTP_429' in line for line in lines))

    def test_old_report_warnings_derived_in_partial_summary(self):
        result = {'complete': True, 'sources': [source('E1')],
                  'warnings': ['TEST: 서버 응답 거부'],
                  'research_v2': {'companies': []}}
        lines = partial_summary_lines(result)
        self.assertTrue(any('부분 완료' in line for line in lines))
        # A stored entry without a status key must not crash rendering.
        result['collection_status'] = {'status': 'partial', 'entries': [
            {'scope': 'portfolio', 'symbol': 'TEST', 'provider': 'SEC',
             'reason': '상태 키 없음'}]}
        self.assertTrue(partial_summary_lines(result))


class ConfidenceAndSourceNatureTests(unittest.TestCase):
    def test_indicator_strength_requires_primary(self):
        self.assertEqual(source_strength(
            source('E1', kind='indicator', provider='FRED',
                   primary=None))[0], 3)
        self.assertEqual(source_strength(
            source('E1', kind='indicator', provider='FRED',
                   primary=True))[0], 4)

    def test_user_supplied_url_not_promoted_to_official(self):
        user_doc = source('E1', kind='filing_excerpt',
                          provider='사용자 지정 공식문서', primary=True)
        self.assertLess(source_strength(user_doc)[0], 4)
        self.assertIn('사용자 지정 URL 발췌', source_nature(user_doc))
        self.assertNotIn('공식 공시·회사 발표 본문 발췌',
                         source_nature(user_doc))
        self.assertEqual(evidence_confidence('fact', [user_doc])[0], 'low')

    def test_provider_normalisation_for_high(self):
        sec = source('E1', provider='SEC')
        edgar = source('E2', provider='SEC EDGAR')
        self.assertEqual(evidence_confidence('fact', [sec, edgar])[0],
                         'medium')
        dart = source('E3', provider='DART')
        self.assertEqual(evidence_confidence('fact', [sec, dart])[0],
                         'high')

    def test_scenario_medium_requires_corroboration(self):
        official = [source('E1', kind='filing_excerpt')]
        news = [source('E2', kind='news', provider='RSS', primary=None,
                       content_scope='RSS 제목·요약; 원문 미확인')]
        same_provider = [source('E3', kind='filing_excerpt',
                                provider='SEC EDGAR')]
        indicator = [source('E4', kind='indicator', provider='FRED',
                            primary=None)]
        self.assertEqual(
            evidence_confidence('scenario', official + news)[0], 'low')
        self.assertEqual(
            evidence_confidence('scenario', official + same_provider)[0],
            'low')
        self.assertEqual(
            evidence_confidence('scenario', official + indicator)[0],
            'medium')

    def test_source_nature_scope_and_unknown_citation(self):
        title_only = source('E1', kind='filing_excerpt',
                            content_scope='제목·요약만 제공; 원문 미확인')
        self.assertIn('제목 요약', source_nature(title_only))
        self.assertNotIn('본문 발췌', source_nature(title_only))
        self.assertIn('공급처 SEC', source_nature(source('E2')))
        refs = evidence_refs(['ZZZ'], {})
        self.assertIn('출처 성격 미확인', refs)


class ConclusionTests(unittest.TestCase):
    def company(self):
        return {
            'status': 'ok', 'macro_status': 'ok', 'macro_links': [{}],
            'collection_status': [], 'coverage': [],
            'insights': [
                {'topic': 'risk', 'title': '약한 하방', 'kind': 'fact',
                 'observation': '관측', 'interpretation': '약한 근거의 하방 해석입니다.',
                 'countercase': '반대', 'monitor': '확인',
                 'impact': 'negative', 'evidence_ids': ['N1']},
                {'topic': 'growth', 'title': '강한 사실', 'kind': 'fact',
                 'observation': '관측', 'interpretation': '공식 자료로 뒷받침되는 해석입니다.',
                 'countercase': '반대', 'monitor': '확인',
                 'impact': 'positive', 'evidence_ids': ['O1', 'O2']},
            ],
        }

    def test_ranking_uses_confidence_and_strength(self):
        sources = {
            'N1': source('N1', kind='news', provider='RSS', primary=None,
                         content_scope='RSS 제목·요약; 원문 미확인'),
            'O1': source('O1', kind='filing_excerpt'),
            'O2': source('O2', provider='DART'),
        }
        text = conclusion_text(self.company(), sources)
        self.assertLess(text.index('공식 자료로 뒷받침되는 해석'),
                        text.index('약한 근거의 하방 해석'))
        self.assertIn('신뢰도 high', text)

    def test_macro_collection_failure_reflected(self):
        company = self.company()
        collection = {'entries': [{'scope': 'macro', 'status': 'failed',
                                   'reason': 'FRED 수집 실패'}]}
        text = conclusion_text(company, {}, macro={'status': 'ok'},
                               collection=collection)
        self.assertIn('거시 자료 수집이 부분 완료·실패', text)
        text = conclusion_text(company, {}, macro={'status': 'failed'})
        self.assertIn('독립 거시 분석이 완료되지 않아', text)

    def test_truncation_at_sentence_boundary(self):
        from research_render import _first_sentence
        text = '첫 문장입니다. ' + '가' * 300
        self.assertEqual(_first_sentence(text), '첫 문장입니다.')
        long_sentence = ' '.join(['단어'] * 100) + '입니다.'
        truncated = _first_sentence(long_sentence)
        self.assertLessEqual(len(truncated), 221)
        self.assertTrue(truncated.endswith('…'))
        self.assertNotIn('단…', truncated)

    def test_rebuild_summary_topic_diversity_key(self):
        def finding(title, confidence):
            return Finding(subject='TEST · ' + title,
                           claim='관측: 기록\n해석: ' + title + ' 해석입니다.',
                           kind='fact', evidence_ids=['E1'],
                           confidence=confidence, counterpoint='반대 설명',
                           revisit_when='다음 공시 확인')
        report = Report(summary='', findings=[
            finding('매출', 'high'), finding('매출', 'medium'),
            finding('현금흐름', 'low'), finding('차입', 'low')],
            conflicts=[], watchlist=[], limitations=[])
        rebuild_summary(report)
        self.assertIn('현금흐름 해석', report.summary)
        self.assertIn('차입 해석', report.summary)


class CrossReviewReasonTests(unittest.TestCase):
    def test_stage_attribution(self):
        macro_ok = {'status': 'ok', 'report': {'findings': []}}
        base = {'symbol': 'TEST', 'status': 'ok', 'macro_status': 'ok',
                'insights': [{}], 'macro_links': [{}], 'source_ids': []}
        groups = {'portfolio': ['E1'], 'macro': ['E2']}
        for patch, code in (
                ({'status': 'failed'}, 'issuer_stage_not_ok'),
                ({'macro_status': 'failed'}, 'macro_link_stage_not_ok')):
            company = {**base, **patch}
            diagnostic = cross_review_diagnostic(company, macro_ok, groups, {})
            self.assertEqual(diagnostic['rejected'][0]['reason_code'], code)
        diagnostic = cross_review_diagnostic(
            base, {'status': 'failed', 'report': {'findings': []}},
            groups, {})
        self.assertEqual(diagnostic['rejected'][0]['reason_code'],
                         'macro_stage_not_ok')


class RenderIntegrationTests(unittest.TestCase):
    def test_insight_confidence_and_empty_cross_review_reason(self):
        from deep_research import run_deep_research
        from research_render import render_deep_report
        from tests.test_research import FixtureModel, bundles
        snapshot, portfolio, macro = bundles()
        result = run_deep_research(FixtureModel(), snapshot, portfolio,
                                   macro)
        text = render_deep_report(result, snapshot)
        self.assertIn('분석 신뢰도(근거 강도 기준)', text)
        # Insight only (no macro link) still owes the empty reason.
        company = result['research_v2']['companies'][0]
        company['macro_links'] = []
        company['macro_status'] = 'failed'
        text = render_deep_report(result, snapshot)
        self.assertIn('교차 검토 빈 결과 이유', text)
        self.assertIn('기업·거시 연결이 검토를 통과하지 못해', text)


class SynthesisSelectionBalanceTests(unittest.TestCase):
    def finding(self, claim):
        return dict(subject='주제', claim=claim, kind='inference',
                    evidence_ids=['A'], counterpoint='반대',
                    revisit_when='확인')

    def test_impact_bonus_balanced_and_macro_symmetric(self):
        cited = [source('A')]
        negative = _finding_importance(
            self.finding('관측\n조건부 영향: negative'), cited, 100)[0]
        positive = _finding_importance(
            self.finding('관측\n조건부 영향: positive'), cited, 100)[0]
        macro = _finding_importance(
            self.finding('금리 상승이 부담을 키울 수 있다'), cited, 100)[0]
        uncertain = _finding_importance(
            self.finding('관측\n조건부 영향: uncertain'), cited, 100)[0]
        self.assertEqual(negative, positive)
        self.assertEqual(macro, positive)
        self.assertLess(uncertain, positive)

    def test_duplicate_exclusion_reason_before_limit(self):
        sources = [source('A'), source('M', kind='indicator',
                                     provider='FRED', primary=None)]
        def finding(name):
            return dict(subject=name, claim='같은 주장입니다', kind='fact',
                        evidence_ids=['A'], counterpoint='반대',
                        revisit_when='확인')
        payload = synthesis_evidence(
            [finding('one'), finding('two'), finding('three')],
            [dict(subject='macro', claim='거시', kind='inference',
                  evidence_ids=['M'], counterpoint='반대',
                  revisit_when='확인')],
            sources, {'profile': 'ollama', 'link_char_budget': 100000})
        reasons = [e.get('exclusion_reason')
                   for e in payload['selection_audit'] if not e['selected']]
        self.assertTrue(reasons)
        self.assertTrue(all('유사한 중복' in reason for reason in reasons))


if __name__ == '__main__':
    unittest.main()
