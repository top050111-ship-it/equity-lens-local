# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offline checks for the deterministic comparisons in the deep report."""
import json
from pathlib import Path
import unittest

from collectors import fred_evidence
from official_sources import recent_records
from financials import comparable_period, compute_metrics
from research_render import financial_summary, indicator_summary, render_deep_report


def fact(year, value, metric='operating_income', **changes):
    return {**dict(symbol='TEST', provider='SEC', metric=metric, tag='us-gaap:' + metric,
                   value=str(value), unit='USD', scope='consolidated', basis='quarter',
                   start=f'{year}-01-01', end=f'{year}-03-31', evidence_id=f'E{year}',
                   accession='0000000001-26-000001', filed='2026-05-01', cik='1'),
            **changes}


class FinancialComparisonTests(unittest.TestCase):
    def test_profit_and_cashflow_use_cited_original_amounts(self):
        for metric, label in [('net_income', '당기순이익'), ('operating_income', '영업이익'),
                              ('operating_cashflow', '영업현금흐름')]:
            with self.subTest(metric=metric):
                rows = [fact(2025, 80, metric), fact(2026, 120, metric)]
                line = financial_summary(rows)[-1]
                self.assertIn(label + ' | 단일분기 · consolidated | USD', line)
                self.assertIn('120 [E2026](#e2026)', line)
                self.assertIn('2025-01-01 ~ 2025-03-31 | 80 [E2025](#e2025)', line)
                self.assertIn('| +40 | +50.00% |', line)

    def test_loss_or_zero_base_has_only_an_amount_change(self):
        for prior, current, change in [(-10, 20, '+30'), (0, -12, '-12'), (-15, -13, '+2')]:
            with self.subTest(prior=prior):
                line = financial_summary([fact(2025, prior), fact(2026, current)])[-1]
                self.assertTrue(line.endswith(f'| {change} | — |'), line)

    def test_cross_issuer_provider_basis_scope_currency_or_tag_is_not_comparable(self):
        current = fact(2026, 50)
        for key, value in [('symbol', 'OTHER'), ('provider', 'DART'), ('tag', 'OtherTag'),
                           ('basis', 'ytd'), ('scope', 'OFS'), ('unit', 'KRW'),
                           ('start', '2025-01-12'), ('end', '2025-02-28')]:
            with self.subTest(key=key):
                self.assertIsNone(comparable_period(current, [fact(2025, 40, **{key: value})]))
        self.assertIsNone(comparable_period(current, [fact(2025, 40), fact(2025, 44)]))

    def test_half_and_nine_month_totals_have_distinct_comparisons(self):
        rows = [fact(year, value, basis='ytd', end=f'{year}-{end}')
                for end, observations in [('06-30', [30, 40]), ('09-30', [60, 75])]
                for year, value in zip((2025, 2026), observations)]
        nine, half = financial_summary(recent_records(rows))[-2:]
        self.assertIn('9개월 누적', nine)
        self.assertIn('+15 | +25.00%', nine)
        self.assertIn('반기 누적', half)
        self.assertIn('+10 | +33.33%', half)

    def test_trimming_does_not_create_a_spurious_unambiguous_growth_rate(self):
        rows = [fact(2026, 200, 'revenue'),
                fact(2025, 180, 'revenue', start='2025-10-01', end='2025-12-31'),
                fact(2025, 150, 'revenue', start='2025-07-01', end='2025-09-30'),
                fact(2025, 100, 'revenue'),
                fact(2025, 125, 'revenue', start='2024-12-29', end='2025-03-28')]
        retained = recent_records(rows)
        self.assertIsNone(comparable_period(rows[0], retained))
        self.assertEqual([m['name'] for m in compute_metrics(retained, 'TEST')[0]], ['revenue_qoq'])
        self.assertNotIn('+100.00%', financial_summary(retained)[-1])

    def test_balance_sheet_requires_year_ago_date(self):
        current = fact(2026, 110, 'cash', basis='instant', start='')
        previous = fact(2025, 100, 'cash', basis='instant', start='')
        self.assertIn('+10.00%', financial_summary([current, previous])[-1])
        previous['end'] = '2025-12-31'
        self.assertIsNone(comparable_period(current, [previous]))

    def test_only_nonoverlapping_years_and_adjacent_quarters_feed_growth_metrics(self):
        prior = fact(2025, 100, 'revenue', basis='annual', end='2025-12-31')
        current = fact(2026, 110, 'revenue', basis='annual', start='2025-12-31', end='2026-12-31')
        self.assertFalse(compute_metrics([current, prior], 'TEST')[0])
        # A 53-week year after a 52-week year remains a valid comparison.
        prior.update(start='2024-12-30', end='2025-12-28')
        current.update(start='2025-12-29', end='2027-01-03')
        self.assertEqual(compute_metrics([current, prior], 'TEST')[0][0]['value'], '10.00')
        first = fact(2026, 100, 'revenue')
        for day in ('2026-03-31', '2026-04-02'):
            second = fact(2026, 110, 'revenue', start=day, end='2026-06-30')
            self.assertFalse(compute_metrics([first, second], 'TEST')[0])


class IndicatorComparisonTests(unittest.TestCase):
    def test_treasury_curve_requires_same_date_and_confirmed_units(self):
        def yield_source(series, latest, today, prior, units='Percent'):
            return fred_evidence(series, dict(title=series, frequency='Daily', units=units), [
                {'date': latest, 'value': today}, {'date': '2025-11-07', 'value': prior}])

        long = yield_source('DGS10', '2025-11-10', '4.13', '4.11')
        short = yield_source('DGS2', '2025-11-10', '4.03', '4.12')
        line = indicator_summary([short, long])[-1]
        self.assertIn('2025-11-10 기준 **+10.00bp**', line)
        self.assertIn('2025-11-07(-1.00bp) 대비 +11.00bp', line)
        for source in (short, long):
            self.assertIn(source['id'], line)
        for sources in ([short, long, long], [short, yield_source('DGS10', '2025-11-11', '4.13', '4.11')],
                        [short, yield_source('DGS10', '2025-11-10', '4.13', '4.11', 'Index')]):
            self.assertNotIn('금리차', ''.join(indicator_summary(sources)))

    def test_monthly_index_yoy_uses_exact_prior_month_not_latest_difference(self):
        source = fred_evidence('CPIAUCSL', dict(title='CPI', units='Index', frequency='Monthly',
                                               seasonal_adjustment='Seasonally Adjusted'), [
            {'date': '2026-10-01', 'value': '206.25'}, {'date': '2026-09-01', 'value': '207.50'},
            {'date': '2026-08-01', 'value': '205.00'}, {'date': '2025-10-01', 'value': '200'}])
        line = indicator_summary([source])[-1]
        self.assertIn('Monthly · Seasonally Adjusted', line)
        self.assertIn('-1.25 Index', line)
        self.assertIn('+3.12% (2025-10-01 · 200)', line)
        data = json.loads(source['content'])
        transformed = {**source, 'content': json.dumps({**data, 'units': 'Percent Change'})}
        self.assertNotIn('+3.12%', indicator_summary([transformed])[-1])
        for mismatch in [dict(units='Percent'), dict(frequency='Daily')]:
            invalid = {**source, 'content': json.dumps({**data, **mismatch})}
            self.assertNotIn('+3.12%', indicator_summary([invalid])[-1])
        self.assertNotIn('+3.12%', indicator_summary([{**source, 'provider': 'other'}])[-1])
        for prior in [{'date': '2025-09-01', 'value': '200'}, {'date': '2025-10-01', 'value': '0'}]:
            data['code_calculations'][-1]['inputs'][-1] = prior
            line = indicator_summary([{**source, 'content': json.dumps(data)}])[-1]
            self.assertIn('-1.25 Index | — |', line)

    def test_invalid_or_conflicting_dates_do_not_create_a_difference(self):
        def summary(rows):
            return indicator_summary([dict(id='Ex', title='rate', kind='indicator',
                                           content=json.dumps(dict(units='Percent', observations=rows)))])

        latest = {'date': '2026-01-05', 'value': '3.2'}
        prior = {'date': '2026-01-02', 'value': '3.1'}
        invalid = [{'date': '2025-12-01', 'value': '.'}, {'date': 'invalid', 'value': '3'}]
        self.assertNotIn('%포인트', summary([latest, *invalid])[-1])
        self.assertNotIn('%포인트', ''.join(summary([latest, prior, {**prior, 'value': '3.3'}])))
        self.assertIn('2026-01-05 · 3.2 | 2026-01-02 · 3.1 | — | +0.1 %포인트', summary([prior, latest])[-1])

    def test_bundled_pilot_renders_comparisons_even_when_review_failed(self):
        examples = Path(__file__).resolve().parents[2] / 'examples'
        report = json.loads((examples / 'verification/pilot/ollama/report.json').read_text())
        snapshot = json.loads((examples / 'rklb_pilot.json').read_text())['snapshot']
        rendered = render_deep_report(report, snapshot)
        self.assertIn('검토 통과 논점 0개', rendered)
        self.assertIn('2025-11-10 · 4.13 | 2025-11-07 · 4.11', rendered)
        self.assertIn('+0.02 %포인트', rendered)
        self.assertIn('+50,272,000 | +47.97%', rendered)
        self.assertIn('+118,321,000 | +38.94%', rendered)
        metric = next(line for line in rendered.splitlines() if line.startswith('| 매출 전년 동기'))
        self.assertIn('155,080,000 USD [Ec6cce09aceb7]', metric)
        self.assertIn('104,808,000 USD [E29d42c38c4a3]', metric)
        self.assertIn('[E248845aaab47]', metric)
