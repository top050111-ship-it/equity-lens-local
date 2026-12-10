"""Codex review regressions inferred from the two report runs."""
import json
import unittest
from unittest.mock import patch

from agents import Model, ModelOutputError
from evidence_grounding import indicator_issues, numeric_issues


def source(key='E0'):
    return dict(id=key,title='연결 공시 발췌',content='공시가 이 수치를 표시합니다.')


def decision(item_id, **changes):
    return dict(item_id=item_id,supported=True,portfolio_linked=True,duplicate_of='',
                reason='원문과 조건부 경로가 일치합니다.',span_ids=['Q0C']) | changes


class ReviewReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.model = Model('codex','default')

    def run_review(self, ids, rows):
        fields = {'items':[{'item_id':key,'evidence_ids':['E0']} for key in ids],'sources':[source()]}
        with patch('codex_provider.run_codex',return_value=json.dumps({'decisions':rows})) as mock:
            result = self.model.review('synthesis',fields)
        self.assertEqual(mock.call_count,1)
        return result.decisions

    def test_valid_review_is_not_rejected_above_old_length_limit(self):
        text = '검'*265
        kept, = self.run_review(['F0'], [decision('F0',reason=text)])
        self.assertTrue(kept.supported)
        self.assertEqual(kept.reason,text)
        self.assertEqual(kept.quotes[0].quote,source()['content'])

    def test_missing_duplicate_unknown_and_invalid_citation_survive_independently(self):
        rows = [decision('F0'),decision('F1',span_ids=['NONEXISTENT']),
                decision('F2'),decision('F2'),decision('ZZ'),decision('F4',reason='검'*601)]
        kept = self.run_review(['F0','F1','F2','F3','F4'],rows)
        self.assertEqual([x.item_id for x in kept],['F0','F1','F2','F3','F4'])
        self.assertEqual([x.supported for x in kept],[True,False,False,False,False])
        self.assertTrue(all(not x.quotes for x in kept[1:]))
        self.assertEqual(len(self.model.telemetry[-1]['rejected_review_decisions']),5)

    def test_invalid_final_batch_preserves_already_validated_batch(self):
        ids = [f'F{i}' for i in range(7)]
        first = json.dumps({'decisions':[decision(key) for key in ids[:6]]})
        with patch('codex_provider.run_codex',side_effect=[first,'{']):
            got = self.model.review('synthesis',{'items':[{'item_id':k,'evidence_ids':['E0']} for k in ids],
                                                  'sources':[source()]})
        self.assertEqual([d.supported for d in got.decisions],[True]*6+[False])

    def test_account_failure_does_not_repeat_the_request(self):
        ids = [f'F{i}' for i in range(8)]
        with patch('codex_provider.run_codex',side_effect=ModelOutputError('CODEX_USAGE_LIMIT','limit')) as proc:
            got = self.model.review('synthesis',{'items':[{'item_id':k,'evidence_ids':['E0']} for k in ids],
                                                  'sources':[source()]})
        self.assertEqual(proc.call_count,1)
        self.assertEqual(len(got.decisions),8)
        self.assertTrue(all(not d.supported and 'CODEX_USAGE_LIMIT' in d.reason for d in got.decisions))


class CalendarGroundingTests(unittest.TestCase):
    def setUp(self):
        self.rate = {'kind':'indicator','content':json.dumps({
            'series_id':'DGS10','units':'Percent','frequency':'Daily',
            'observations':[{'date':'2026-12-03','value':'5.08'},
                            {'date':'2026-12-02','value':'5.07'},
                            {'date':'2026-12-01','value':'5.06'}]})}
        self.doc = {'kind':'filing_excerpt','document_date':'2026-03-01',
                    'content':'As of December 31, 2025, the index was concentrated in an industry.'}

    def test_calendar_dates_across_the_same_cited_records(self):
        self.assertEqual(numeric_issues('2026년 3월 1일자 설명서, 2025년 12월 31일 지수. '
                                        '2026년 12월 1일부터 3일까지 관측.',[self.rate,self.doc]),[])
        self.assertEqual(numeric_issues('2026년 12월 금리 5.08%',[self.rate]),[])

    def test_wrong_date_and_wrong_amount_remain_failures(self):
        self.assertTrue(numeric_issues('2026년 12월 4일 5.08%',[self.rate]))
        self.assertTrue(numeric_issues('2026년 12월 1일부터 4일까지의 관측',[self.rate]))
        self.assertTrue(numeric_issues('2026년 12월 1일 1%',[self.rate]))
        self.assertTrue(numeric_issues('2026년 2월 30일',[self.doc]))
        self.assertTrue(indicator_issues('2026년 12월 3일 장기금리는 5.06%',[self.rate]))
        self.assertFalse(indicator_issues('2026년 12월 3일 10년물 국채금리',[self.rate]))

    def test_month_range_preserves_both_calendar_endpoints(self):
        financial = {'period_start':'2026-01-01','period_end':'2026-09-30','content':'100 USD'}
        self.assertFalse(numeric_issues('2026년 1월부터 9월까지 매출 100 USD',[financial]))
        self.assertTrue(numeric_issues('2026년 1월부터 10월까지 매출 100 USD',[financial]))
