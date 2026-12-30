"""Check that a saved-link repair cannot claim coverage of newly added holdings."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from portfolio_scenarios import calculate_scenarios, FX_SYMBOL
from repair_saved_links import repair_result
from research_render import render_deep_report, usage_summary_lines
from research_runtime import attach_usage
from server import report
from tests import test_remaining_fixes as fixtures
from tests.test_portfolio_scenarios import REPORT_AT, SETTINGS, snapshot, synthetic_history


def scenarios(valued):
    histories = {p['symbol']: synthetic_history(36, currency=p['currency'], ticker=p['symbol'])
                 for p in valued['positions']}
    fx = synthetic_history(36, 1.0, ticker=FX_SYMBOL, fx=True)
    return calculate_scenarios(valued, histories, fx, REPORT_AT, SETTINGS)


class RepairPortfolioScopeTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.SavedReportScopeTests()
        fixture.setUp()
        self.previous, self.model = fixture.previous, fixture.model
        self.previous['technical_analysis'] = {'RKLB': {'status': 'ok', 'data_points': 240}}
        self.previous['portfolio_context'] = {'holdings_as_of': '2024-01-01T00:00:00Z'}
        self.valued = snapshot(('RKLB', 'USD', 100, 1))

    def test_added_ticker_keeps_snapshot_coverage_partial_after_successful_repair(self):
        self.previous['portfolio_scenarios'] = scenarios(self.valued)
        original = deepcopy(self.previous)
        current = snapshot(('RKLB', 'USD', 10, 1), ('005930', 'KRW', 90, 1))
        repaired = repair_result(self.previous, self.model, snapshot=current)
        self.assertEqual(self.previous, original)
        self.model.analyze.assert_called_once()
        self.model.research.assert_not_called()
        self.assertEqual(self.model.analyze.call_args.args[1]['portfolio_as_of'], current['as_of'])
        self.assertEqual(repaired['portfolio_context']['holdings_as_of'], current['as_of'])
        deep = repaired['research_v2']
        self.assertEqual(deep['link_repair']['source_holdings_as_of'], original['portfolio_context']['holdings_as_of'])
        self.assertEqual(deep['link_repair']['unreviewed_symbols'], ['005930'])
        self.assertEqual(deep['quality']['linked_companies'], 1)
        self.assertEqual(deep['portfolio_review']['coverage_pct']['both'], 10)
        self.assertFalse(repaired['complete'])
        self.assertEqual(repaired['report_status'], 'partial')
        self.assertNotIn('portfolio_scenarios', repaired)
        self.assertEqual(repaired['technical_analysis'], original['technical_analysis'])
        for key in ('companies', 'synthesis', 'technical_analysis'):
            self.assertEqual(repaired['section_status'][key]['status'], 'partial')
            self.assertIn('005930', repaired['section_status'][key]['missing_symbols'])
        for parent in (deep, repaired['diagnostics']):
            self.assertEqual(parent['missing_items'], repaired['missing_items'])
            self.assertEqual(parent['section_status'], repaired['section_status'])
        api = report(repaired)
        self.assertFalse(api['complete'])
        self.assertTrue(any('005930' in reason for reason in api['partial_reasons']))
        text = render_deep_report(repaired, current)
        self.assertIn('분석 단계: 부분 완료', text)
        self.assertIn('005930', text)
        self.assertIn('시나리오를 제외', text)

    def test_sold_issuer_is_rejected_before_model_call(self):
        for current in (snapshot(('005930', 'KRW', 100, 1)), deepcopy(self.valued)):
            if current['positions'][0]['symbol'] == 'RKLB':
                current['positions'][0].update(quantity='0', value_krw='0')
            with self.assertRaisesRegex(ValueError, '모두 포함'):
                repair_result(self.previous, self.model, snapshot=current)
        self.model.analyze.assert_not_called()
        self.model.research.assert_not_called()

    def test_zero_quantity_is_not_a_gap_but_zero_priced_holding_is(self):
        self.previous['portfolio_scenarios'] = scenarios(self.valued)
        stale = snapshot(('RKLB', 'USD', 100, 1), ('005930', 'KRW', 0, 1))
        repaired = repair_result(self.previous, self.model, snapshot=stale)
        self.assertFalse(repaired['complete'])
        self.assertEqual(repaired['research_v2']['portfolio_review']['status'], 'unavailable')
        self.assertNotIn('portfolio_scenarios', repaired)
        stale['positions'][1]['quantity'] = '0'
        repaired = repair_result(self.previous, self.model, snapshot=stale)
        self.assertTrue(repaired['complete'])
        self.assertEqual(repaired['portfolio_scenarios'], self.previous['portfolio_scenarios'])

    def test_same_symbols_do_not_prove_scenario_weights(self):
        before = snapshot(('RKLB', 'USD', 90, 1), ('005930', 'KRW', 10, 1))
        after = snapshot(('RKLB', 'USD', 10, 1), ('005930', 'KRW', 90, 1))
        self.previous['portfolio_scenarios'] = scenarios(before)
        repaired = repair_result(self.previous, self.model, snapshot=after)
        self.assertNotIn('portfolio_scenarios', repaired)
        self.assertEqual(repaired['research_v2']['portfolio_review']['usd_pct'], 10)

    def test_no_path_reuse_if_legacy_unknown_or_one_window_disagrees(self):
        scenario = scenarios(self.valued)
        for change in ('legacy', 'currency', 'timestamp', 'weight', 'total'):
            with self.subTest(change=change):
                current = deepcopy(self.valued)
                saved = deepcopy(scenario)
                row = saved['historical_risk'][-1]['holdings'][0]
                if change == 'legacy':
                    del saved['historical_risk']
                elif change == 'currency':
                    row['currency'] = 'KRW'
                elif change == 'timestamp':
                    saved['snapshot_as_of'] = '2024-01-01T00:00:00Z'
                elif change == 'weight':
                    row['weight'] = .9
                else:
                    current['total_portfolio_value_krw'] = '105'
                self.previous['portfolio_scenarios'] = saved
                repaired = repair_result(self.previous, self.model, snapshot=current)
                self.assertNotIn('portfolio_scenarios', repaired)

    def test_legacy_fx_scenario_is_excluded_even_if_weights_match(self):
        old = scenarios(self.valued)
        del old['settings']['yahoo_fx_date_policy']
        self.previous['portfolio_scenarios'] = old
        original = deepcopy(self.previous)
        repaired = repair_result(self.previous, self.model, snapshot=self.valued)
        self.assertEqual(self.previous, original)
        self.assertNotIn('portfolio_scenarios', repaired)
        self.assertTrue(any('USD/KRW 런던 기준' in warning for warning in repaired['warnings']))

    def test_noop_does_not_write_new_context_or_request_reviews(self):
        repaired = repair_result(self.previous, self.model, snapshot=self.valued)
        self.model.reset_mock()
        expanded = snapshot(('RKLB', 'USD', 10, 1), ('005930', 'KRW', 90, 1))
        self.assertEqual(repaired, repair_result(repaired, self.model, snapshot=expanded))
        self.model.analyze.assert_not_called()
        self.model.research.assert_not_called()

    def test_repair_usage_counts_only_new_calls_and_preserves_source_run(self):
        prior = [{'status': 'validated', 'model': 'local-model', 'input_tokens': 900}]
        self.previous['research_v2']['model_calls'] = prior
        self.model.backend, self.model.model = 'ollama', 'local-model'
        attach_usage(self.previous, self.model, prior)
        self.previous['budget'] = self.previous['diagnostics']['budget'] = {'caps': {'max_calls': 5}}
        before = deepcopy(self.previous)
        self.model.backend, self.model.model = 'openai', 'paid-model'
        self.model.telemetry = [{'status': 'validated', 'cost_usd': '99'}]

        def analyze(role, payload):
            self.model.telemetry.append({'status': 'validated', 'model': 'paid-model',
                                         'response_model': 'paid-version', 'cost_usd': '0.12',
                                         'input_tokens': 15, 'output_tokens': 4})
            return fixtures.report([fixtures.item()])

        self.model.analyze.side_effect = analyze
        result = repair_result(self.previous, self.model, snapshot=self.valued)
        self.assertEqual(before, self.previous)
        deep = result['research_v2']
        repair = deep['link_repair']
        self.assertEqual(repair['usage_scope'], 'link_repair')
        for key in ('usage', 'model', 'budget'):
            self.assertEqual(repair['source_' + key], before[key])
        self.assertEqual(deep['model_calls'], prior + self.model.telemetry[1:])
        self.assertEqual(result['model']['response_models'], ['paid-version'])
        for section in (result, result['diagnostics'], deep, report(result)):
            self.assertEqual(section['usage']['calls'], 1)
            self.assertEqual(section['usage']['input_tokens'], 15)
            self.assertEqual(section['usage']['provider_cost_usd'], '0.12')
            self.assertNotIn('budget', section)
        self.assertTrue(any('이번 복구' in s for s in result['warnings']))
        lines = '\n'.join(usage_summary_lines(result))
        self.assertIn('$0.12', lines)
        self.assertNotIn('예산 상한', lines)

    def test_missing_repair_telemetry_is_unmeasured_instead_of_prior_local_cost(self):
        self.previous['diagnostics'] = {'usage': {'calls': 4, 'backend': 'ollama', 'provider_cost_usd': '0'}}
        self.model.backend = 'openai'
        result = repair_result(self.previous, self.model, snapshot=self.valued)
        self.assertEqual(result['research_v2']['link_repair']['source_usage'], self.previous['diagnostics']['usage'])
        self.assertEqual(result['usage']['calls'], 0)
        self.assertIsNone(result['usage']['provider_cost_usd'])
        self.assertIn('미측정', '\n'.join(usage_summary_lines(result)))

    def test_later_attempt_rechecks_scope_without_latching_an_old_partial(self):
        expanded = snapshot(('RKLB', 'USD', 10, 1), ('005930', 'KRW', 90, 1))
        self.model.analyze.side_effect = TimeoutError()
        failed = repair_result(self.previous, self.model, snapshot=expanded)
        self.assertFalse(failed['complete'])
        self.assertEqual(failed['portfolio']['section_status'], 'partial')
        self.model.analyze.side_effect = None
        fixed = repair_result(failed, self.model, snapshot=self.valued)
        self.assertTrue(fixed['complete'])
        self.assertTrue(report(fixed)['complete'])
        self.assertEqual(fixed['portfolio']['section_status'], 'completed')

    def test_shared_only_or_oversized_evidence_does_not_trigger_a_model_call(self):
        for shared in (False, True):
            saved = deepcopy(self.previous)
            if shared:
                issuer_ids = saved['research_v2']['companies'][0]['insights'][0]['evidence_ids']
                for finding in saved['macro']['report']['findings']:
                    finding['evidence_ids'] = issuer_ids
            settings = {'profile': 'fixture', 'link_char_budget': 22000 if shared else 1}
            with patch('repair_saved_links.research_settings', return_value=settings):
                repaired = repair_result(saved, self.model, snapshot=self.valued)
            self.assertFalse(repaired['complete'])
            self.assertFalse(repaired['research_v2']['companies'][0]['macro_links'])
            self.model.analyze.assert_not_called()
            self.model.review.assert_not_called()

    def test_rewrite_prioritizes_the_broken_links_evidence_outside_first_pair(self):
        deep = self.previous['research_v2']
        company = deep['companies'][0]
        bad = fixtures.item('금리 상승이 경기 회복을 촉진할 수 있다.')
        company['macro_links'] = fixtures.report([bad]).model_dump()['findings']
        required = company['insights'][0]['evidence_ids'][0]
        for eid in ('Efirst', 'Esecond'):
            self.previous['sources'].append({**self.previous['sources'][0], 'id': eid})
            company['insights'].insert(0, {**company['insights'][0], 'evidence_ids': [eid], 'title': eid})
            deep['source_groups']['portfolio'].append(eid)
            deep['quality']['accepted_insights'] += 1
        repaired = repair_result(self.previous, self.model, snapshot=self.valued)
        self.model.analyze.assert_called_once()
        payload = self.model.analyze.call_args.args[1]
        self.assertIn(required, payload['source_groups']['portfolio'])
        self.assertEqual(len(payload['portfolio_agent']['findings']), 2)
        self.assertTrue(repaired['complete'])
        self.assertNotIn(bad['claim'], [f['claim'] for f in repaired['synthesis']['report']['findings']])

    def test_preserved_link_keeps_its_review_after_filtering_and_earlier_repairs(self):
        from agents import review_report
        bad = fixtures.item('금리 상승이 경기 회복을 촉진할 수 있다.')
        healthy = fixtures.item(counterpoint='충분한 외부 지원이 있으면 금리의 영향이 작을 수 있다.')
        checked, audit = review_report(self.model, 'synthesis', fixtures.report([bad, healthy]),
                                       fixtures.FIXTURE['rk_payload'])
        self.assertEqual([(a['item_id'], a['accepted']) for a in audit], [('F0', False), ('F1', True)])
        self.assertEqual(len(checked.findings), 1)
        deep = self.previous['research_v2']
        company = deep['companies'][0]
        deep['quality']['linked_companies'] = 1
        company.update(macro_status='ok', macro_links=fixtures.report([healthy, bad]).model_dump()['findings'])
        for item_id in ('F1', 'REPAIR_F1'):
            with self.subTest(item_id=item_id):
                accepted = dict(audit[1], item_id=item_id)
                wrong = dict(accepted, item_id='F0', finding_digest='0' * 64)
                company['macro_audit'] = [audit[0], wrong, accepted]
                repaired = repair_result(self.previous, self.model, snapshot=self.valued)
                current = repaired['research_v2']['companies'][0]
                self.assertEqual(current['macro_links'][0], company['macro_links'][0])
                self.assertEqual(current['macro_audit'][0], accepted)
                self.assertNotIn(audit[0], current['macro_audit'])
                self.assertNotIn(wrong, current['macro_audit'])
