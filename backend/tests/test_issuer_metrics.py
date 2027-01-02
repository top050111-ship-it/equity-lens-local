import unittest
from copy import deepcopy
from unittest.mock import Mock

from agents import Model
from budget_guard import BudgetGuard
from common import evidence
from deep_research import ResearchDraft, analyze_issuer, review_draft, run_deep_research, validate_deep_result
from evidence_grounding import observation_choices
from evidence_grounding import source_json
from financials import dart_records, financial_evidence, sec_records
from issuer_metrics import add_issuer_inputs
from research_render import issuer_input_lines
from tests.test_research import FixtureModel, bundles, dart_row, insight, sec_row


AT = '2026-12-16T22:00:00+00:00'


def fixture_quote(ticker='TEST', currency='USD'):
    return evidence('Yahoo Finance', 'TEST 시세', 'https://finance.yahoo.com/quote/TEST/',
                    {'listing_symbol': ticker, 'currency': currency, 'regularMarketPrice': '36'},
                    '2026-12-16T21:00:00+00:00', kind='quote', structured=True,
                    symbols=['TEST'], completed_close=True, fresh=True)


def fixture_portfolio(value='2.4', filed='2026-03-01', quote=None):
    snapshot, portfolio, macro = bundles()
    dossier = portfolio['dossiers']['TEST']
    records = [dict(metric='basic_eps', value=value, unit='USD/shares', start='2025-01-01',
                    end='2025-12-31', basis='annual', scope='consolidated', tag='us-gaap:EarningsPerShareBasic',
                    filed=filed, provider='SEC', form='10-K', accession='0000000001-26-000001')]
    portfolio['sources'] += financial_evidence(records, 'TEST', cik='1')
    portfolio['sources'].append(quote or fixture_quote())
    portfolio['research_settings'] = {'analysis_as_of': AT}
    dossier.update(records=records, eps_listing_confirmed=True)
    return snapshot, portfolio, macro


class IssuerMetricsTests(unittest.TestCase):
    def test_four_covered_review_targets_do_not_displace_two_existing_insights(self):
        for symbol in ('000660', '005930'):
            with self.subTest(symbol=symbol):
                self._review_core_topics(symbol)

    def test_core_followup_preserves_calls_for_remaining_issuers(self):
        self._review_core_topics('000660', reserve=8)

    def _review_core_topics(self, symbol, reserve=0):
        snapshot, portfolio, _ = fixture_portfolio()
        valuation_packet = add_issuer_inputs(snapshot['positions'], portfolio, AT)
        market = next(row for row in valuation_packet['sources']
                      if source_json(row).get('name') == 'reported_annual_pe')
        growth = evidence('SEC', '분기 성장과 현금흐름', 'https://example.com/growth',
                          {'basis': 'quarter', 'scope': 'CFS', 'unit': 'USD', 'period_start': '2026-07-01',
                           'period_end': '2026-09-30', 'facts': [{'metric': 'revenue', 'value': '100'},
                                                               {'metric': 'operating_cashflow', 'value': '15'}]},
                          AT, kind='financial', structured=True, primary=True)
        risk = evidence('SEC', '10-K · risk · 문자 10', 'https://example.com/risk',
                        '매출채권 회수가 늦어질 수 있다고 공시했습니다.', AT, kind='filing_excerpt', primary=True)
        business = evidence('SEC', '10-K · business · 문자 20', 'https://example.com/business',
                            '기업 고객에 장기 계약으로 센서 장비를 공급합니다.', AT, kind='filing_excerpt', primary=True)
        liquidity = evidence('SEC', '분기 재무', 'https://example.com/liquidity',
                             {'basis': 'instant', 'scope': 'CFS', 'unit': 'USD', 'period_end': '2026-09-30',
                              'facts': [{'metric': 'cash', 'value': '20'}, {'metric': 'liabilities', 'value': '40'}]},
                             AT, kind='financial', structured=True, primary=True)
        sources = [growth, market, risk, business, liquidity]
        first = [insight(growth['id']), insight(growth['id'], topic='cashflow', title='영업현금흐름 점검',
                    observation='영업현금흐름 15 USD가 기록되었습니다.', interpretation='현금 유입에서 지급을 충당할 여력을 따로 살핀다.',
                    mechanism='매입채무 결제가 집중되면 자금 수요가 높아질 수 있다.',
                    countercase='결제가 분산되면 부담이 줄어들 수 있다.', monitor='지급 일정과 잔액을 점검한다.')]
        interpretations = {
            'valuation': (market, '직전 사업연도 보고 이익을 분모로 삼은 배수는 비교 기준이 필요하다.'),
            'risk': (risk, '회수 지연이 이어지면 운전자본 부담이 늘 수 있다.'),
            'balance_sheet': (liquidity, '기말 현금 잔액에 더해 실제 부채 상환 일정을 검토해야 한다.'),
            'business': (business, '기업 고객과의 장기 공급계약은 납품과 검수 일정에 노출될 수 있다.'),
        }
        extra = [insight(src['id'], topic=topic, title=topic, interpretation=interpretation,
                         observation=observation_choices([src])[0]['text'],
                         mechanism=interpretation, monitor='다음 공식 문서에서 해당 조건이 이어지는지 확인한다.')
                 for topic, (src, interpretation) in interpretations.items()]
        model = Model.__new__(Model)
        model.backend, model.comparison_mode, model.telemetry = 'codex', False, []
        model.budget_guard = BudgetGuard({'max_calls': 9}, 'codex')
        model.research = Mock(side_effect=[ResearchDraft(insights=first), ResearchDraft(insights=extra)])
        model.review = Mock(side_effect=FixtureModel().review)
        dossier = {'source_ids': [src['id'] for src in sources], 'warnings': [], 'records': []}
        detail, _ = analyze_issuer(model, {'symbol': symbol}, dossier, sources, {'profile': 'codex'}, reserved_calls=reserve)
        if reserve:
            self.assertEqual([i['topic'] for i in detail['insights']], ['growth', 'cashflow'])
            self.assertEqual(model.research.call_count, 1)
            self.assertTrue(any('기본 호출을 확보' in note for note in detail['warnings']))
            return
        self.assertEqual([i['topic'] for i in detail['insights']], ['growth', 'cashflow', *interpretations], detail['quality_audit'])
        request = model.research.call_args.args[0]
        self.assertEqual(request['repair_target_topics'], list(interpretations))
        self.assertNotIn(growth['id'], {source['id'] for source in request['sources']})
        self.assertEqual(model.research.call_count, 2)

    def test_copied_observation_still_rejects_an_invented_number_in_prose(self):
        src = evidence('SEC', '공식 본문', 'https://example.com/risk', '매출채권 회수 지연이 이어질 수 있습니다.',
                       AT, kind='filing_excerpt', primary=True)
        payload = {'positions': [{'symbol': 'TEST'}], 'sources': [src]}
        draft = ResearchDraft(insights=[insight(src['id'], observation=src['content'], topic='risk',
                                                 interpretation='회수 지연으로 437억원이 감소했습니다.')])
        accepted, audit, _ = review_draft(FixtureModel(), draft, payload)
        self.assertFalse(accepted)
        self.assertIn('원문에 없는 수치', audit[0]['reason'])

    def test_sec_eps_uses_annual_per_share_unit(self):
        annual = {**sec_row(2.4, start='2025-01-01', end='2025-12-31'), 'form': '10-K'}
        facts = {'EarningsPerShareBasic': {'units': {'USD/shares': [annual, sec_row(2)],
                                                    'USD': [dict(annual, val=2400000)]}}}
        rows, _ = sec_records({'facts': {'us-gaap': facts}}, 'TEST', cutoff='2026-12-01')
        self.assertEqual([(row['value'], row['unit'], row['basis']) for row in rows],
                         [('2.4', 'USD/shares', 'annual')])
        source = financial_evidence(rows, 'TEST', cik='1')[0]
        self.assertEqual(source_json(source)['facts'][0]['display'], '2.4 USD/shares')

    def test_dart_requires_annual_standard_common_share_eps(self):
        common = dart_row('기본주당이익', account_id='ifrs-full_BasicEarningsLossPerShare', account_detail='보통주')
        preferred = dict(common, thstrm_amount='998', account_detail='우선주')
        rows, _ = dart_records([common, preferred], 'TEST', 2025, '11011', 'CFS')
        self.assertEqual({(row['unit'], row['basis']) for row in rows}, {('KRW/shares', 'annual')})
        self.assertEqual(rows[0]['value'], '200')
        self.assertFalse(dart_records([common], 'TEST', 2025, '11014', 'CFS')[0])
        self.assertFalse(dart_records([dict(common, account_id='other')], 'TEST', 2025, '11011', 'CFS')[0])

    def test_valuation_skips_unverified_inputs(self):
        cases = [dict(quote=fixture_quote(ticker='OTHER')), dict(quote=fixture_quote(currency='KRW')),
                 dict(filed='2026-12-16'), dict(value='0'), dict(value='-2.4')]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                snapshot, portfolio, _ = fixture_portfolio(**kwargs)
                enriched = add_issuer_inputs(snapshot['positions'], portfolio, AT)
                self.assertEqual(len(enriched['sources']), len(portfolio['sources']))
                self.assertNotIn('PER 참고치', enriched['dossiers']['TEST']['issuer_inputs']['valuation']['text'])
        snapshot, portfolio, _ = fixture_portfolio()
        portfolio['dossiers']['TEST']['asset_type'] = 'fund'
        risk = evidence('SEC', 'TEST 497K · fund_risk · 문자 2', 'https://www.sec.gov/example',
                        '가상 ETF 위험요인', AT, kind='filing_excerpt', primary=True, symbols=['TEST'])
        portfolio['sources'].append(risk)
        enriched = add_issuer_inputs(snapshot['positions'], portfolio, AT)
        inputs = enriched['dossiers']['TEST']['issuer_inputs']
        self.assertIn('동일 거래일', inputs['valuation']['text'])
        self.assertEqual(inputs['risk']['evidence_ids'], [risk['id']])
        self.assertEqual(len(enriched['sources']), len(portfolio['sources']))

    def test_report_cites_inputs_without_counting_unreviewed_claims(self):
        snapshot, portfolio, macro = fixture_portfolio()
        risk = evidence('SEC', 'TEST 10-K · risk · 문자 2', 'https://www.sec.gov/example',
                        '가상 위험요인', '2026-03-01T00:00:00+00:00', kind='filing_excerpt',
                        primary=True, symbols=['TEST'])
        portfolio['sources'].append(risk)
        original = deepcopy(portfolio)
        report = run_deep_research(FixtureModel(), snapshot, portfolio, macro)
        research = report['research_v2']
        validate_deep_result(research, {source['id'] for source in report['sources']})
        self.assertEqual(portfolio, original)
        company = research['companies'][0]
        inputs = company['issuer_inputs']
        self.assertIn('15.00배', inputs['valuation']['text'])
        self.assertEqual(inputs['risk']['evidence_ids'], [risk['id']])
        calculation_id, *input_ids = inputs['valuation']['evidence_ids']
        calculation = next(source for source in report['sources'] if source['id'] == calculation_id)
        self.assertEqual(calculation['input_evidence_ids'], input_ids)
        self.assertIn(risk['id'], '\n'.join(issuer_input_lines([company])))
        for topic in ('valuation', 'risk'):
            entry = next(item for item in company['coverage'] if item['topic'] == topic)
            self.assertEqual(entry['status'], '미충족')


if __name__ == '__main__':
    unittest.main()
