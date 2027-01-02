import unittest
from copy import deepcopy

from common import evidence
from deep_research import run_deep_research, validate_deep_result
from evidence_grounding import source_json
from financials import dart_records, financial_evidence, sec_records
from issuer_metrics import add_issuer_inputs
from research_render import issuer_input_lines
from tests.test_research import FixtureModel, bundles, dart_row, sec_row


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
