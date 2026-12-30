# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regression tests for collection honesty and report-quality fixes.

Covers: structured collection status reaching complete/missing_items,
folded cross-review with empty-result reasons, evidence-based conclusion
synthesis, source-nature labels next to claims, importance-ranked
synthesis evidence with exclusion reasons, differentiated confidence,
and deterministic near-duplicate removal.  Offline fixtures only.
"""
import copy
import unittest

from agents import (Finding, Report, deduplicate_texts, evidence_confidence,
                    is_similar_text, normalized, rebuild_summary,
                    validate_references)
from deep_research import run_deep_research, synthesis_evidence
from diagnostics import (build_collection_status, classify_collection_warning,
                         missing_items, summarize_report)
from research_cross_review import cross_review_diagnostic
from research_render import (conclusion_text, evidence_refs, partial_summary_lines,
                           recheck_conditions, source_nature)
from tests.test_research import FixtureModel, bundles


def source(eid, kind='financial', provider='SEC', primary=True, **extra):
    row = dict(id=eid, kind=kind, provider=provider, primary=primary,
               title=eid, content='content ' + eid, url='https://example.com/' + eid,
               observed_at=None, retrieved_at=None, symbols=[])
    row.update(extra)
    return row


class CollectionStatusTests(unittest.TestCase):
    def test_warning_classification_keeps_original_text(self):
        entry = classify_collection_warning(
            'TEST 재무 API: HTTP_429', ['TEST'], assume_collection=True)
        self.assertEqual(entry['status'], 'failed')
        self.assertEqual(entry['symbol'], 'TEST')
        self.assertEqual(entry['warning'], 'TEST 재무 API: HTTP_429')
        self.assertIsNone(classify_collection_warning(
            '수집 2회 시도 만에 자료 확보; 이전 시도는 빈 결과였습니다.',
            assume_collection=True))
        partial = classify_collection_warning(
            'TEST: DART 목록 300건 상한으로 일부 누락', ['TEST'],
            assume_collection=True)
        self.assertEqual(partial['status'], 'partial')
        self.assertEqual(partial['provider'], 'DART')

    def test_known_scope_and_refresh_provenance_does_not_block_complete(self):
        snapshot, portfolio, macro = bundles()
        notes = [
            '수기 입력 수량 기준. 공개 시세를 확보하면 평가가격과 환율을 갱신합니다.',
            'TEST: SEC 최근 submissions 범위만 조회; 공시 본문 일부·첨부 일부 발췌. 기업별 확장 태그·사업부 수치 자동 정규화 제외.',
            'TEST: DART CFS 단일 기준; 본문은 키워드 발췌, 주석·사업부 수치 완전 정규화 제외.',
            'TEST: DART OFS 단일 기준; 본문은 키워드 발췌, 주석·사업부 수치 완전 정규화 제외.',
            'TEST: 네이버 시세는 이번 조회에서 새로 수집했습니다 (캐시 아님).',
            'TEST: Yahoo 시세 대체 확보 · 네이버페이 증권',
            'TEST: Yahoo 시세 대체 확보 · 네이버페이 증권(미국)',
        ]
        for note in notes:
            with self.subTest(note=note):
                self.assertIsNone(classify_collection_warning(note, assume_collection=True))
                self.assertEqual(classify_collection_warning(note + ' 수집 실패', assume_collection=True)['status'], 'failed')
                self.assertIsNotNone(classify_collection_warning(note + ' 일부 누락', assume_collection=True))
        portfolio['warnings'] = notes
        result = run_deep_research(FixtureModel(), snapshot, portfolio, macro)
        self.assertTrue(result['complete'])
        self.assertEqual(result['collection_status']['status'], 'completed')
        self.assertTrue(all(note in result['warnings'] for note in notes))
        # Information-only wording never substitutes for actual sources.
        missing = build_collection_status({'sources': [], 'warnings': notes}, macro, symbols=['TEST'])
        self.assertNotEqual(missing['status'], 'completed')
        portfolio['warnings'] += ['TEST: 정규화 가능한 공식 재무값 없음']
        failed = run_deep_research(FixtureModel(), snapshot, portfolio, macro)
        self.assertFalse(failed['complete'])

    def test_source_nature_official_unstructured_interim_statement(self):
        table = source('E6', source_kind='official_interim_table',
                       content_scope='공식 6-K 미감사 연결 중간재무표')
        self.assertIn('공식 공시 중간재무표 수치', source_nature(table))
        self.assertNotIn('API', source_nature(table))

    def test_cash_conversion_missing_pair_is_not_nonpositive_input(self):
        undefined = 'TEST 2026-01-01 annual: 영업현금흐름/순이익(현금전환비율) 미계산 — 순손실이라 분모가 양수가 아닙니다.'
        missing = 'TEST 2026-01-01 annual: 영업현금흐름/순이익(현금전환비율) 미계산 — 같은 기간·기준의 짝 입력 당기순이익이(가) 없습니다.'
        self.assertIsNone(classify_collection_warning(undefined, assume_collection=True))
        self.assertIsNone(classify_collection_warning(undefined.replace('아닙니다.', '아니어서 비율의 부호·크기를 품질로 해석할 수 없습니다.'), assume_collection=True))
        # Paired-input absence is a disclosed blank, not a collection
        # gap (diagnostic classification redesign): informational.
        self.assertIsNone(classify_collection_warning(missing, assume_collection=True))

    def test_bundle_status_is_per_symbol_and_provider(self):
        portfolio = {'sources': [source('E1', symbols=['TEST'])],
                     'warnings': ['TEST: Yahoo chart 시세 실패 (HTTP_429)']}
        macro = {'sources': [source('E2', kind='indicator', provider='FRED',
                                     primary=None)],
                 'warnings': ['FRED_API_KEY 미설정: 정량 경제지표 수집 생략.']}
        status = build_collection_status(
            portfolio, macro, symbols=['TEST'],
            dossiers={'TEST': {'symbol': 'TEST', 'warnings': [], 'records': []}})
        self.assertEqual(status['status'], 'partial')
        by_key = {(e['scope'], e['symbol'], e['provider']): e['status']
                  for e in status['entries']}
        self.assertEqual(by_key[('portfolio', 'TEST', 'SEC')], 'success')
        self.assertEqual(by_key[('portfolio', 'TEST', 'Yahoo Finance')], 'failed')
        self.assertEqual(by_key[('macro', None, 'FRED')], 'failed')

    def test_collection_failure_clears_deep_complete(self):
        snapshot, portfolio, macro = bundles()
        portfolio['warnings'] = ['TEST 재무 API: HTTP_429']
        result = run_deep_research(FixtureModel(), snapshot, portfolio, macro)
        self.assertFalse(result['complete'])
        self.assertEqual(result['collection_status']['status'], 'partial')
        company = result['research_v2']['companies'][0]
        self.assertTrue(any(e['status'] == 'failed'
                            for e in company['collection_status']))
        items = missing_items(result)
        self.assertTrue(any(item['section'] == 'collection'
                            and item.get('symbol') == 'TEST'
                            and 'HTTP_429' in item['reason'] for item in items))
        summary = summarize_report(result)
        self.assertFalse(summary['complete'])
        self.assertEqual(summary['sections']['collection']['status'], 'partial')
        self.assertTrue(any('수집 실패' in line
                            for line in partial_summary_lines(result)))

    def test_clean_collection_stays_complete(self):
        snapshot, portfolio, macro = bundles()
        result = run_deep_research(FixtureModel(), snapshot, portfolio, macro)
        self.assertTrue(result['complete'])
        self.assertEqual(result['collection_status']['status'], 'completed')

    def test_saved_report_complete_cleared_by_collection_warning(self):
        result = {
            'complete': True, 'sources': [source('E1')],
            'warnings': ['TEST: Yahoo 수집 실패 (HTTP_429)'],
            'macro': {'status': 'ok', 'report': {'findings': [{}], 'limitations': []}},
            'synthesis': {'status': 'ok', 'report': {'findings': [{}], 'limitations': []}},
            'research_v2': {'companies': [{
                'symbol': 'TEST', 'status': 'ok', 'macro_status': 'ok',
                'insights': [{}], 'macro_links': [{}], 'coverage': [],
                'warnings': []}]},
            'technical_analysis': {'TEST': {'status': 'ok'}},
            'diagnostics': {'missing_items': []},
        }
        summary = summarize_report(result)
        self.assertFalse(summary['complete'])
        self.assertEqual(summary['sections']['collection']['status'], 'partial')
        self.assertTrue(any(item['section'] == 'collection'
                            for item in summary['missing_items']))


class ConclusionAndSourceNatureTests(unittest.TestCase):
    def company(self):
        return {
            'status': 'ok', 'macro_links': [{}], 'collection_status': [],
            'coverage': [{'label': '하방 위험', 'status': '미충족'}],
            'insights': [
                {'topic': 'growth', 'title': '매출', 'kind': 'inference',
                 'observation': '매출이 기록됐습니다.',
                 'interpretation': '현금 회수가 이어지면 매출의 질이 확인됩니다.',
                 'countercase': '회수가 지연될 수 있습니다.',
                 'monitor': '다음 보고서의 영업현금흐름을 확인합니다.',
                 'impact': 'positive', 'evidence_ids': ['E1']},
                {'topic': 'risk', 'title': '차입', 'kind': 'fact',
                 'observation': '차입이 기록됐습니다.',
                 'interpretation': '금리 부담이 커질 수 있습니다.',
                 'countercase': '현금이 충분할 수 있습니다.',
                 'monitor': '다음 공시의 차입 잔액을 확인합니다.',
                 'impact': 'negative', 'evidence_ids': ['E2']},
            ],
        }

    def test_conclusion_synthesises_judgments_not_counts(self):
        text = conclusion_text(self.company())
        self.assertIn('핵심 판단', text)
        self.assertIn('금리 부담이 커질 수 있습니다', text)
        self.assertIn('현금 회수가 이어지면', text)
        self.assertIn('가장 중요한 반대 설명', text)
        self.assertIn('다음 확인', text)
        self.assertIn('미충족 주제 1개(하방 위험)', text)
        self.assertIn('매수·매도 권고가 아닙니다', text)

    def test_source_nature_labels(self):
        self.assertIn('공식 공시·회사 발표 본문 발췌 · primary',
                      source_nature(source('E1', kind='filing_excerpt')))
        self.assertIn('접수 목록', source_nature(source('E2', kind='filing_index')))
        self.assertIn('보도·RSS 제목 요약',
                      source_nature(source('E3', kind='news', primary=None,
                                           content_scope='RSS 제목·요약; 원문 미확인')))
        self.assertIn('코드 계산(공식 발표 지표 아님) · non-primary',
                      source_nature(source('E4', kind='calculation', primary=False)))
        refs = evidence_refs(['E1'], {'E1': source('E1', kind='filing_excerpt')})
        self.assertIn(
            '[E1](#e1) (공식 공시·회사 발표 본문 발췌 · primary · 공급처 SEC)',
            refs)

    def test_recheck_conditions_deduplicate_similar(self):
        company = {'insights': [{'monitor': '다음 보고서의 영업현금흐름을 확인합니다.'},
                                {'monitor': '다음 보고서의 영업현금흐름을 확인합니다!'}],
                   'macro_links': [{'revisit_when': '다음 지표 발표를 확인합니다.'}]}
        self.assertEqual(recheck_conditions(company),
                         ['다음 보고서의 영업현금흐름을 확인합니다.',
                          '다음 지표 발표를 확인합니다.'])


class SynthesisSelectionTests(unittest.TestCase):
    def finding(self, name, ids, kind='inference', claim=None):
        return dict(subject=name, claim=claim or name, kind=kind,
                    evidence_ids=ids, counterpoint='반대 설명',
                    revisit_when='다음 공시 확인')

    def test_importance_ranking_and_exclusion_reasons(self):
        sources = [source('A'), source('B', kind='news', provider='RSS',
                                     primary=None),
                   source('M', kind='indicator', provider='FRED', primary=None)]
        weak = self.finding('weak news claim', ['B'], kind='scenario')
        strong = self.finding('strong official claim', ['A'], kind='fact')
        payload = synthesis_evidence(
            [weak, strong], [self.finding('macro', ['M'])], sources,
            {'profile': 'ollama', 'link_char_budget': 100000})
        # Both fit, but the official fact is ranked first.
        self.assertEqual([f['subject'] for f in payload['portfolio_agent']['findings']],
                         ['strong official claim', 'weak news claim'])
        audit = {(e['side'], e['subject']): e for e in payload['selection_audit']}
        self.assertTrue(audit[('portfolio', 'strong official claim')]['selected'])
        self.assertGreater(audit[('portfolio', 'strong official claim')]['score'],
                           audit[('portfolio', 'weak news claim')]['score'])

    def test_excluded_candidates_record_reason(self):
        sources = [source('A'), source('M', kind='indicator', provider='FRED',
                                     primary=None)]
        payload = synthesis_evidence(
            [self.finding('kept', ['A']), self.finding('missing', ['ZZZ']),
             self.finding('kept', ['A'])],
            [self.finding('macro', ['M'])], sources,
            {'profile': 'ollama', 'link_char_budget': 100000})
        reasons = [e.get('exclusion_reason') for e in payload['selection_audit']
                   if not e['selected']]
        self.assertTrue(any('확인되지 않음' in (r or '') for r in reasons))
        self.assertTrue(any('유사한 중복' in (r or '') for r in reasons))

    def test_shared_only_pair_records_reason(self):
        sources = [source('S')]
        payload = synthesis_evidence(
            [self.finding('issuer', ['S'])], [self.finding('macro', ['S'])],
            sources, {'profile': 'openai'})
        self.assertEqual(payload['sources'], [])
        self.assertTrue(all('공유 출처' in (e.get('exclusion_reason') or '')
                            for e in payload['selection_audit']))


class CrossReviewDiagnosticTests(unittest.TestCase):
    def test_empty_reasons_recorded(self):
        company = {'symbol': 'TEST', 'status': 'ok', 'macro_status': 'ok',
                   'insights': [], 'macro_links': [], 'source_ids': []}
        macro = {'status': 'ok', 'report': {'findings': []}}
        diagnostic = cross_review_diagnostic(
            company, macro, {'portfolio': ['E1'], 'macro': ['E2']}, {})
        self.assertEqual(diagnostic['status'], 'empty')
        self.assertEqual(diagnostic['rejected'][0]['reason_code'], 'no_macro_links')
        self.assertTrue(diagnostic['empty_reasons'])

        diagnostic = cross_review_diagnostic(company, macro, {}, {})
        self.assertEqual(diagnostic['rejected'][0]['reason_code'],
                         'source_groups_missing')

    def test_deep_run_stores_diagnostic_and_audit(self):
        snapshot, portfolio, macro = bundles()
        result = run_deep_research(FixtureModel(), snapshot, portfolio, macro)
        company = result['research_v2']['companies'][0]
        self.assertIn(company['cross_review_diagnostic']['status'], ('ok', 'empty'))
        self.assertTrue(company['synthesis_selection_audit'])


class ConfidenceTests(unittest.TestCase):
    def test_confidence_differentiated_by_evidence(self):
        news = [source('E1', kind='news', primary=None,
                       content_scope='RSS 제목·요약; 원문 미확인')]
        official = [source('E2', kind='filing_excerpt')]
        indicator = [source('E3', kind='indicator', provider='FRED', primary=None)]
        self.assertEqual(evidence_confidence('fact', news)[0], 'low')
        self.assertEqual(evidence_confidence('inference', official)[0], 'medium')
        self.assertEqual(evidence_confidence('scenario', official)[0], 'low')
        self.assertEqual(
            evidence_confidence('scenario', official + indicator)[0], 'medium')
        self.assertEqual(evidence_confidence(
            'fact', official + [source('E4', provider='DART')])[0], 'high')
        # A lower model rating is never raised.
        self.assertEqual(evidence_confidence('fact', official, 'low')[0], 'low')


class DeduplicationTests(unittest.TestCase):
    def test_normalization(self):
        self.assertEqual(normalized('매출 1,234.00 USD!'), normalized('매출 1234 usd'))

    def test_similar_but_different_facts_kept(self):
        self.assertTrue(is_similar_text(
            '매출이 전년 대비 증가했습니다.', '매출이 전년 대비 증가했습니다!'))
        self.assertFalse(is_similar_text(
            '매출이 전년 대비 증가했습니다.', '매출이 전년 대비 감소했습니다.'))
        self.assertFalse(is_similar_text(
            '매출은 100 USD입니다.', '매출은 200 USD입니다.'))
        self.assertEqual(deduplicate_texts(
            ['다음 공시를 확인합니다.', '다음 공시를 확인합니다!',
             '다음 지표를 확인합니다.']),
            ['다음 공시를 확인합니다.', '다음 지표를 확인합니다.'])

    def test_validate_references_drops_near_duplicates(self):
        src = source('E1')
        def finding(claim):
            return Finding(subject='TEST 매출', claim=claim, kind='fact',
                           evidence_ids=['E1'], confidence='medium',
                           counterpoint='반대', revisit_when='확인')
        report = Report(summary='', findings=[
            finding('매출이 전년 대비 증가했습니다.'),
            finding('매출이 전년 대비 증가했습니다!'),
            finding('매출이 전년 대비 감소했습니다.')],
            conflicts=[], watchlist=[], limitations=[])
        kept = validate_references(report, [src])
        self.assertEqual(len(kept.findings), 2)
        self.assertTrue(any('유사한 문장' in note for note in kept.limitations))

    def test_summary_synthesis_keeps_countercase(self):
        report = Report(summary='draft must not survive', findings=[
            Finding(subject='TEST · 매출', claim='관측: 매출 기록\n해석: 현금 회수를 확인해야 합니다.',
                    kind='inference', evidence_ids=['E1'], confidence='medium',
                    counterpoint='회수가 지연될 수 있습니다.',
                    revisit_when='다음 공시 확인')],
            conflicts=[], watchlist=[], limitations=[])
        rebuild_summary(report)
        self.assertNotIn('draft must not survive', report.summary)
        self.assertIn('현금 회수를 확인해야 합니다', report.summary)
        self.assertIn('반대 설명: 회수가 지연될 수 있습니다', report.summary)
        self.assertIn('신뢰도 medium', report.summary)


if __name__ == '__main__':
    unittest.main()
