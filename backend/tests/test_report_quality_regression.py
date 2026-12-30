"""Synthetic regressions for report quality rejections; no account data."""
import json
import unittest
from evidence_grounding import numeric_issues, indicator_issues, interpretation_issues, observation_choices

class DateAndCalculationTests(unittest.TestCase):
    def setUp(self):
        self.rate = {'kind': 'indicator', 'title': '미국 10년물 국채금리',
                     'content': json.dumps({'series_id':'DGS10', 'units':'Percent',
                       'frequency':'Daily', 'observations':[
                         {'date':'2025-12-28','value':'4.32'},
                         {'date':'2025-12-24','value':'4.31'},
                         {'date':'2025-12-23','value':'4.30'}]})}

    def test_abbreviated_dates_and_lists(self):
        for claim in ('12월 28일 금리 4.32%', '12월 28일과 24일 관측',
                      '2025년 12월 28일과 24일 관측', '12월 28일, 24일 및 23일 관측'):
            with self.subTest(claim=claim):
                self.assertEqual(numeric_issues(claim, [self.rate]), [])
        self.assertFalse(indicator_issues('12월 28일 금리 4.32%', [self.rate]))
        self.assertTrue(indicator_issues('12월 28일 금리 4.30%', [self.rate]))

    def test_abbreviated_dates_do_not_authorize_other_numbers(self):
        for claim in ('12월 25일 관측', '12월 28일과 25일 관측',
                      '12월 28일 금리 28%', '12월 28일 24 USD',
                      '12월 28일 24일간 상승', '2025년 11월 28일 금리 4.32%'):
            with self.subTest(claim=claim):
                self.assertTrue(numeric_issues(claim, [self.rate]))

    def test_fcf_proxy_label_does_not_inherit_nested_input_account(self):
        source = {'id':'calc','kind':'calculation','title':'FCF 참고치',
                  'content':json.dumps({'name':'fcf_ppe_proxy','label':'FCF 참고치(영업CF-유형자산취득)',
                        'start':'2025-01-01','end':'2025-09-30','basis':'ytd','scope':'CFS',
                        'unit':'USD','value':'-40','inputs':[{'metric':'operating_cashflow','value':'100'},
                                                           {'metric':'ppe_purchases','value':'140'}]})}
        observed = observation_choices([source])[0]['text']
        self.assertEqual(interpretation_issues(observed, [source]), [])
        self.assertTrue(interpretation_issues('유형자산 취득 -40 USD', [source]))
        self.assertTrue(interpretation_issues('FCF 참고치(영업CF-유형자산취득) 140 USD', [source]))


class SourceCoverageTests(unittest.TestCase):
    def test_filing_sampling_prioritizes_distinct_substantive_topics(self):
        from deep_research import source_budget
        from common import evidence
        def excerpt(i, topic):
            return evidence('SEC', f'ACME 8-K · {topic} · 문자 {i}', f'https://example.test/{i}',
                            'official excerpt', '2025-12-01T00:00:00+00:00',
                            kind='filing_excerpt', symbols=['ACME'], primary=True)
        rows = [excerpt(1, 'context'), excerpt(2, 'context'), excerpt(3, 'risk'),
                excerpt(4, 'risk'), excerpt(5, 'capital'), excerpt(6, 'business')]
        found, budget = source_budget(rows, 3, 20000, profile='openai')
        self.assertEqual({s['title'].split(' · ')[1] for s in found}, {'risk','capital','business'})
        self.assertEqual(budget['omitted'], 3)

    def test_coverage_distinguishes_model_gap_from_missing_records(self):
        from deep_research import coverage
        rows = coverage({'records':[{'metric':'revenue'}]}, [])
        self.assertIn('확보했으나', next(r['reason'] for r in rows if r['topic']=='growth'))
        self.assertEqual(next(r['status'] for r in rows if r['topic']=='cashflow'), '자료 부족')

class BoundedSynthesisRecoveryTests(unittest.TestCase):
    def test_rejected_date_trend_gets_one_checked_rewrite(self):
        import copy
        from unittest.mock import Mock
        from agents import Model, EvidenceReview, safe_analyze
        from test_remaining_fixes import FIXTURE, item, report, correct_decision
        payload = copy.deepcopy(FIXTURE['rk_payload'])
        payload.update(compact_contract=True, asset_type='company')
        model = Model.__new__(Model)
        model.backend = 'openai'
        model.telemetry = []
        bad = item()
        bad['claim'] += '\n3개월 상승 추세'
        good = item()
        model.analyze = Mock(side_effect=[report([bad]), report([good])])
        model.review = Mock(side_effect=lambda role, req: EvidenceReview(
            decisions=[correct_decision(i, req['sources']) for i in req['items']]))
        generated = safe_analyze(model, 'synthesis', payload)
        self.assertEqual(generated['status'], 'ok')
        self.assertEqual(model.analyze.call_count, 2)
        self.assertTrue(model.analyze.call_args.args[1]['_selective_link_repair'])
        self.assertEqual(model.review.call_count, 1)
        self.assertFalse(generated['quality_audit'][0]['accepted'])
        self.assertTrue(generated['quality_audit'][-1]['accepted'])
        self.assertNotIn('3개월 상승 추세', generated['report']['findings'][0]['claim'])

class FullDateAndProseYearTests(unittest.TestCase):
    def test_restored_iso_date_and_prose_year_do_not_conflict(self):
        source = {'kind':'financial','basis':'quarter','period_start':'2025-07-01',
                  'period_end':'2025-09-30','content':'revenue 100 USD'}
        self.assertEqual(numeric_issues('2025-07-01 ~ 2025-09-30 / 2025년 3분기 매출 100 USD',[source]), [])
        self.assertTrue(numeric_issues('2025-07-01 ~ 2025-09-30 / 매출 2025 USD',[source]))
        self.assertTrue(numeric_issues('2025-07-01 ~ 2025-09-30 / 2025년 3분기 매출 3 USD',[source]))

class MultiDateValueBindingTests(unittest.TestCase):
    def test_shorthand_pairs_cannot_swap_valid_values(self):
        case = DateAndCalculationTests()
        case.setUp()
        self.assertTrue(indicator_issues('12월 28일 금리 4.30%, 12월 24일 금리 4.32%', [case.rate]))
        self.assertFalse(indicator_issues('12월 28일 금리 4.32%, 12월 24일 금리 4.31%', [case.rate]))

    def test_nonpercent_shorthand_cannot_hide_wrong_numeric_observation(self):
        source = {'kind':'indicator', 'content':json.dumps({'series_id':'PCEPI','units':'Index 2017=100',
                  'frequency':'Monthly','observations':[{'date':'2025-12-01','value':'12'},
                  {'date':'2025-11-01','value':'11'}]})}
        self.assertTrue(indicator_issues('12월 1일 지수 11', [source]))
        self.assertFalse(indicator_issues('12월 1일 지수 12', [source]))

class ThinIssuerRecoveryTests(unittest.TestCase):
    def test_material_missing_topic_gets_bounded_review_without_replacing_first(self):
        self._exercise_thin_recovery(comparison_mode=False)

    def test_fixed_comparison_mode_does_not_add_adaptive_calls(self):
        self._exercise_thin_recovery(comparison_mode=True)

    def _exercise_thin_recovery(self, comparison_mode):
        from unittest.mock import Mock
        from agents import Model
        from common import evidence
        from deep_research import analyze_issuer, ResearchDraft
        from test_research import FixtureModel, insight
        source = evidence('SEC','ACME quarter','https://example.test/q',
            json.dumps({'basis':'quarter','scope':'CFS','unit':'USD','start':'2025-01-01','end':'2025-03-31',
                        'facts':[{'metric':'revenue','value':'100'}, {'metric':'operating_income','value':'20'}]}),
            kind='financial', symbols=['ACME'], primary=True)
        model = Model.__new__(Model)
        model.backend='openai'
        model.comparison_mode=comparison_mode
        model.telemetry=[]
        first = insight(source['id'])
        second = insight(source['id'], observation='영업이익 20 USD가 기록되었습니다.',
            topic='profitability',title='가상 원가 논점', interpretation='원가율과 비용을 점검한다.',
            mechanism='고정비 부담이 늘면 이익이 줄어들 수 있다.', countercase='제품 구성이 개선될 수 있다.',
            monitor='다음 공시의 영업이익률을 확인한다.')
        model.research=Mock(side_effect=[ResearchDraft(insights=[first]),ResearchDraft(insights=[second])])
        model.review=Mock(side_effect=FixtureModel().review)
        dossier={'asset_type':'company','sector':'general','records':[{'metric':'revenue'},{'metric':'operating_income'}],
                 'source_ids':[source['id']],'warnings':[]}
        detail, stage = analyze_issuer(model,{'symbol':'ACME'},dossier,[source],{'profile':'openai'})
        self.assertEqual(stage['status'],'ok')
        if comparison_mode:
            self.assertEqual(model.research.call_count,1)
            self.assertEqual(model.review.call_count,1)
            self.assertEqual([x['topic'] for x in detail['insights']], ['growth'])
            return
        self.assertEqual([x['topic'] for x in detail['insights']], ['growth','profitability'])
        self.assertEqual(detail['insights'][0]['observation'],first.observation)
        self.assertEqual(model.research.call_count,2)
        self.assertEqual(model.research.call_args.args[0]['repair_target_topics'],['profitability'])
        self.assertEqual(model.review.call_count,2)
        self.assertTrue(all(x['accepted'] for x in detail['quality_audit']))

class VerifiedObservationQuoteTests(unittest.TestCase):
    def test_prospectus_fee_quote_not_trade_recommendation(self):
        from evidence_grounding import prohibited_expression_issues
        quote = 'This table shows fees you may pay when you sell shares of the fund.'
        source = {'kind':'fund_document','content':quote}
        text = 'FUND · 거래 비용 [FUND] 관측: ' + quote
        self.assertEqual(prohibited_expression_issues(text,[source]), [])
        self.assertTrue(prohibited_expression_issues('매수해야 한다 [FUND] 관측: '+quote,[source]))
        self.assertTrue(prohibited_expression_issues(text+' You should sell shares.',[source]))
        self.assertTrue(prohibited_expression_issues('FUND · 비용 [FUND] 관측: You should sell shares.',[source]))

    def test_particles_in_shorthand_date_value_pairs(self):
        case=DateAndCalculationTests()
        case.setUp()
        self.assertTrue(indicator_issues('12월 28일에 금리는 4.30%, 12월 24일에는 4.32%', [case.rate]))
        self.assertFalse(indicator_issues('12월 28일에 금리는 4.32%, 12월 24일에는 4.31%', [case.rate]))

if __name__=='__main__':
    unittest.main()
