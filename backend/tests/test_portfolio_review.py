"""Portfolio-weighted coverage, valuation guards and the saved report contract."""
from copy import deepcopy
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app import save_report
from deep_research import run_deep_research
from portfolio_review import portfolio_review
from portfolio_scenarios import calculate_scenarios
from research_render import partial_summary_lines, portfolio_review_lines, technical_summary
from server import report
from technical_analysis import analyze_technical
from tests.test_portfolio_scenarios import REPORT_AT, SETTINGS, snapshot, synthetic_history, daily_history, month_ends
from tests.test_research import FixtureModel, bundles


class PortfolioReviewTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = snapshot(('TEST', 'USD', 600, 1), ('005930', 'KRW', 400, 1))
        self.result = {
            'created_at': REPORT_AT, 'sources': [{'id':'E1'}],
            'technical_analysis': {'005930': {'status': 'ok'}},
            'research_v2': {'companies': [{
                'symbol': 'TEST', 'status': 'ok', 'macro_status': 'failed', 'macro_links': [],
                'coverage': [{'label': '성장', 'status': '미충족'}, {'label': '성장', 'status': '미충족'}],
                'insights': [
                    {'topic': 'growth', 'monitor': '성장 점검', 'evidence_ids': ['E1']},
                    {'topic': 'risk', 'monitor': '근거 없음', 'evidence_ids': ['Eunknown']},
                    {'topic': 'risk', 'monitor': '위험 | 점검', 'evidence_ids': ['E1']},
                ]
            }]}
        }

    def test_concentration_and_conditional_fx_use_every_position(self):
        summary = portfolio_review(self.result, self.snapshot)
        self.assertAlmostEqual(summary['hhi'], .52)
        self.assertAlmostEqual(summary['effective_holdings'], 1/.52)
        self.assertEqual(summary['usd_pct'], 60)
        self.assertEqual(summary['coverage_pct'], dict(issuer=60, macro_link=0, both=0, technical=40))
        self.assertEqual(summary['topic_gaps'], [dict(label='성장', gap_pct=60, eligible_pct=60)])
        self.assertEqual([r['portfolio_pct'] for r in summary['usd_shocks']], [-3, 3, -8.7, -3.3])
        self.assertEqual([r['isolated_loss_pct'] for r in summary['holdings']], [-6, -4])
        rendered = '\n'.join(portfolio_review_lines(summary))
        self.assertIn(r'위험 \| 점검 [E1](#e1)', rendered)
        self.assertNotIn('Eunknown', rendered)
        self.assertIn('005930', rendered)
        self.assertIn('유효기간 미확인', rendered)

    def test_nonpositive_inconsistent_future_and_subset_inputs_are_withheld(self):
        for patch in [{'quantity':'0'}, {'price':'0'}, {'weight_pct':59}, {'currency':'KRW'},
                      {'value_krw':'NaN'}, {'price_at':'2035-01-01T00:00:00Z'}, {'symbol':'005930'}]:
            with self.subTest(patch=patch):
                s = deepcopy(self.snapshot)
                s['positions'][0].update(patch)
                self.assertEqual(portfolio_review(self.result, s)['status'], 'unavailable')
        for patch in [{'calculated_equity_value_krw':'1001'}, {'fx':{'midRate':'0'}},
                      {'fx':{'midRate':'1000', 'validFrom':'2035-01-01T00:00:00Z'}},
                      {'valuation_at':'invalid'}, {'positions':self.snapshot['positions'][:1]}]:
            with self.subTest(patch=patch):
                self.assertEqual(portfolio_review(self.result, {**self.snapshot, **patch})['status'], 'unavailable')
        self.result['research_v2']['replay'] = {'full_portfolio':False}
        self.assertEqual(portfolio_review(self.result, self.snapshot)['status'], 'unavailable')

    def test_krw_only_no_fx_and_concentration_is_distinct_from_portfolio_total(self):
        valued = snapshot(*[(str(i), 'KRW', 100, 1) for i in range(4)], total=500)
        summary = portfolio_review(self.result, valued)
        self.assertEqual(summary['usd_shocks'], [])
        self.assertEqual(summary['top_three_pct'], 75)
        self.assertEqual(summary['effective_holdings'], 4)
        self.assertIn('별도 총자산', str(summary['notes']))

    def test_grouped_missing_topics_keep_symbols_and_technical_warnings(self):
        text = '\n'.join(partial_summary_lines({'missing_items':[
            {'section':'coverage','symbol':'TEST','reason':'미충족 주제: 성장'},
            {'section':'coverage','symbol':'TEST','reason':'미충족 주제: 이익'}]}))
        self.assertIn('TEST · 성장, 이익', text)
        self.assertIn('2건 · 1종목', text)
        text = '\n'.join(technical_summary({'technical_analysis':{
            'TEST':analyze_technical('TEST', list(range(1, 101)))}}))
        self.assertIn('거래량 자료가 없어', text)
        self.assertIn('히스토그램', text)

    def test_partial_headline_preserves_details_and_distinguishes_coverage(self):
        reasons = ['ALPHA: Yahoo 수집 실패 (HTTP_429)',
                   'BETA: Yahoo 수집 실패 (HTTP_429)']
        text = '\n'.join(partial_summary_lines({
            'complete': True, 'partial_reasons': reasons + reasons,
            'sources': [{'id': 'E1'}],
            'missing_items': [{'section':'coverage','symbol':'ALPHA','reason':'미충족 주제: 수익성'}]}))
        self.assertIn('분석 단계: 부분 완료', text)
        self.assertIn('부분 완료 사유 2건', text)
        self.assertIn('미충족 검토 주제 1건 · 1종목', text)
        self.assertEqual(text.count(reasons[0]), 1)
        self.assertEqual(text.count(reasons[1]), 1)
        self.assertLess(text.index('<details><summary>부분 완료 사유 원문 전체 보기'),
                        text.index(reasons[0]))
        review = '\n'.join(portfolio_review_lines(portfolio_review(self.result, self.snapshot)))
        self.assertIn('논점 하나라도 통과한 종목의 비중은 주제 전체 검토율이 아닙니다', review)
        self.assertIn('수익률 시나리오 커버리지와 별개', review)
        self.assertIn('갱신 실패 시 현재 평가 비중이 아닙니다', review)

    def test_interim_final_markdown_json_and_server_use_same_review(self):
        _, portfolio, macro = bundles()
        result = run_deep_research(FixtureModel(), self.snapshot, portfolio, macro)
        result.update(preliminary=True, complete=False)
        with TemporaryDirectory() as output:
            path = save_report(result, self.snapshot, Path(output))
            self.assertEqual(result['research_v2']['portfolio_review']['coverage_pct']['technical'], 0)
            result.update(preliminary=False, technical_analysis={'TEST':analyze_technical('TEST', [10] * 100)})
            result['portfolio_scenarios'] = calculate_scenarios(self.snapshot, {
                'TEST':daily_history(month_ends(1), [100, 90], currency='USD', ticker='TEST'),
                '005930':synthetic_history(1, 1.05)},
                daily_history(month_ends(1), [1000, 950], fx=True, ticker='KRW=X'), REPORT_AT, SETTINGS)
            save_report(result, self.snapshot, Path(output), existing_path=path)
            saved = json.loads(path.with_suffix('.json').read_text())
            summary = saved['research_v2']['portfolio_review']
            self.assertEqual(summary, report(saved)['research_v2']['portfolio_review'])
            self.assertEqual(summary['coverage_pct']['technical'], 60)
            self.assertFalse({'quantity','price','value_krw','average_price'} & summary['holdings'][0].keys())
            text = path.read_text()
            anchors = re.findall(r'<a id="([^"]+)"></a>', text)
            self.assertEqual(len(anchors), len(set(anchors)))
            self.assertEqual(set(anchors), {source['id'].lower() for source in saved['sources']})
            self.assertTrue(set(re.findall(r'\]\(#([^)]*)\)', text)) <= set(anchors))
            self.assertIn('보고서 평가액(현금 제외·참고):', text)
            self.assertIn('평가 계산 시각:', text)
            self.assertIn('기술 지표 산출 60.00%', text)
            self.assertIn('| -10% | -5% | -8.70% |', text)
            self.assertIn('| 1개월 | 2024-12~2025-01 | -6.70% | — | -6.70% |', text)
            self.assertIn('| 1개월 | -4.00 | -3.00 | +0.30 |', text)
