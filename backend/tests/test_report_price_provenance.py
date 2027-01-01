"""Regression for quote endpoint outage without confusing manual and daily prices."""
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import app
import server
from manual_portfolio import ManualInput, save_manual
from common import evidence
from unittest.mock import patch

from broker import value_snapshot
from common import NetworkError, now
from price_history_sources import (NAVER_US, NAVER_KR, NASDAQ,
                                   fetch_completed_close_quote,
                                   reset_channel_circuits)
from research_runtime import refresh_public_prices
from tests.test_transfer import config, full


class ReportPriceProvenanceTests(TestCase):
    def setUp(self):
        # Process-wide alternate-channel circuit breaker: do not inherit
        # a 409/timeout rest recorded by an earlier test in this process.
        reset_channel_circuits()
        self.addCleanup(reset_channel_circuits)

    def test_daily_close_fallback_uses_independent_nasdaq_endpoint_and_regular_session(self):
        moment = datetime(2026, 6, 30, 18, tzinfo=timezone.utc)  # US regular session open
        series = {'dates': ['2026-06-29'], 'closes': [120], 'currency': 'USD'}
        with patch('price_history_sources.fetch_alternate',
                   side_effect=[NetworkError(409), series]) as fetch:
            item = fetch_completed_close_quote('ACME', 'ACME', 'NASDAQ', 'company', now=moment)
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [NAVER_US, NASDAQ])
        self.assertEqual(item['provider'], NASDAQ)
        self.assertEqual(item['observed_at'], '2026-06-29T20:00:00+00:00')
        self.assertEqual(item['session_date'], '2026-06-29')
        self.assertEqual(item['price'], '120')

    def test_korean_intraday_and_wrong_currency_close_are_not_adopted(self):
        moment = datetime(2026, 6, 30, 4, tzinfo=timezone.utc)  # 13:00 Seoul
        for series in ({'dates': ['2026-06-30'], 'closes': [120], 'currency': 'KRW'},
                       {'dates': ['2026-06-29'], 'closes': [120], 'currency': 'USD'}):
            with patch('price_history_sources.fetch_alternate', return_value=series) as fetch:
                with self.assertRaises(ValueError):
                    fetch_completed_close_quote('005930', '005930.KS', 'KOSPI', 'company', now=moment)
                self.assertEqual(fetch.call_args.args[0], NAVER_KR)

    def test_manual_timestamp_does_not_imply_market_verification(self):
        original = full()
        original['positions'][0].update(price_source='사용자 입력', price_at=now())
        original['fx'].update(source='사용자 입력', validFrom=now(),
                              validUntil='2099-12-31T00:00:00+00:00')
        out = value_snapshot(original)
        self.assertIn('시장 시세 미검증', out['positions'][0]['price_quality'])
        self.assertTrue(any('원화 환산은 참고치' in x for x in out['warnings']))

    def test_daily_close_fallback_does_not_overwrite_newer_manual_quote(self):
        original = full()
        original['positions'][0].update(price_source='사용자 입력', price_at=now())
        older = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        close = {'provider': NASDAQ, 'url': 'https://www.nasdaq.com/market-activity/stocks/acme/historical',
                 'observed_at': older, 'session_date': older[:10], 'price': '120', 'currency': 'USD'}
        with patch('research_runtime.yahoo', return_value=([], ['HTTP 429'])), \
                patch('research_runtime.fetch_completed_close_quote', return_value=close), \
                patch('research_runtime.fetch_ecb_usd_krw',
                      side_effect=NetworkError(503)), \
                patch.dict(os.environ):
            os.environ.pop('FRED_API_KEY', None)
            out = value_snapshot(refresh_public_prices(original, config()))
        self.assertEqual(out['positions'][0]['price'], original['positions'][0]['price'])
        self.assertEqual(out['positions'][0]['price_at'], original['positions'][0]['price_at'])
        self.assertEqual(out['positions'][0]['price_refresh_status'], 'failed')
        self.assertIn('갱신 실패', out['positions'][0]['price_quality'])
        self.assertEqual(out['fx_refresh_status'], 'failed')

    def test_manual_korean_report_completes_despite_supplemental_provider_outages(self):
        from market_sessions import SEOUL, SESSION_CLOSE_GRACE_SECONDS, last_completed_session, session_close_epoch
        from tests.test_diagnostic_classification import EmptySynthesisModel

        symbols = ('000660', '005930')
        form = ManualInput(positions=[dict(symbol=symbol, market='KOSPI', quantity=1, price=50)
                                      for symbol in symbols], quote_at=now())
        day = last_completed_session(SEOUL)
        close_at = session_close_epoch(SEOUL, day) - SESSION_CLOSE_GRACE_SECONDS
        closes = {symbol: {'provider': '네이버페이 증권',
                           'url': f'https://m.stock.naver.com/domestic/stock/{symbol}/total',
                           'observed_at': datetime.fromtimestamp(close_at, timezone.utc).isoformat(),
                           'session_date': day.isoformat(), 'price': '120', 'currency': 'KRW',
                           'fresh': True, 'fetched_at': now()} for symbol in symbols}
        official = [evidence('DART', f'{symbol} 실적', 'https://dart.fss.or.kr/' + symbol,
                             '매출 100 USD', now(), kind='financial', symbols=[symbol], primary=True)
                    for symbol in symbols]
        dossiers = {symbol: dict(symbol=symbol, asset_type='company', sector='general', records=[], metrics=[],
                                 warnings=[], source_ids=[source['id']])
                    for symbol, source in zip(symbols, official)}
        macro_source = evidence('FRED', '금리 관측', 'https://fred.stlouisfed.org/series/DGS10',
                                '가상의 금리 관측 자료이며 실제 데이터 아님', now(), kind='indicator', quality='최근 관측')
        hsi_gap = ('^HSI: 수집 실패 (Yahoo Finance ^HSI: Yahoo 공급처 회로차단 중 (HTTP 429) · '
                   '^HSI: Yahoo RSS 뉴스 실패 (HTTP 429))')
        dates = [(day - timedelta(days=n)).isoformat() for n in range(220, -1, -1)]
        history = {'status': 'ok', 'closes': [110 + n / 10 for n in range(len(dates))], 'dates': dates,
                   'data_points': len(dates), 'as_of': dates[-1]}

        def yahoo_news(symbol, **_kwargs):
            return [], [f'{symbol}: Yahoo RSS 뉴스 실패 (HTTP 429; 공급처 회로차단 중)']

        settings = {**config(), 'portfolio_scenarios': {'enabled': False}}
        with TemporaryDirectory() as temp:
            root = Path(temp)
            envelope = save_manual(root, form, None)
            raw = envelope['snapshot']
            with patch('research_runtime.yahoo', return_value=([], [])), \
                    patch('research_runtime.fetch_completed_close_quote', side_effect=lambda symbol, *_: closes[symbol]), \
                    patch('collectors.yahoo', side_effect=yahoo_news), \
                    patch('collectors.gdelt_news', side_effect=NetworkError(429)), \
                    patch('official_sources.collect_official', return_value={
                        'sources': official, 'dossiers': dossiers, 'warnings': []}), \
                    patch('research_runtime.macro_bundle', return_value={'sources': [macro_source], 'warnings': [hsi_gap]}), \
                    patch('price_history.get_price_history', return_value=history):
                valued = value_snapshot(refresh_public_prices(raw, settings))
                path = app.analyze_cycle(EmptySynthesisModel(), valued, settings, root)
            result = json.loads(path.with_suffix('.json').read_text())
            self.assertEqual([row['price'] for row in valued['positions']], ['120', '120'])
            self.assertEqual(json.loads((root / 'manual' / 'portfolio.json').read_text()), envelope)
            self.assertTrue(result['complete'], result['partial_reasons'])
            self.assertTrue(server.report(result)['complete'])
            self.assertIn('보조 거시 지표 미확보', path.read_text())
            self.assertIn('GDELT 대체도 확보 못함', path.read_text())
            result['missing_items'].insert(0, {'section': 'collection_macro', 'reason': hsi_gap})
            reread = server.report(result)
            checklist_slots = [row for row in reread['missing_items_detail']
                               if row['field'] == 'report' and row.get('section') == 'coverage']
            self.assertTrue(checklist_slots)
            for row in checklist_slots:
                self.assertEqual(reread['missing_items'][row['index']], f"{row['symbol']}: {row['reason']}")

    def test_newer_daily_close_has_own_provenance_never_live_quote(self):
        original = full()
        original['positions'][0]['price_at'] = '2020-01-01T00:00:00+00:00'
        close = {'provider': NASDAQ, 'url': 'https://www.nasdaq.com/market-activity/stocks/acme/historical',
                 'observed_at': now(), 'session_date': '2026-06-29', 'price': '120', 'currency': 'USD'}
        with patch('research_runtime.yahoo', return_value=([], ['HTTP 429'])), \
                patch('research_runtime.fetch_completed_close_quote', return_value=close), \
                patch('research_runtime.fetch_ecb_usd_krw',
                      side_effect=NetworkError(503)), \
                patch.dict(os.environ):
            os.environ.pop('FRED_API_KEY', None)
            out = value_snapshot(refresh_public_prices(original, config()))
        self.assertEqual(out['positions'][0]['price'], '120')
        self.assertEqual(out['positions'][0]['price_refresh_status'], 'completed_close')
        self.assertEqual(out['positions'][0]['price_quality'], '완료 일봉 종가 참고치')
        self.assertIn('Nasdaq', out['positions'][0]['price_source'])
        self.assertTrue(any('실제 체결시각 미제공' in x for x in out['warnings']))

    def test_manual_analysis_entry_recalculates_total_with_public_prices_and_fx(self):
        at = now()
        form = ManualInput(positions=[dict(symbol='ACME', market='NASDAQ', quantity=3, price=50),
                                      dict(symbol='005930', market='KOSPI', quantity=2, price=300)],
                           usd_krw=1000)
        prices = {'ACME': ('USD', 100), '005930.KS': ('KRW', 500), 'KRW=X': ('KRW', 1400)}
        def fake_yahoo(symbol, *args, **kwargs):
            currency, price = prices[symbol]
            return [evidence('Yahoo Finance', symbol, 'https://finance.yahoo.com/',
                             {'regularMarketPrice': price, 'currency': currency},
                             at, kind='quote', structured=True)], []
        with TemporaryDirectory() as temp:
            root = Path(temp)
            envelope = save_manual(root, form, None)
            holdings = root / 'manual' / 'portfolio.json'
            output = root / 'manual' / envelope['checksum']
            with patch('research_runtime.yahoo', side_effect=fake_yahoo), \
                    patch('app.Model'), patch('app.analyze_cycle', return_value='fixture') as analysis:
                app.live(config(), output, False, False, source_mode='cached', holdings=str(holdings))
            valued = analysis.call_args.args[1]
            stored = json.loads((output / 'latest_portfolio.json').read_text())
            api = server.snapshot(stored)
            self.assertEqual(valued['calculated_equity_value_krw'], '421000')
            self.assertEqual(stored['calculated_equity_value_krw'], '421000')
            self.assertEqual(api['calculated_equity_value_krw'], 421000)
            self.assertEqual(api['fx']['midRate'], 1400)
            self.assertEqual(api['valuation_status'], 'recent_market_quotes')
            self.assertEqual(api['positions'][0]['quantity'], 3)
            self.assertAlmostEqual(api['positions'][0]['weight_pct'], 420000 / 421000 * 100)
            self.assertEqual(json.loads(holdings.read_text()), envelope)

    def test_unnamed_foreign_history_does_not_overwrite_valuation(self):
        moment = datetime(2026, 6, 30, 18, tzinfo=timezone.utc)
        series = {'dates': ['2026-06-29'], 'closes': [120], 'currency': 'USD'}
        with patch('price_history_sources.fetch_alternate',
                   side_effect=[series, NetworkError(403)]):
            with self.assertRaises(ValueError):
                fetch_completed_close_quote('ACME', 'ACME', 'NASDAQ', 'company', now=moment)

    def test_unknown_sources_and_future_fx_cannot_claim_market_valuation(self):
        sample = full()
        sample['positions'][0].update(price_source='unknown', price_at=now())
        sample['fx'].update(validFrom=now(), validUntil='2099-01-01T00:00:00+00:00', source='')
        self.assertEqual(value_snapshot(sample)['valuation_status'], 'reference_only')
        sample['positions'][0]['price_source'] = 'Toss REST'
        sample['fx'].update(source='Toss REST USD/KRW', validFrom='2098-01-01T00:00:00+00:00')
        self.assertEqual(value_snapshot(sample)['valuation_status'], 'reference_only')
        sample['fx']['validFrom'] = now()
        sample['positions'][0]['price'] = '0'
        self.assertEqual(value_snapshot(sample)['valuation_status'], 'reference_only')

    def test_import_cannot_elevate_manual_or_arbitrary_quote_provenance(self):
        sample = full()
        sample['positions'][0].update(price_source='사용자 입력', price_at=now())
        sample['fx'].update(source='사용자 입력', validFrom=now(), validUntil='2099-01-01T00:00:00+00:00')
        raw = value_snapshot(sample)
        raw['valuation_status'] = 'recent_market_quotes'
        raw['positions'][0]['price_quality'] = '최근 관측'
        self.assertEqual(server.snapshot(raw)['valuation_status'], 'reference_only')
        raw['positions'][0]['price_source'] = 'Toss REST'
        raw['fx']['source'] = 'Toss REST USD/KRW'
        self.assertEqual(server.snapshot(raw, imported=True)['valuation_status'], 'reference_only')

    def test_yahoo_quote_without_identity_is_not_accepted(self):
        from collectors import _yahoo_fetch
        raw = {'chart': {'result': [{'meta': {'regularMarketPrice': 1400,
                  'currency': 'KRW', 'regularMarketTime': int(datetime.now(timezone.utc).timestamp())}}]}}
        with patch('collectors.request', return_value=raw):
            items, warnings = _yahoo_fetch('KRW=X', 0)
        self.assertFalse(items)
        self.assertTrue(warnings)

    def test_only_verified_recovered_quote_warning_is_removed(self):
        from collectors import _try_naver_quote
        quote = {'provider': NAVER_US, 'url': 'https://m.stock.naver.com/worldstock/stock/ACME/total',
                 'price': '120', 'observed_at': now(), 'currency': 'USD'}
        warnings = ['ACME: Yahoo chart 시세 실패 (HTTP 429)', 'ACME: Yahoo RSS 뉴스 실패 (HTTP 429)']
        with patch('collectors.fetch_naver_quote', return_value=quote):
            items, remaining = _try_naver_quote('ACME', 'NASDAQ', [], warnings)
        self.assertIn('Yahoo chart 시세 실패', items[0]['fallback_reason'])
        self.assertTrue(any('Yahoo RSS 뉴스 실패' in item for item in remaining))
        self.assertFalse(any('Yahoo chart 시세 실패' in item for item in remaining))
        self.assertIn('ACME: Yahoo 시세 대체 확보 · 네이버페이 증권(미국)', remaining)
        quote['observed_at'] = '2020-01-01T00:00:00+00:00'
        with patch('collectors.fetch_naver_quote', return_value=quote):
            _, remaining = _try_naver_quote('ACME', 'NASDAQ', [], warnings)
        self.assertTrue(all(item in remaining for item in warnings))

    def test_circuit_open_separates_unresolved_news_from_quote_stage(self):
        from collectors import _run_yahoo_worker
        with patch('collectors.provider_gate.cooldown_remaining', return_value=60):
            _, quote_only = _run_yahoo_worker('ACME', 0)
            _, both = _run_yahoo_worker('ACME', 8)
            _, news_only = _run_yahoo_worker('ACME', 8, news_only=True)
        self.assertEqual(len(quote_only), 1)
        self.assertEqual(len(news_only), 1)
        self.assertIn('RSS 뉴스 실패', news_only[0])
        self.assertIn('RSS 뉴스 실패', both[1])
        self.assertNotIn('대체 출처', news_only[0])

    def test_price_and_technical_missing_expected_symbol_never_mark_completed(self):
        from research_runtime import build_section_status
        report = {'technical_analysis': {'ACME': {'status': 'ok'}},
                  'price_history_status': {'ACME': {'status': 'ok'}}}
        sections = build_section_status(report, expected_symbols=['ACME', 'TEST'])['sections']
        self.assertEqual(sections['technical_analysis']['status'], 'partial')
        self.assertEqual(sections['technical_analysis']['missing_symbols'], ['TEST'])
        self.assertEqual(sections['price_history']['status'], 'partial')
        self.assertEqual(sections['price_history']['missing_symbols'], ['TEST'])

    def test_empty_or_invalid_price_map_is_missing_for_expected_symbols(self):
        from research_runtime import build_section_status
        for mapping in ({}, {'ACME': 'invalid'}):
            report = {'technical_analysis': {'ACME': {'status': 'ok'}}, 'price_history_status': mapping}
            sections = build_section_status(report, expected_symbols=['ACME'])['sections']
            self.assertEqual(sections['price_history']['status'], 'failed')
            self.assertEqual(sections['price_history']['missing_symbols'], ['ACME'])

    def test_bundle_does_not_fabricate_external_source_from_unknown_valuation(self):
        from collectors import portfolio_bundle
        for source in ('custom', '사용자 입력', 'Toss garbage', 'Yahoo Finance'):
            sample = full()
            sample['positions'][0]['price_source'] = source
            with patch('collectors.yahoo', return_value=([], [])), \
                    patch('official_sources.collect_official', return_value={'sources': [], 'warnings': [], 'dossiers': {}}) as collect:
                output = portfolio_bundle(value_snapshot(sample), config())
            self.assertFalse(output['sources'], msg=source)
            collect.assert_called_once()

    def test_bundle_preserves_named_toss_and_public_close_reference(self):
        from collectors import portfolio_bundle
        values = [('Toss REST', None, 'Toss Securities · 관측 시각 기준'),
                  ('Nasdaq · 2026-06-29 완료 일봉 종가 참고치 · 저장 수량 기준',
                   'https://www.nasdaq.com/market-activity/stocks/acme/historical', 'Nasdaq')]
        for source, url, provider in values:
            sample = full()
            sample['positions'][0].update(price_source=source, price_url=url)
            with patch('collectors.yahoo', return_value=([], [])), \
                    patch('official_sources.collect_official', return_value={'sources': [], 'warnings': [], 'dossiers': {}}):
                output = portfolio_bundle(value_snapshot(sample), config())
            self.assertEqual(output['sources'][0]['provider'], provider)
            if provider == 'Nasdaq':
                self.assertIn('완료 일봉 종가', output['sources'][0]['content_scope'])

    def test_cached_toss_failed_refresh_cannot_claim_current_cached_values(self):
        from holdings_cache import CachedToss
        sample = full()
        at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        sample['positions'][0]['price_at'] = at
        sample['fx'].update(source='Toss REST USD/KRW', validFrom=at, validUntil='2099-01-01T00:00:00+00:00')
        sample['snapshot_warnings'] = []
        self.assertEqual(value_snapshot(sample)['valuation_status'], 'recent_market_quotes')
        with TemporaryDirectory() as temp, patch.dict(os.environ, {'TOSS_CLIENT_ID': 'fixture', 'TOSS_CLIENT_SECRET': 'fixture'}):
            broker = CachedToss(Path(temp) / 'cache.json')
            with patch.object(broker, 'get', side_effect=NetworkError(429)):
                out = value_snapshot(broker._refresh_prices(sample))
        self.assertEqual(out['positions'][0]['price_refresh_status'], 'failed')
        self.assertEqual(out['fx_refresh_status'], 'failed')
        self.assertEqual(out['valuation_status'], 'reference_only')

    def test_future_naver_timestamp_is_not_a_recovered_quote(self):
        from price_history_sources import fetch_naver_quote
        row = {'itemCode': '005930', 'stockExchangeType': 'KOSPI', 'currencyType': 'KRW',
               'localTradedAt': (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(),
               'closePrice': '120'}
        with patch('price_history_sources.request', return_value=row):
            with self.assertRaises(ValueError):
                fetch_naver_quote('005930.KS')
