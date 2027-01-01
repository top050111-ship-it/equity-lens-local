"""PR2 report-integrity regressions: prohibited expressions, numeric
grounding, partial honesty, usage visibility and the local budget guard.
Synthetic data and fake reviewers only; no paid model calls."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evidence_grounding import (interpretation_issues, numeric_grounding_notes,
                                numeric_issues, prohibited_expression_issues)
from model_usage import usage_lines, usage_summary
from budget_guard import (BudgetExceededError, BudgetGuard, BudgetSettingsError,
                          estimate_calls, load_budget_settings, require_watch_caps)
from research_runtime import build_section_status, record_section_status


def source(content, kind='news', **extra):
    return {'id': 'Efixture0001', 'provider': 'fixture', 'title': 'fixture',
            'content': content, 'url': 'https://example.com', 'kind': kind, **extra}


def financial_source(facts, unit='KRW'):
    return source(json.dumps({
        'basis': 'annual', 'start': '2025-01-01', 'end': '2025-12-31',
        'unit': unit, 'scope': 'consolidated', 'facts': facts}),
        kind='financial')


class ProhibitedExpressionTests(unittest.TestCase):
    def setUp(self):
        self.sources = [source(
            'A증권사는 목표주가를 120,000원으로 제시하고 매수 의견을 유지했다.')]

    def test_recommendation_sentence_is_dropped(self):
        issues = prohibited_expression_issues(
            '지금 전량 매수해야 하며 목표주가는 크게 오를 것이다.', self.sources)
        self.assertTrue(issues)
        self.assertIn('금지 표현', issues[0])

    def test_own_target_price_is_dropped_even_when_number_is_sourced(self):
        self.assertTrue(prohibited_expression_issues(
            '목표주가는 120,000원이다.', self.sources))

    def test_attributed_target_price_passes(self):
        self.assertEqual(prohibited_expression_issues(
            '증권사 리포트에 따르면 목표주가는 120,000원이다.', self.sources), [])

    def test_verbatim_quote_passes(self):
        self.assertEqual(prohibited_expression_issues(
            '"목표주가를 120,000원으로 제시"했다고 자료는 전한다.', self.sources), [])

    def test_conditional_and_signal_description_passes(self):
        self.assertEqual(prohibited_expression_issues(
            'RSI 과매도 구간은 반등 조건을 확인할 신호다. '
            '금리가 하락하면 조달비용 부담이 완화될 수 있다.', self.sources), [])

    def test_disclaimer_passes(self):
        self.assertEqual(prohibited_expression_issues(
            '이 보고서는 매수·매도 권고가 아닙니다.', self.sources), [])

    def test_weight_instruction_and_guarantee_are_dropped(self):
        self.assertTrue(prohibited_expression_issues('비중을 늘려야 한다.', self.sources))
        self.assertTrue(prohibited_expression_issues('주가는 반드시 오를 것이다.', self.sources))
        self.assertTrue(prohibited_expression_issues(
            'We recommend buying the stock now.', self.sources))

    def test_attribution_does_not_launder_an_imperative(self):
        self.assertTrue(prohibited_expression_issues(
            '증권사에 따르면 지금 전량 매수해야 한다.', self.sources))

    def test_disclaimer_does_not_launder_an_imperative(self):
        self.assertTrue(prohibited_expression_issues(
            '매수 권고가 아니지만 지금 전량 매수해야 한다.', self.sources))
        self.assertTrue(prohibited_expression_issues(
            'This is not a recommendation, but buy now.', self.sources))
        # The disclaimer alone, and a negated target, still pass.
        self.assertEqual(prohibited_expression_issues(
            '매수·매도 권고가 아닙니다. 목표주가를 제시하지 않는다.', self.sources), [])

    def test_conditional_outcome_passes_but_conditional_imperative_fails(self):
        self.assertEqual(prohibited_expression_issues(
            '실적이 개선되면 주가는 오를 것이다.', self.sources), [])
        self.assertEqual(prohibited_expression_issues(
            '금리가 오르면 주가는 하락할 것이다.', self.sources), [])
        self.assertTrue(prohibited_expression_issues(
            '실적이 개선되면 매수해야 한다.', self.sources))
        # Unconditional and merely causal predictions still fail.
        self.assertTrue(prohibited_expression_issues(
            '주가는 오를 것이다.', self.sources))
        self.assertTrue(prohibited_expression_issues(
            '실적 개선 때문에 주가는 오를 것이다.', self.sources))

    def test_reported_target_adjustments_pass(self):
        self.assertEqual(prohibited_expression_issues(
            '목표주가 상향 조정이 이어졌다.', self.sources), [])
        self.assertTrue(prohibited_expression_issues(
            '목표주가를 상향 조정한다.', self.sources))

    def test_additional_recommendation_forms_are_dropped(self):
        for sentence in ('적정주가는 15만원이다.', '매수할 것을 권합니다.',
                         '지금 사야 해요.', '비중 확대를 권고한다.',
                         '투자의견: 매수'):
            with self.subTest(sentence=sentence):
                self.assertTrue(prohibited_expression_issues(sentence, self.sources))
        # Negated forms pass.
        self.assertEqual(prohibited_expression_issues(
            '비중 확대를 권고하지 않는다.', self.sources), [])
        self.assertEqual(prohibited_expression_issues(
            '투자의견은 매수가 아니다.', self.sources), [])

    def test_attributed_fair_value_and_rating_pass(self):
        sources = [source('A증권사는 적정주가는 15만원, 투자의견: 매수라고 밝혔다.')]
        self.assertEqual(prohibited_expression_issues(
            '증권사에 따르면 적정주가는 15만원이다.', sources), [])
        self.assertEqual(prohibited_expression_issues(
            '증권사 투자의견: 매수', sources), [])

    def test_review_drops_recommendation_despite_supportive_reviewer(self):
        from agents import EvidenceQuote, EvidenceReview, Finding, Report, ReviewDecision, review_report
        cited = source('매출이 증가했다.')
        draft = Report(summary='', findings=[Finding(
            subject='fixture', claim='지금 전량 매수해야 한다.', kind='inference',
            evidence_ids=[cited['id']], confidence='medium',
            counterpoint='반대 설명', revisit_when='다음 공시')],
            conflicts=[], watchlist=[], limitations=[])

        class SupportiveReviewer:
            def review(self, role, payload):
                return EvidenceReview(decisions=[ReviewDecision(
                    item_id=item['item_id'], supported=True, portfolio_linked=False,
                    duplicate_of='', reason='합성 검토 통과',
                    quotes=[EvidenceQuote(evidence_id=cited['id'], field='content',
                                          quote='매출이 증가했다.')])
                    for item in payload['items']])

        report, audit = review_report(
            SupportiveReviewer(), 'portfolio', draft,
            {'sources': [cited], 'positions': [], 'source_groups': {}})
        self.assertEqual(report.findings, [])
        self.assertIn('금지 표현', audit[0]['reason'])


class NumericGroundingTests(unittest.TestCase):
    def setUp(self):
        self.financial = financial_source([
            {'metric': 'revenue', 'value': '12000000000'},
            {'metric': 'operating_income', 'value': '2000000000'}])

    def test_multi_metric_swap_is_caught_without_period(self):
        issues = interpretation_issues(
            '매출은 20억 원이고 영업이익은 120억 원이다.', [self.financial])
        self.assertTrue(any('계정-금액 불일치' in issue for issue in issues))

    def test_multi_metric_correct_pairing_passes(self):
        self.assertEqual(interpretation_issues(
            '매출은 120억 원이고 영업이익은 20억 원이다.', [self.financial]), [])

    def test_scale_word_slip_is_caught(self):
        issues = interpretation_issues('매출은 120조 원이다.', [self.financial])
        self.assertTrue(any('단위 배율' in issue for issue in issues))

    def test_korean_numeral_amount_is_checked(self):
        self.assertTrue(numeric_issues('매출은 삼백억 원이다.', [self.financial]))
        self.assertEqual(numeric_issues('매출은 백이십억 원이다.', [self.financial]), [])

    def test_digit_amount_scale_word_is_not_a_korean_numeral(self):
        # "120억 원" must not invent a spelled-out 100,000,000 figure:
        # identical source wording passes, a different digit still fails.
        for sentence in ('매출은 120억 원이다.', '매출은 3조 원이다.',
                         '가격은 500만 원이다.', '가격은 15만 원이다.'):
            with self.subTest(sentence=sentence):
                self.assertEqual(numeric_issues(sentence, [source(sentence)]), [])
        self.assertTrue(numeric_issues(
            '매출은 120억 원이다.', [source('매출은 100억 원이다.')]))

    def test_korean_numeral_swap_is_caught(self):
        issues = interpretation_issues(
            '매출은 이십억 원이고 영업이익은 백이십억 원이다.', [self.financial])
        self.assertTrue(any('계정-금액 불일치' in issue for issue in issues))
        self.assertEqual(interpretation_issues(
            '매출은 백이십억 원이고 영업이익은 이십억 원이다.', [self.financial]), [])

    def test_year_component_cannot_license_an_amount(self):
        dated = source('2026-09-30 매출 100 USD', kind='financial',
                       basis='quarter', period_end='2026-09-30')
        self.assertTrue(numeric_issues('매출 2026 USD', [dated]))
        self.assertEqual(numeric_issues('2026년 3분기 매출 100 USD', [dated]), [])

    def test_percent_point_confusion_is_caught(self):
        margin = source(json.dumps({
            'name': 'operating_margin', 'label': '영업이익률', 'value': '12.00',
            'unit': '%', 'basis': 'annual', 'start': '2025-01-01',
            'end': '2025-12-31', 'scope': 'consolidated',
            'inputs': [{'metric': 'operating_margin', 'value': '10.00',
                        'basis': 'annual', 'start': '2024-01-01',
                        'end': '2024-12-31', 'scope': 'consolidated'}]}),
            kind='calculation')
        # Level written as percentage points, and the 2pp difference
        # written as a percent change, are both deterministic slips.
        self.assertTrue(any('%포인트' in issue for issue in interpretation_issues(
            '영업이익률은 12%포인트이다.', [margin])))
        self.assertTrue(any('%포인트' in issue for issue in interpretation_issues(
            '영업이익률이 전년 대비 2% 상승했다.', [margin])))
        self.assertEqual(interpretation_issues(
            '영업이익률이 전년 대비 2%포인트 상승했다.', [margin]), [])

    def test_unpairable_amount_is_a_diagnostic_note_not_a_rejection(self):
        notes = numeric_grounding_notes(
            '매출은 999억 원이고 영업이익은 20억 원이다.', [self.financial])
        self.assertTrue(any('의미 검토에 의존' in note for note in notes))


def stage(status='ok', findings=1, **extra):
    return {'status': status, **extra, 'report': {
        'summary': '', 'findings': [{'subject': 'x'}] * findings,
        'conflicts': [], 'watchlist': [], 'limitations': extra.pop('limitations', [])}}


def complete_result():
    return {
        'complete': True,
        'portfolio': stage(), 'macro': stage(), 'synthesis': stage(),
        'research_v2': {'companies': [{
            'symbol': 'TEST', 'status': 'ok', 'macro_status': 'ok',
            'insights': [{}], 'macro_links': [{}],
            'coverage': [{'topic': 'growth', 'label': '성장과 수요', 'status': '검토 통과'}]}]},
        'technical_analysis': {'TEST': {'status': 'ok'}},
        'price_history_status': {'TEST': {'status': 'ok'}},
    }


class PartialHonestyTests(unittest.TestCase):
    def test_collection_with_one_source_and_warnings_is_partial(self):
        result = complete_result()
        bundle = {'sources': [source('x')], 'warnings': ['FRED 수집 실패 (HTTP_429)']}
        record_section_status(result, bundle, {'sources': [source('y')], 'warnings': []})
        self.assertEqual(result['section_status']['collection_portfolio']['status'], 'partial')
        self.assertFalse(result['complete'])
        self.assertIn('FRED 수집 실패 (HTTP_429)', result['partial_reasons'])

    def test_price_refresh_gap_does_not_relabel_verified_company_analysis(self):
        result = complete_result()
        warning = 'TEST: 대체 완료 일봉 확인 실패 (Nasdaq: timeout); 저장된 완료 종가 참고치를 사용합니다.'
        bundle = {'sources': [source('x')], 'warnings': [warning], 'valuation_warnings': [warning]}
        record_section_status(result, bundle, {'sources': [source('y')], 'warnings': []})
        self.assertEqual(result['section_status']['collection_portfolio']['status'], 'partial')
        self.assertEqual(result['portfolio']['section_status'], 'completed')
        self.assertFalse(result['complete'])
        self.assertIn(warning, result['partial_reasons'])

    def test_clean_run_stays_complete(self):
        result = complete_result()
        record_section_status(result, {'sources': [source('x')], 'warnings': []},
                              {'sources': [source('y')], 'warnings': []})
        self.assertTrue(result['complete'])
        self.assertEqual(result['partial_reasons'], [])
        self.assertEqual(result['report_status'], 'complete')

    def test_technical_failure_is_a_partial_reason(self):
        result = complete_result()
        result['technical_analysis'] = {'TEST': {'status': 'missing', 'reason': 'HTTP 429'}}
        record_section_status(result)
        self.assertFalse(result['complete'])
        self.assertIn('HTTP 429', result['partial_reasons'])

    def test_coverage_gap_is_checklist_not_partial_reason(self):
        result = complete_result()
        result['research_v2']['companies'][0]['coverage'].append(
            {'topic': 'risk', 'label': '하방 위험', 'status': '미충족'})
        record_section_status(result, {'sources': [source('x')], 'warnings': []},
                              {'sources': [source('y')], 'warnings': []})
        self.assertTrue(result['complete'])
        self.assertTrue(any(item['section'] == 'coverage'
                            for item in result['missing_items']))

    def test_macro_partial_records_a_partial_reason(self):
        result = complete_result()
        result['macro'] = stage('ok', section_status='partial',
                                reason='거시 주장 일부만 검토 통과')
        record_section_status(result, {'sources': [source('x')], 'warnings': []},
                              {'sources': [source('y')], 'warnings': []})
        self.assertEqual(result['section_status']['macro']['status'], 'partial')
        self.assertFalse(result['complete'])
        self.assertIn('거시 주장 일부만 검토 통과', result['partial_reasons'])

    def test_macro_partial_from_collection_error_records_a_reason(self):
        result = complete_result()
        bundle = {'sources': [source('y')], 'warnings': [],
                  'collection_error': 'FRED 수집 오류 (HTTP_429)'}
        record_section_status(result, {'sources': [source('x')], 'warnings': []},
                              bundle)
        self.assertEqual(result['section_status']['macro']['status'], 'partial')
        self.assertFalse(result['complete'])
        self.assertTrue(any('FRED 수집 오류' in reason
                            for reason in result['partial_reasons']))

    def test_stage_reason_is_actual_cause_not_first_limitation(self):
        result = complete_result()
        result['macro'] = stage('failed', 0, reason='모델 호출 또는 근거 검토 실패 [MODEL_TIMEOUT]',
                                limitations=['보유 수량 기준: 2026-10-19', '수집 범위: fixture'])
        status = build_section_status(result)
        self.assertIn('MODEL_TIMEOUT', status['sections']['macro']['reason'])
        self.assertNotIn('보유 수량 기준', status['sections']['macro']['reason'])

    def test_preliminary_save_does_not_advance_baseline(self):
        import app
        from broker import value_snapshot
        from common import now
        snapshot = value_snapshot({
            'as_of': now(), 'scope': 'fixture',
            'positions': [{'symbol': 'TEST', 'name': 'fixture', 'market': 'NASDAQ',
                           'currency': 'USD', 'quantity': '1', 'price': '100',
                           'price_at': now(), 'price_source': 'fixture'}],
            'fx': {'midRate': '1400', 'validFrom': now(),
                   'validUntil': '2099-01-01T00:00:00+00:00'}})
        result = complete_result()
        result.update(created_at=now(), warnings=[], sources=[source('x', event_key='fixture-event')],
                      preliminary=True, complete=False,
                      partial_reasons=['기술적 분석이 아직 실행되지 않았습니다.'])
        for key in ('portfolio', 'macro', 'synthesis'):
            result[key]['report'] = {'summary': 'fixture', 'findings': [],
                                     'conflicts': [], 'watchlist': [], 'limitations': []}
        result['research_v2']['companies'][0].update(
            asset_type='company', sector='general', records=[], metrics=[],
            insights=[], macro_links=[], coverage=[], warnings=[],
            source_budget={'selected': 1, 'available': 1}, quality_audit=[],
            macro_warnings=[])
        result['research_v2']['quality'] = {
            'companies': 1, 'verified_companies': 0, 'linked_companies': 0,
            'accepted_insights': 0, 'reviewed_insights': 0}
        result['research_v2']['limits'] = []
        result['macro']['report']['findings'] = []
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            path = app.save_report(copy.deepcopy(result), snapshot, output)
            self.assertFalse((output / 'research_previous.json').exists())
            status = json.loads((output / 'analysis_status.json').read_text())
            self.assertEqual(status['status'], 'preliminary')
            self.assertIn('중간 저장본', path.read_text())
            final = copy.deepcopy(result)
            final['preliminary'] = False
            app.save_report(final, snapshot, output, existing_path=path)
            self.assertTrue((output / 'research_previous.json').exists())


class UsageVisibilityTests(unittest.TestCase):
    def test_unpriced_model_cost_is_unmeasured_not_zero(self):
        events = [{'status': 'validated', 'model': 'gpt-6.2-sol',
                   'response_model': 'gpt-6.2-sol', 'input_tokens': 100,
                   'output_tokens': 50, 'cost_usd': None,
                   'cost_status': 'unknown_model_or_tier'}]
        summary = usage_summary(events, 'openai')
        self.assertIsNone(summary['provider_cost_usd'])
        self.assertEqual(summary['unpriced_calls'], 1)
        lines = usage_lines(summary, {'backend': 'openai', 'model': 'gpt-6.2-sol'})
        self.assertTrue(any('비용 미측정' in line for line in lines))
        self.assertTrue(any('gpt-6.2-sol' in line for line in lines))

    def test_default_model_name_is_not_presented_as_confirmed(self):
        events = [{'status': 'validated', 'model': 'default',
                   'input_tokens': 10, 'output_tokens': 5, 'cost_usd': None}]
        summary = usage_summary(events, 'codex')
        self.assertFalse(summary['model_name_confirmed'])
        lines = usage_lines(summary, {'backend': 'codex', 'model': 'default'})
        self.assertTrue(any('실제 응답 모델명 미확인' in line for line in lines))


class BudgetGuardTests(unittest.TestCase):
    def test_watch_paid_backend_requires_all_caps(self):
        with self.assertRaises(BudgetSettingsError):
            require_watch_caps('openai', load_budget_settings(environ={}))
        require_watch_caps('ollama', load_budget_settings(environ={}))
        require_watch_caps('codex', load_budget_settings(environ={
            'EQUITY_BUDGET_MAX_CALLS': '60', 'EQUITY_BUDGET_MAX_COST_USD': '5',
            'EQUITY_BUDGET_MAX_SECONDS': '3600'}))

    def test_preflight_refuses_estimate_over_call_cap(self):
        guard = BudgetGuard({'max_calls': 5, 'max_cost_usd': None, 'max_seconds': None},
                            'openai', 'gpt-6.2-sol')
        with self.assertRaises(BudgetExceededError):
            guard.preflight(10)
        self.assertEqual(estimate_calls(10), 42)

    def test_unpriced_model_estimate_is_unmeasured_with_warning(self):
        guard = BudgetGuard({'max_calls': 100, 'max_cost_usd': 5, 'max_seconds': 600},
                            'codex', 'gpt-6.2-sol')
        status = guard.preflight(2)
        self.assertIsNone(status['estimated_cost_usd'])
        self.assertTrue(any('미측정' in warning for warning in status['warnings']))

    def test_runtime_call_and_cost_caps_stop_further_calls(self):
        guard = BudgetGuard({'max_calls': 2, 'max_cost_usd': None, 'max_seconds': None},
                            'openai', 'gpt-5.4')
        guard.before_call(); guard.before_call()
        with self.assertRaises(BudgetExceededError):
            guard.before_call()
        costly = BudgetGuard({'max_calls': None, 'max_cost_usd': 1, 'max_seconds': None},
                             'openai', 'gpt-5.4')
        costly.before_call()
        costly.after_call({'cost_usd': '1.5'})
        with self.assertRaises(BudgetExceededError):
            costly.before_call()

    def test_live_watch_refuses_paid_backend_without_caps(self):
        import app
        config = {'holdings_refresh_seconds': 60, 'report_interval_seconds': 3600}
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {'LLM_BACKEND': 'openai'}, clear=False):
            for name in ('EQUITY_BUDGET_MAX_CALLS', 'EQUITY_BUDGET_MAX_COST_USD',
                         'EQUITY_BUDGET_MAX_SECONDS'):
                os.environ.pop(name, None)
            with self.assertRaises(BudgetSettingsError):
                app.live(config, Path(folder), True, False, source_mode='cached')


if __name__ == '__main__':
    unittest.main()


class AttributionLinkageTests(unittest.TestCase):
    """Inspection B P2-4/P2-5: attribution must link term+value."""

    def setUp(self):
        self.sources = [source(
            'A증권사는 목표주가를 120,000원으로 제시하고 매수 의견을 유지했다.')]

    def test_own_voice_target_not_exempted_by_attribution_word(self):
        for sentence in (
                '증권사들도 보지만 우리 목표주가는 120,000원이다.',
                '증권사에 따르면 우리 목표주가는 120,000원이다.',
                '본 보고서의 목표주가는 120,000원이다.'):
            with self.subTest(sentence=sentence):
                self.assertTrue(prohibited_expression_issues(
                    sentence, self.sources))

    def test_attributed_value_must_match_source_value(self):
        self.assertEqual(prohibited_expression_issues(
            '증권사 리포트에 따르면 목표주가는 120,000원이다.',
            self.sources), [])
        # A value the source never stated is the model's own target,
        # however it is attributed.
        self.assertTrue(prohibited_expression_issues(
            '증권사 리포트에 따르면 목표주가는 999,999원이다.',
            self.sources))

    def test_soft_recommendation_forms_are_dropped(self):
        for sentence in ('매수하는 편이 낫습니다.', '매수가 바람직합니다.',
                         '포트폴리오에 편입하세요.',
                         '목표가는 10만원입니다.',
                         'We rate it a Buy.', 'Our target is $200.',
                         'Investors should buy the stock.'):
            with self.subTest(sentence=sentence):
                self.assertTrue(prohibited_expression_issues(
                    sentence, self.sources))

    def test_signal_and_conditional_description_still_passes(self):
        for sentence in ('매수 신호가 강해졌다.',
                         '실적이 개선되면 매수 신호가 나타날 수 있다.',
                         '과매도 구간은 반등 조건을 확인할 신호다.',
                         '목표가 달성이 중요하다.',
                         '매수가 바람직하지 않습니다.'):
            with self.subTest(sentence=sentence):
                self.assertEqual(prohibited_expression_issues(
                    sentence, self.sources), [])


class NumericContextTests(unittest.TestCase):
    """Inspection B P2-6: scale-word amounts compare scaled values."""

    def setUp(self):
        self.sources = [source(
            '매출은 100억 원, 직원 수는 500명, 설립 연도는 1998년이다.')]

    def test_other_context_mantissa_cannot_license_amount(self):
        self.assertTrue(numeric_issues('매출은 500억 원이다.', self.sources))
        self.assertTrue(numeric_issues('순이익은 1998억 원이다.', self.sources))
        self.assertTrue(numeric_issues(
            '매출은 삼백조 원이다.', [source('매출 300억 원')]))
        self.assertTrue(numeric_issues(
            '매출은 삼백억 원이다.', [source('직원 수는 300명이다.')]))

    def test_same_amount_in_any_form_passes(self):
        self.assertEqual(numeric_issues('매출은 100억 원이다.', self.sources), [])
        self.assertEqual(numeric_issues('매출은 백억 원이다.', self.sources), [])
        # Structured raw value licenses the scaled display form.
        raw = [source('{"value": "12000000000", "unit": "KRW"}')]
        self.assertEqual(numeric_issues('매출은 120억 원이다.', raw), [])
        self.assertEqual(numeric_issues('매출은 백이십억 원이다.', raw), [])
