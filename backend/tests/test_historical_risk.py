"""Synthetic, independent checks of the monthly KRW path and attribution."""
from datetime import datetime, timezone
import json
import math
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from portfolio_scenarios import FX_SYMBOL, calculate_scenarios, scenario_report
from price_history import TOTAL_RETURN_CHART_RANGE, get_price_history
from tests.test_portfolio_scenarios import (
    REPORT_AT, SETTINGS, daily_history, month_ends, snapshot, synthetic_history,
)


class HistoricalRiskTests(unittest.TestCase):
    def calculate(self, valued, prices, fx=None):
        return calculate_scenarios(valued, prices, fx, REPORT_AT, SETTINGS)

    def test_mixed_currency_attribution_and_starting_peak(self):
        dates = month_ends(1)
        valued = snapshot(('ACME', 'USD', 60, 1), ('005930', 'KRW', 40, 1))
        prices = {'ACME': daily_history(dates, [100, 90], currency='USD', ticker='ACME'),
                  '005930': daily_history(dates, [100, 105])}
        fx = daily_history(dates, [1000, 950], fx=True, ticker=FX_SYMBOL)
        report = self.calculate(valued, prices, fx)
        # One observed period suffices for a path but not for a distribution.
        self.assertEqual(report['status'], 'unavailable')
        row, = report['historical_risk']
        self.assertEqual((row['start'], row['end']), ('2024-12', '2025-01'))
        self.assertEqual((row['peak_month'], row['trough_month']), ('2024-12', '2025-01'))
        self.assertAlmostEqual(row['max_drawdown'], -.067)
        self.assertAlmostEqual(row['cumulative_return'], -.067)
        self.assertAlmostEqual(row['local_contribution'], -.04)
        self.assertAlmostEqual(row['fx_contribution'], -.03)
        self.assertAlmostEqual(row['interaction_contribution'], .003)
        self.assertAlmostEqual(sum(row[key] for key in (
            'local_contribution', 'fx_contribution', 'interaction_contribution')), row['cumulative_return'])
        kr, us = row['holdings']
        self.assertEqual((kr['symbol'], kr['currency'], kr['fx_return']), ('005930', 'KRW', 0))
        self.assertAlmostEqual(kr['contribution'], .02)
        self.assertEqual((us['symbol'], us['currency'], us['weight']), ('ACME', 'USD', .6))
        self.assertAlmostEqual(us['local_return'], -.1)
        self.assertAlmostEqual(us['fx_return'], -.05)
        self.assertAlmostEqual(us['krw_return'], -.145)
        self.assertAlmostEqual(us['contribution'], -.087)
        self.assertAlmostEqual(sum(h['contribution'] for h in row['holdings']), row['cumulative_return'])
        self.assertFalse({'quantity', 'price', 'value_krw', 'average_price'} & us.keys())
        json.dumps(report, allow_nan=False)

    def test_buy_and_hold_drift_and_window_reset(self):
        dates = month_ends(3)
        valued = snapshot(('005930', 'KRW', 25, 1), ('000660', 'KRW', 75, 1))
        prices = {'005930': daily_history(dates, [100, 200, 100, 200]),
                  '000660': daily_history(dates, [100, 100, 50, 25], ticker='000660.KS')}
        short, long = self.calculate(valued, prices)['historical_risk']
        # The 3m path is 100 -> 125 -> 62.5 -> 68.75. Its final monthly
        # gain (+10%) differs from the independently initialized 1m path.
        self.assertAlmostEqual(short['cumulative_return'], -.125)
        self.assertAlmostEqual(long['cumulative_return'], -.3125)
        self.assertAlmostEqual(long['max_drawdown'], -.5)
        self.assertEqual((long['peak_month'], long['trough_month']), ('2024-11', '2024-12'))
        self.assertEqual(long['worst_month'], '2024-12')
        self.assertAlmostEqual(long['worst_month_return'], -.5)
        self.assertIsNone(long['annualized_volatility'])

    def test_drawdown_attribution_uses_drifted_peak_weights_and_fx(self):
        dates = month_ends(3)
        valued = snapshot(('ACME', 'USD', 50, 1), ('005930', 'KRW', 50, 1))
        prices = {'ACME': daily_history(dates, [100, 200, 150, 150], currency='USD', ticker='ACME'),
                  '005930': daily_history(dates, [100, 100, 110, 110])}
        fx = daily_history(dates, [1000, 1000, 800, 800], fx=True, ticker=FX_SYMBOL)
        short, row = self.calculate(valued, prices, fx)['historical_risk']
        # The 3m path is 100 -> 150 -> 115 -> 115. Both assets gained over
        # the full period, yet one caused a large KRW loss after the peak.
        self.assertNotIn('drawdown', short)
        self.assertAlmostEqual(row['cumulative_return'], .15)
        self.assertAlmostEqual(row['max_drawdown'], -35 / 150)
        self.assertEqual((row['peak_month'], row['trough_month']), ('2024-11', '2024-12'))
        self.assertIsNone(row['drawdown']['recovery_month'])
        holdings = row['drawdown']['holdings']
        kr, us = holdings
        self.assertEqual((kr['symbol'], us['symbol']), ('005930', 'ACME'))
        self.assertAlmostEqual(us['peak_weight'], 2 / 3)
        self.assertAlmostEqual(us['krw_return'], -.4)
        self.assertAlmostEqual(us['contribution'], -40 / 150)
        self.assertAlmostEqual(kr['peak_weight'], 1 / 3)
        self.assertAlmostEqual(kr['krw_return'], .1)
        self.assertAlmostEqual(kr['contribution'], 5 / 150)
        self.assertAlmostEqual(sum(h['peak_weight'] for h in holdings), 1)
        self.assertAlmostEqual(sum(h['contribution'] for h in holdings), row['max_drawdown'])
        self.assertEqual(set(us), {'symbol', 'peak_weight', 'krw_return', 'contribution'})

    def test_first_recovery_belongs_to_the_selected_episode(self):
        dates = month_ends(6)
        # A high or drawdown repeated within floating-point tolerance counts
        # as equal. A recovery can occur even if the path ends below the peak.
        almost = math.nextafter(120, 0)
        for path, peak, trough, recovery in (
            ([100, 125, 100, 130, math.nextafter(104, 0), 104, 104], 1, 2, 3),
            ([100, 120, almost, 90, 90, math.nextafter(almost, 0), 119], 2, 3, 5),
            ([100, 110, 99, 111, 80, 99, 100], 3, 4, None),
        ):
            with self.subTest(path=path):
                history = daily_history(dates, path)
                row = self.calculate(snapshot(), {'005930': history})['historical_risk'][-1]
                self.assertEqual(row['peak_month'], dates[peak][:7])
                self.assertEqual(row['trough_month'], dates[trough][:7])
                self.assertEqual(row['drawdown']['recovery_month'],
                                 dates[recovery][:7] if recovery is not None else None)
                self.assertAlmostEqual(row['max_drawdown'], path[trough] / path[peak] - 1)
                self.assertAlmostEqual(row['drawdown']['holdings'][0]['contribution'], row['max_drawdown'])

    def test_volatility_uses_sample_estimator_and_full_year_minimum(self):
        prices = daily_history(month_ends(12), [100, 80] + [100] * 11)
        rows = self.calculate(snapshot(), {'005930': prices})['historical_risk']
        self.assertTrue(all(row['annualized_volatility'] is None for row in rows[:-1]))
        annual = rows[-1]
        # Monthly returns -20%, +25%, then ten zeros.
        expected = math.sqrt((.2 ** 2 + .25 ** 2 - .05 ** 2 / 12) / 11 * 12)
        self.assertAlmostEqual(annual['annualized_volatility'], expected)
        self.assertAlmostEqual(annual['max_drawdown'], -.2)
        self.assertEqual(annual['cumulative_return'], 0)
        self.assertEqual(annual['worst_month'], '2024-02')

    def test_all_horizons_cumulative_and_no_lookahead(self):
        history = synthetic_history(120)
        history['dates'].extend(['2025-02-01', '2025-02-28'])
        history['adjusted_closes'].extend([1e9, .01])
        rows = self.calculate(snapshot(), {'005930': history})['historical_risk']
        self.assertEqual([row['months'] for row in rows], [1, 3, 6, 12, 36, 60, 120])
        self.assertEqual(rows[-1]['start'], '2015-01')
        for row in rows:
            self.assertEqual(row['end'], '2025-01')
            self.assertAlmostEqual(row['cumulative_return'], 1.01 ** row['months'] - 1)
            self.assertEqual(row['max_drawdown'], 0)
            self.assertIsNone(row['peak_month'])
            self.assertIsNone(row['trough_month'])
            self.assertNotIn('drawdown', row)
            if row['months'] >= 12:
                self.assertAlmostEqual(row['annualized_volatility'], 0)

    def test_gap_in_fx_truncates_all_windows_and_missing_valuation_never_reweights(self):
        valued = snapshot(('005930', 'KRW', 80, 1), ('ACME', 'USD', 20, 1))
        prices = {'005930': synthetic_history(120),
                  'ACME': synthetic_history(120, currency='USD', ticker='ACME')}
        fx = synthetic_history(120, ticker=FX_SYMBOL, fx=True)
        fx['closes'][-6] = None
        rows = self.calculate(valued, prices, fx)['historical_risk']
        self.assertEqual([row['months'] for row in rows], [1, 3])
        self.assertEqual(self.calculate(valued, prices)['historical_risk'], [])
        self.assertEqual(self.calculate(valued, prices, {**fx, 'currency_inferred': True})['historical_risk'], [])
        wider = {**valued, 'total_portfolio_value_krw': '120'}
        self.assertEqual(self.calculate(wider, prices, fx)['historical_risk'], [])
        valued['positions'][0]['price_at'] = '2025-02-02T00:00:00+00:00'
        self.assertEqual(self.calculate(valued, prices, fx)['historical_risk'], [])

    def test_duplicate_symbols_and_placeholders_have_no_history(self):
        valued = snapshot()
        valued['positions'] *= 2
        valued['calculated_equity_value_krw'] = '200'
        result = self.calculate(valued, {'005930': synthetic_history(12)})
        self.assertEqual(result['historical_risk'], [])
        self.assertIn('중복', result['reason'])
        for status in ('pending', 'unavailable', 'disabled'):
            self.assertEqual(scenario_report(valued, REPORT_AT, status=status)['historical_risk'], [])

    def test_unrelated_series_and_overflowing_currency_attribution_are_withheld(self):
        valued = snapshot(('ACME', 'USD', 100, 1))
        dates = month_ends(1)
        prices = daily_history(dates, [100, 110], currency='USD', ticker='ACME')
        fx = daily_history(dates, [1000, 1100], fx=True, ticker=FX_SYMBOL)
        for asset, rates in (({**prices, 'symbol': 'OTHER'}, fx),
                             (prices, {**fx, 'symbol': 'JPY=X'})):
            result = self.calculate(valued, {'ACME': asset}, rates)
            self.assertEqual(result['historical_risk'], [])
            self.assertEqual(result['coverage_pct'], 0)
        # Individually impossible moves can offset to a finite KRW path.
        prices['adjusted_closes'] = [1e-180, 1e180]
        fx['closes'] = [1e180, 1e-180]
        result = self.calculate(valued, {'ACME': prices}, fx)
        self.assertEqual(result['historical_risk'], [])
        self.assertIn('계산 가능한 범위', result['reason'])
        json.dumps(result, allow_nan=False)

    def test_inferred_currency_stays_unverified_on_fresh_and_cached_prices(self):
        dates = [datetime.fromisoformat(d + 'T16:00:00+00:00').timestamp() for d in month_ends(1)]
        fetch = Mock(return_value={'chart': {'result': [{
            'timestamp': dates, 'meta': {'symbol': 'ACME', 'instrumentType': 'EQUITY'},
            'indicators': {'quote': [{'close': [100, 110]}], 'adjclose': [{'adjclose': [100, 110]}]},
        }]}})
        valued = snapshot(('ACME', 'USD', 100, 1))
        fx = synthetic_history(1, ticker=FX_SYMBOL, fx=True)
        with TemporaryDirectory() as directory:
            for cached in (False, True):
                series = get_price_history(
                    'ACME', market='NASDAQ', cache_dir=directory, fetch=fetch,
                    chart_range=TOTAL_RETURN_CHART_RANGE,
                    now=datetime(2025, 1, 31, 22, tzinfo=timezone.utc).timestamp())
                self.assertEqual(series['cached'], cached)
                self.assertEqual(series['currency'], 'USD')
                self.assertTrue(series['currency_inferred'])
                self.assertIn('추정', series['reason'])
                result = self.calculate(valued, {'ACME': series}, fx)
                self.assertEqual(result['historical_risk'], [])
                self.assertIn('추정', result['price_sources'][0]['reason'])
        fetch.assert_called_once()
