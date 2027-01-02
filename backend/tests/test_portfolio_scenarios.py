"""Deterministic scenario calculations, provider contracts and report integration."""
import json
import unittest
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import app
import server
from broker import Toss, value_snapshot
from common import NetworkError
from manual_portfolio import ManualInput, save_manual
from portfolio_scenarios import FX_SYMBOL, ScenarioSettings, calculate_scenarios, rolling_scenario
from price_history import (DEFAULT_CHART_RANGE, TOTAL_RETURN_CHART_RANGE, YAHOO_SOURCE,
                           PriceHistoryUnavailable, get_price_history)
from tests.test_agents_quality import M, P, Stub
from tests.test_research import FixtureModel, bundles
from tests.test_transfer import config, full

VALUATION_AT = '2025-02-01T00:00:00+00:00'
REPORT_AT = '2025-02-01T00:03:00+00:00'
SETTINGS = ScenarioSettings()


def month_ends(returns, end=date(2025, 1, 31)):
    end_index = end.year * 12 + end.month - 1
    result = []
    for index in range(end_index - returns, end_index + 1):
        year, month = divmod(index, 12)
        month += 1
        result.append(date(year, month, monthrange(year, month)[1]).isoformat())
    return result


def daily_history(dates, adjusted, *, currency='KRW', ticker='005930.KS', fx=False):
    return {'status': 'ok', 'source': YAHOO_SOURCE, 'dates': dates,
            'closes': list(adjusted) if fx else [100.0] * len(dates), 'volumes': None,
            'adjusted_closes': None if fx else adjusted, 'currency': currency,
            'instrument_type': 'CURRENCY' if fx else 'EQUITY', 'exchange_timezone': 'Europe/London' if fx else 'UTC',
            'yahoo_symbol': ticker, 'as_of': dates[-1], 'data_points': len(dates),
            'chart_range': TOTAL_RETURN_CHART_RANGE}


def synthetic_history(returns, monthly=1.01, **kwargs):
    return daily_history(month_ends(returns), [100 * monthly**i for i in range(returns + 1)], **kwargs)


def snapshot(*allocations, total=None):
    """Use the app's valuation, with deliberately different quantities and sizes."""
    allocations = allocations or [('005930', 'KRW', 100, 10)]
    valued = value_snapshot({
        'as_of': VALUATION_AT, 'scope': '합성 예제',
        'positions': [dict(symbol=symbol, name=symbol, currency=currency,
                           market='KOSPI' if currency == 'KRW' else 'NASDAQ',
                           quantity=str(qty), price=str(value / qty / (1000 if currency == 'USD' else 1)),
                           average_price='200', price_at=VALUATION_AT, price_source='사용자 입력')
                      for symbol, currency, value, qty in allocations],
        'fx': {'midRate': '1000', 'validFrom': VALUATION_AT},
    })
    valued['valuation_at'] = VALUATION_AT
    if total is not None:
        valued['total_portfolio_value_krw'] = str(total)
    return valued


class ScenarioCalculationTests(unittest.TestCase):
    def calculate(self, valued, prices, fx=None, settings=SETTINGS):
        return calculate_scenarios(valued, prices, fx, REPORT_AT, settings)

    def test_single_asset_compound_cagr_and_loss(self):
        for growth in (1.01, 0.99, 1.00):
            with self.subTest(growth=growth):
                report = self.calculate(snapshot(), {'005930': synthetic_history(180, growth)})
                self.assertEqual(report['status'], 'completed')
                self.assertEqual(report['coverage_pct'], 100)
                self.assertEqual(report['currency'], 'KRW')
                for row in report['horizons']:
                    self.assertEqual(row['return_basis'], 'cumulative' if row['months'] == 12 else 'cagr')
                    rolling = row['rolling']
                    self.assertEqual(rolling['sample_count'], 181 - row['months'])
                    for metric in ('median', 'p10', 'p90'):
                        self.assertAlmostEqual(rolling[metric], growth**12 - 1, places=12)
                    self.assertEqual(rolling['loss_frequency'], int(growth < 1))

    def test_legacy_distributions_are_projected_without_recalculating_returns(self):
        for observed, status in ((60, 'partial'), (34, 'unavailable'), (143, 'completed')):
            with self.subTest(observed=observed):
                report = self.calculate(snapshot(), {'005930': synthetic_history(observed)})
                legacy = {**report, 'version': 1, 'status': 'completed',
                          'settings': {**report['settings'], 'paths': 4000, 'seed': 2026},
                          'assumptions': ['몬테카를로 모의 결과'],
                          'horizons': [{**row, 'monte_carlo': {'status': 'ok'}} for row in report['horizons']]}
                projected = rolling_scenario(legacy)
                self.assertEqual(projected['status'], status)
                self.assertEqual(projected, report)
                self.assertEqual(legacy['version'], 1)

    def test_current_valuation_weights_drift_without_monthly_rebalancing(self):
        valued = snapshot(('005930', 'KRW', 25, 10), ('000660', 'KRW', 75, 1))
        dates = month_ends(12)
        prices = {'005930': daily_history(dates, [100, 200] + [400] * 11),
                  '000660': daily_history(dates, [100, 50] + [25] * 11)}
        settings = ScenarioSettings(min_rolling_windows=1)
        rolling = self.calculate(valued, prices, settings=settings)['horizons'][0]['rolling']
        self.assertAlmostEqual(rolling['median'], 0.25 * 4 + 0.75 * 0.25 - 1)
        self.assertEqual(rolling['loss_frequency'], 0)

    def test_distribution_uses_terminal_loss_and_interpolated_percentiles(self):
        history = daily_history(month_ends(13), [100] + [200] * 12 + [100])
        settings = ScenarioSettings(min_rolling_windows=2)
        rolling = self.calculate(snapshot(), {'005930': history}, settings=settings)['horizons'][0]['rolling']
        self.assertEqual(rolling['sample_count'], 2)
        self.assertEqual(rolling['loss_frequency'], 0.5)
        self.assertAlmostEqual(rolling['p10'], -0.35)
        self.assertAlmostEqual(rolling['median'], 0.25)
        self.assertAlmostEqual(rolling['p90'], 0.85)

    def test_completed_month_utc_cutoff_and_same_calendar_month_fx(self):
        dates = month_ends(12)
        # Different price and FX dates are accepted in the same completed month.
        fx_dates = [*dates[:-1], '2025-01-30', '2025-02-01', '2025-02-28']
        fx = daily_history(fx_dates, [1000] * 12 + [1200, 80, 90], ticker=FX_SYMBOL, fx=True)
        prices = daily_history([*dates, '2025-01-15', '2025-02-01', '2025-02-28'],
                               [100] * 12 + [110, 500, 500, 900], currency='USD', ticker='ACME')
        report = self.calculate(snapshot(('ACME', 'USD', 100, 1)), {'ACME': prices}, fx,
                                ScenarioSettings(min_rolling_windows=1))
        self.assertEqual(report['last_completed_month'], '2025-01')
        self.assertEqual((report['history_start'], report['history_end'], report['history_months']), ('2024-01', '2025-01', 12))
        self.assertEqual(report['price_sources'][0]['last_date'], '2025-01-31')
        self.assertEqual(report['fx_source']['last_date'], '2025-01-30')
        self.assertAlmostEqual(report['horizons'][0]['rolling']['median'], 1.1 * 1.2 - 1)

    def test_fx_report_timestamp_does_not_adopt_later_final_close(self):
        # Report time is during the midnight grace. Even if collection
        # returns Jan 31's final bar later, neither that bar nor Jan
        # 30 substituted as the endpoint can enter the scenario yet.
        dates = ["2024-12-31", "2025-01-30", "2025-01-31"]
        fx = daily_history(dates, [1000, 1100, 1400], ticker=FX_SYMBOL, fx=True)
        prices = daily_history(["2024-12-31", "2025-01-31"], [100, 110], currency="USD", ticker="ACME")
        valued = snapshot(("ACME", "USD", 100, 1))
        result = calculate_scenarios(valued, {"ACME": prices}, fx,
                                     "2025-02-01T00:01:00+00:00", SETTINGS)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["coverage_pct"], 0)
        self.assertEqual(result["fx_source"]["last_date"], "2024-12-31")
        self.assertIn("아직 런던 기준으로 완료되지 않았습니다", result["fx_source"]["reason"])
        self.assertEqual(result["historical_risk"], [])
        after = calculate_scenarios(valued, {"ACME": prices}, fx,
                                    "2025-02-01T00:02:00+00:00", SETTINGS)
        self.assertEqual(after["coverage_pct"], 100)
        self.assertEqual(after["fx_source"]["last_date"], "2025-01-31")
        self.assertAlmostEqual(after["historical_risk"][0]["cumulative_return"], 1.1 * 1.4 - 1)

    def test_fx_weekend_month_end_uses_completed_friday(self):
        # February 28 is Saturday; the last eligible weekday is Friday.
        # The March 1 UTC midnight grace does not block Friday's close.
        dates = ["2026-01-30", "2026-02-27"]
        fx = daily_history(dates, [1000, 1100], ticker=FX_SYMBOL, fx=True)
        prices = daily_history(dates, [100, 110], currency="USD", ticker="ACME")
        result = calculate_scenarios(snapshot(("ACME", "USD", 100, 1)), {"ACME": prices}, fx,
                                     "2026-03-01T00:01:00+00:00", SETTINGS)
        self.assertEqual(result["coverage_pct"], 100)
        self.assertEqual(result["fx_source"]["last_date"], "2026-02-27")
        self.assertAlmostEqual(result["historical_risk"][0]["cumulative_return"], 1.1 * 1.1 - 1)

    def test_fx_legacy_new_york_date_labels_are_not_accepted(self):
        fx = synthetic_history(180, ticker=FX_SYMBOL, fx=True)
        fx["exchange_timezone"] = "America/New_York"
        prices = synthetic_history(180, currency="USD", ticker="ACME")
        result = self.calculate(snapshot(("ACME", "USD", 100, 1)), {"ACME": prices}, fx)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("런던 기준 관측일", result["fx_source"]["reason"])

    def test_rolling_reproduces_the_same_distribution_for_fixed_history(self):
        prices = synthetic_history(60)
        prices['adjusted_closes'] = [100 + (i % 4) * 10 + i for i in range(61)]
        self.assertEqual(self.calculate(snapshot(), {'005930': prices}), self.calculate(snapshot(), {'005930': prices}))

    def test_rolling_boundaries_and_minimum_windows(self):
        for index, months in enumerate((12, 60, 120)):
            for observed, expected, count in ((months - 1, 'insufficient_history', 0),
                                               (months, 'insufficient_windows', 1),
                                               (months + 22, 'insufficient_windows', 23),
                                               (months + 23, 'ok', 24)):
                with self.subTest(horizon=months, observed=observed):
                    rolling = self.calculate(snapshot(), {'005930': synthetic_history(observed)})['horizons'][index]['rolling']
                    self.assertEqual(rolling['status'], expected)
                    self.assertEqual(rolling['sample_count'], count)
                    self.assertEqual('p10' in rolling, expected == 'ok')
                    self.assertEqual('loss_frequency' in rolling, expected == 'ok')

    def test_new_listing_caps_common_history_without_omitting_it(self):
        valued = snapshot(('005930', 'KRW', 60, 2), ('000660', 'KRW', 40, 1))
        report = self.calculate(valued, {'005930': synthetic_history(180), '000660': synthetic_history(5)})
        self.assertEqual(report['coverage_pct'], 100)
        self.assertEqual(report['history_months'], 5)
        self.assertIn('000660', report['history_limit'])
        self.assertTrue(all(row['rolling']['status'] == 'insufficient_history' for row in report['horizons']))

    def test_old_missing_price_or_fx_month_stops_the_common_history(self):
        dates = month_ends(80)
        missing = dates[-10]
        gapped = [day for day in dates if day != missing]
        valued = snapshot(('ACME', 'USD', 100, 1))
        for price_months, fx_months in ((dates, gapped), (gapped, dates)):
            with self.subTest(price_gap=price_months == gapped):
                prices = daily_history(price_months, [100] * len(price_months), currency='USD')
                fx = daily_history(fx_months, [1000] * len(fx_months), fx=True)
                report = self.calculate(valued, {'ACME': prices}, fx)
                self.assertEqual(report['history_months'], 8)
                self.assertEqual(report['coverage_pct'], 100)
                self.assertIn(missing[:7], report['history_limit'])

    def test_latest_fx_missing_blocks_all_horizons_without_reweighting(self):
        valued = snapshot(('005930', 'KRW', 60, 2), ('ACME', 'USD', 40, 1))
        dates = month_ends(150)
        fx = daily_history(dates[:-1], [1000] * 150, fx=True)
        report = self.calculate(valued, {'005930': synthetic_history(150),
                                        'ACME': synthetic_history(150, currency='USD')}, fx)
        self.assertEqual(report['coverage_pct'], 60)
        self.assertIn('2025-01', report['fx_source']['reason'])
        self.assertEqual(report['status'], 'unavailable')
        self.assertTrue(all(row['rolling']['status'] == 'unavailable' for row in report['horizons']))

    def test_incomplete_or_unverified_valuation_cannot_be_renormalized(self):
        prices = {'005930': synthetic_history(180)}
        omitted = self.calculate(snapshot(('005930', 'KRW', 60, 1), total=100), prices)
        self.assertEqual(omitted['coverage_pct'], 60)
        self.assertIn('전체 평가금액이 일치하지 않습니다', omitted['history_limit'])
        for kind, market, reason in (('cash', 'UNKNOWN', '현금'), ('company', 'UNLISTED', '상장')):
            with self.subTest(kind=kind):
                valued = snapshot(('005930', 'KRW', 60, 1), ('OTHER', 'KRW', 40, 1))
                valued['positions'][1].update(asset_type=kind, market=market)
                report = self.calculate(valued, prices)
                self.assertEqual(report['coverage_pct'], 60)
                self.assertEqual(report['status'], 'unavailable')
                self.assertIn(reason, report['price_sources'][1]['reason'])
        zero = snapshot(('005930', 'KRW', 60, 1), ('OTHER', 'KRW', 0, 1))
        report = self.calculate(zero, prices)
        self.assertIsNone(report['coverage_pct'])
        self.assertEqual(report['status'], 'unavailable')

    def test_adjusted_month_end_gap_and_incomplete_month_end_are_unusable(self):
        dates = month_ends(150)
        for final_dates, final_levels in ((['2025-01-29', '2025-01-31'], [100, None]),
                                         (['2025-01-12'], [100])):
            with self.subTest(final_dates=final_dates):
                valid = daily_history(dates[:-1] + final_dates, [100] * 150 + final_levels)
                report = self.calculate(snapshot(), {'005930': valid})
                self.assertEqual(report['coverage_pct'], 0)
                self.assertIn('조정종가 월말 관측 누락 (2025-01)', report['price_sources'][0]['reason'])

    def test_unadjusted_alternate_or_mismatched_currency_cannot_supply_total_returns(self):
        for change in ({'source': '사용자 CSV'}, {'adjusted_closes': None},
                       {'currency': 'USD'}, {'exchange_timezone': None}):
            with self.subTest(change=change):
                report = self.calculate(snapshot(), {'005930': {**synthetic_history(150), **change}})
                self.assertEqual(report['status'], 'unavailable')
                self.assertIsNotNone(report['price_sources'][0]['reason'])


class ScenarioPriceHistoryTests(unittest.TestCase):
    def test_chart_adjustments_follow_the_same_dates_and_survive_cache(self):
        def epoch(day, hour):
            return datetime(2025, 1, day, hour, tzinfo=timezone.utc).timestamp()
        chart = {'chart': {'result': [{
            'meta': {'exchangeTimezoneName': 'America/New_York', 'currency': 'USD', 'instrumentType': 'ETF'},
            'timestamp': [epoch(3, 21), epoch(3, 1), epoch(3, 17), epoch(4, 21)],
            'indicators': {'quote': [{'close': [105, 100, 102, 106]}],
                           'adjclose': [{'adjclose': [52.5, 50, 51, None]}]},
        }]}}
        fetch = Mock(return_value=chart)
        with TemporaryDirectory() as directory:
            args = {'chart_range': TOTAL_RETURN_CHART_RANGE, 'cache_dir': directory, 'fetch': fetch, 'now': epoch(7, 22)}
            first = get_price_history('ACME', **args)
            second = get_price_history('ACME', **args)
        self.assertEqual(first['dates'], ['2025-01-02', '2025-01-03', '2025-01-04'])
        self.assertEqual(first['closes'], [100, 105, 106])
        self.assertEqual(first['adjusted_closes'], [50, 52.5, None])
        for key in ('adjusted_closes', 'currency', 'instrument_type', 'exchange_timezone'):
            self.assertEqual(first[key], second[key])
        self.assertTrue(second['cached'])
        fetch.assert_called_once()

    def test_extended_429_keeps_technical_alternative_without_retrying_yahoo(self):
        fetch = Mock(side_effect=PriceHistoryUnavailable('HTTP 429'))
        alternative = {'dates': [datetime.now(timezone.utc).date().isoformat()], 'closes': [100], 'volumes': None}
        with TemporaryDirectory() as directory, patch('price_history.fetch_alternate', return_value=alternative):
            history = get_price_history('005930', yahoo_symbol='005930.KS', cache_dir=directory,
                                        chart_range=TOTAL_RETURN_CHART_RANGE, technical_fallback=True, fetch=fetch)
        fetch.assert_called_once()
        self.assertEqual(history['status'], 'ok')
        self.assertEqual(history['chart_range'], DEFAULT_CHART_RANGE)
        self.assertEqual(history['extended_history_reason'], 'HTTP 429')
        self.assertNotIn('adjusted_closes', history)


class ScenarioReportTests(unittest.TestCase):
    def test_yahoo_outage_recovers_rolling_from_local_adjusted_and_fx_csv(self):
        imports = self.output / 'rolling_history_imports'
        imports.mkdir()
        files = (('ACME', 'USD', 'America/New_York', 'dividend_split_adjusted', 100, 1.01),
                 (FX_SYMBOL, 'KRW', 'Europe/London', 'usdkrw_close', 1000, 1))
        for symbol, currency, zone, basis, value, growth in files:
            rows = ['date,close,symbol,currency,timezone,basis']
            for i, value_date in enumerate(month_ends(180)):
                day = date.fromisoformat(value_date)
                while day.weekday() >= 5:
                    day -= timedelta(days=1)
                rows.append(f'{day},{value * growth ** i},{symbol},{currency},{zone},{basis}')
            (imports / f'{symbol}.csv').write_text('\n'.join(rows) + '\n', encoding='utf-8')
        outage = {'status': 'missing', 'reason': 'HTTP 429'}
        with (patch.dict('os.environ', {'EQUITY_DATA_DIR': str(self.output)}),
              patch('price_history.get_price_history', return_value=outage)):
            path = app.analyze_cycle(Stub(), snapshot(('ACME', 'USD', 100, 1)), config(), self.output)
            scenario = json.loads(path.with_suffix('.json').read_text())['portfolio_scenarios']
            self.assertEqual(scenario['status'], 'completed')
            self.assertEqual(scenario['coverage_pct'], 100)
            self.assertEqual(scenario['fx_source']['source'], '사용자 롤링 CSV')
            self.assertEqual(scenario['price_sources'][0]['source'], '사용자 롤링 CSV')
            self.assertIn('| 5년 연환산(CAGR) | 중앙값 12.68%', path.read_text())
            file = imports / 'ACME.csv'
            file.write_text(file.read_text().replace('dividend_split_adjusted', 'raw'), encoding='utf-8')
            broken = app.analyze_cycle(Stub(), snapshot(('ACME', 'USD', 100, 1)), config(), self.output)
            bad = json.loads(broken.with_suffix('.json').read_text())['portfolio_scenarios']
            self.assertEqual(bad['coverage_pct'], 0)
            self.assertIn('가격 기준 불일치', bad['price_sources'][0]['reason'])

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name)
        for mock in (
            patch('app.Model', return_value=Stub()),
            patch.object(Toss, '__init__', side_effect=AssertionError('Toss should not be used')),
            patch('research_runtime.portfolio_bundle', return_value={'sources': [P], 'warnings': []}),
            patch('research_runtime.macro_bundle', return_value={'sources': [M], 'warnings': []}),
            patch('broker.now', return_value=VALUATION_AT),
            patch('research_runtime.now', return_value=REPORT_AT),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_manual_report_shares_history_with_technical_and_renders_structured_values(self):
        form = ManualInput.model_validate({
            'positions': [{'symbol': '005930', 'market': 'KOSPI', 'quantity': 1, 'price': 60000},
                          {'symbol': 'ACME', 'market': 'NASDAQ', 'quantity': 1, 'price': 40}],
            'usd_krw': 1000, 'quote_at': VALUATION_AT,
        })
        with patch('manual_portfolio.now', return_value=VALUATION_AT):
            envelope = save_manual(self.output, form, None)
        holdings = self.output / 'manual' / 'portfolio.json'
        priced = {'005930': synthetic_history(180), 'ACME': synthetic_history(180, currency='USD', ticker='ACME'),
                  FX_SYMBOL: synthetic_history(180, 1.0, ticker=FX_SYMBOL, fx=True)}

        with patch('price_history.get_price_history', side_effect=lambda symbol, **_: priced[symbol]) as collect:
            app.live(config(), self.output, False, False, source_mode='cached',
                     holdings=holdings, skip_price_refresh=True)
        packet = json.loads(next((self.output / 'reports').glob('*.json')).read_text())
        raw = packet['portfolio_scenarios']
        self.assertEqual(raw['coverage_pct'], 100)
        self.assertEqual(raw['status'], 'completed')
        self.assertEqual(packet['portfolio_context']['holdings_source'], 'manual')
        self.assertEqual(raw['snapshot_as_of'], envelope['snapshot']['as_of'])
        self.assertEqual([call.args[0] for call in collect.call_args_list], ['005930', 'ACME', FX_SYMBOL])
        self.assertTrue(all(call.kwargs['chart_range'] == TOTAL_RETURN_CHART_RANGE for call in collect.call_args_list))
        self.assertLess(packet['technical_analysis']['005930']['data_points'], raw['history_months'])
        self.assertEqual(server.report(packet)['portfolio_scenarios'], raw)
        text = (self.output / 'latest_report.md').read_text()
        self.assertLess(text.index('## 최종 종합 분석'), text.index('### 포트폴리오 과거 롤링 시뮬레이션'))
        self.assertLess(text.index('### 포트폴리오 과거 롤링 시뮬레이션'), text.index('## 에이전트 1'))
        self.assertIn('| 10년 연환산(CAGR) | 중앙값 12.68%', text)
        self.assertIn('과거 구간 중 손실 비율', text)

    def test_price_failure_saves_partial_existing_report_and_explains_unavailability(self):
        source = self.output / 'frozen_portfolio.json'
        raw = full()
        raw['as_of'] = raw['positions'][0]['price_at'] = raw['fx']['validFrom'] = VALUATION_AT
        source.write_text(json.dumps(raw), encoding='utf-8')
        with patch('price_history.get_price_history', side_effect=NetworkError(503)):
            app.live(config(), self.output, False, False, source_mode='cached', skip_price_refresh=True)
        packet = json.loads(next((self.output / 'reports').glob('*.json')).read_text())
        # Research stages pass, but technical analysis has no price
        # history: the saved report is partial, not complete.
        self.assertFalse(server.report(packet)['complete'])
        self.assertTrue(packet['partial_reasons'])
        self.assertTrue(all(packet[role]['status'] == 'ok' for role in ('portfolio', 'macro', 'synthesis')))
        self.assertEqual(packet['portfolio_scenarios']['status'], 'unavailable')
        self.assertIn('가격 공급 조회 실패 (NetworkError)', packet['portfolio_scenarios']['price_sources'][0]['reason'])
        text = (self.output / 'latest_report.md').read_text()
        self.assertIn('가격 공급 조회 실패 (NetworkError)', text)
        self.assertIn('| 1년 누적 | 계산 불가 |', text)

    def test_disabled_scenario_keeps_short_technical_path(self):
        valued = snapshot(('ACME', 'USD', 100, 1))
        with patch('price_history.get_price_history', return_value={'status': 'missing', 'reason': 'fixture'}) as get:
            path = app.analyze_cycle(Stub(), valued, {**config(), 'portfolio_scenarios': {'enabled': False}}, self.output)
        packet = json.loads(path.with_suffix('.json').read_text())
        # Scenario disabled by choice, but technical analysis is missing,
        # so the report is partial with the reason recorded.
        self.assertFalse(packet['complete'])
        self.assertTrue(any('fixture' in reason for reason in packet['partial_reasons']))
        self.assertEqual(packet['portfolio_scenarios']['status'], 'disabled')
        self.assertIn('설정에서 시나리오를 껐습니다', path.read_text())
        get.assert_called_once()
        self.assertNotIn('chart_range', get.call_args.kwargs)

    def test_old_saved_report_loads_without_the_optional_section(self):
        app.demo(self.output)
        with patch.object(server, 'DATA', self.output):
            report = server.current_workspace()['report']
        self.assertTrue(report['complete'])
        self.assertNotIn('portfolio_scenarios', report)

    def test_deep_report_puts_scenarios_after_overview_before_detailed_research(self):
        _, portfolio, macro = bundles()
        valued = snapshot(('TEST', 'USD', 100, 1))
        histories = {'TEST': synthetic_history(180, currency='USD', ticker='TEST'),
                     FX_SYMBOL: synthetic_history(180, 1.0, ticker=FX_SYMBOL, fx=True)}
        with (
            patch('research_runtime.portfolio_bundle', return_value=portfolio),
            patch('research_runtime.macro_bundle', return_value=macro),
            patch('price_history.get_price_history', side_effect=lambda symbol, **_: histories[symbol]),
        ):
            path = app.analyze_cycle(FixtureModel(), valued, config(), self.output)
        text = path.read_text()
        self.assertIn('공시 기반 심층 리서치', text)
        self.assertLess(text.index('분석 단계'), text.index('## 포트폴리오 과거 롤링 시뮬레이션'))
        self.assertLess(text.index('## 포트폴리오 과거 롤링 시뮬레이션'), text.index('## 전회 대비 새 공시'))
        self.assertIn('| 5년 연환산(CAGR) | 중앙값 12.68%', text)

    def test_calculation_failure_does_not_discard_technical_results(self):
        days = ['2025-01-' + str(day).zfill(2) for day in range(1, 28)]
        history = daily_history(days, [100] * len(days), currency='USD', ticker='ACME')
        with (
            patch('price_history.get_price_history', return_value=history),
            patch('research_runtime.calculate_scenarios', side_effect=ArithmeticError),
        ):
            path = app.analyze_cycle(Stub(), snapshot(('ACME', 'USD', 100, 1)), config(), self.output)
        packet = json.loads(path.with_suffix('.json').read_text())
        self.assertTrue(packet['complete'])
        self.assertEqual(packet['technical_analysis']['ACME']['status'], 'ok')
        self.assertIn('시나리오 계산 실패 (ArithmeticError)', packet['portfolio_scenarios']['reason'])

    def test_noncanonical_symbol_override_does_not_price_a_proxy(self):
        settings = {**config(), 'yahoo_overrides': {'ACME': 'SPY'}}
        history = synthetic_history(180, currency='USD', ticker='SPY')
        with patch('price_history.get_price_history', return_value=history) as get:
            path = app.analyze_cycle(Stub(), snapshot(('ACME', 'USD', 100, 1)), settings, self.output)
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs['yahoo_symbol'], 'SPY')
        packet = json.loads(path.with_suffix('.json').read_text())
        self.assertTrue(packet['complete'])
        self.assertEqual(packet['portfolio_scenarios']['status'], 'unavailable')
        self.assertIn('동일한 상품인지 검증할 수 없습니다', packet['portfolio_scenarios']['price_sources'][0]['reason'])
