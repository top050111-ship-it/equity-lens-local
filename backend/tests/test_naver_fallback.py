"""Offline regressions for Yahoo/Naver market-data failover."""
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import URLError

from collectors import reset_yahoo_cache, yahoo
from common import NetworkError, reset_provider_gate
from price_history import TOTAL_RETURN_CHART_RANGE, get_price_history
from price_history_sources import NAVER_KR, NAVER_US, fetch_naver_quote
from research_runtime import refresh_public_prices
from tests.test_transfer import config, full


class NaverFallbackTests(TestCase):
    def setUp(self):
        reset_yahoo_cache()
        reset_provider_gate()
        self.addCleanup(reset_yahoo_cache)
        self.addCleanup(reset_provider_gate)
        self.observed_at = datetime.now(timezone.utc).isoformat()

    def test_long_history_proxy_denial_uses_naver_without_retrying_yahoo_at_short_range(self):
        day = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
        denial = URLError(OSError('Tunnel connection failed: 403 Forbidden'))
        naver = {'dates': [day], 'closes': [71000], 'volumes': [200]}
        with (
            TemporaryDirectory() as directory,
            patch('common._open_url', side_effect=denial) as primary,
            patch('price_history.fetch_alternate', return_value=naver) as alternate,
        ):
            series = get_price_history('005930', yahoo_symbol='005930.KS', market='KOSPI',
                                       chart_range=TOTAL_RETURN_CHART_RANGE, technical_fallback=True,
                                       cache_dir=directory)
        primary.assert_called_once()
        alternate.assert_called_once()
        self.assertEqual(series['source'], NAVER_KR)
        self.assertEqual(series['attempts'], 1)
        self.assertIn('HTTP 403 (proxy tunnel)', series['reason'])
        self.assertNotIn('adjusted_closes', series)

    def test_invalid_yahoo_payload_uses_naver_overseas_before_nasdaq(self):
        day = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
        naver = {'dates': [day], 'closes': [100], 'volumes': None}
        with TemporaryDirectory() as directory, patch('price_history.fetch_alternate', return_value=naver) as alternate:
            series = get_price_history('AAPL', market='NASDAQ', cache_dir=directory, fetch=Mock(return_value={}))
        self.assertEqual(series['source'], NAVER_US)
        self.assertEqual(alternate.call_args.args[0], NAVER_US)
        alternate.assert_called_once()

    def test_naver_quote_validates_listing_currency_and_observation(self):
        valid = {'itemCode': '005930', 'stockExchangeType': 'KOSPI', 'currencyType': 'KRW',
                 'localTradedAt': self.observed_at, 'closePrice': '71,000'}
        with patch('price_history_sources.request', return_value=valid) as request:
            quote = fetch_naver_quote('005930.KS')
        self.assertIn('/005930/basic', request.call_args.args[0])
        self.assertEqual(quote['provider'], NAVER_KR)
        self.assertEqual(quote['price'], '71000')
        self.assertEqual(quote['observed_at'], self.observed_at)
        for invalid in ({'itemCode': '000660'}, {'currencyType': 'USD'}, {'stockExchangeType': 'KOSDAQ'},
                        {'localTradedAt': None}, {'localTradedAt': '9999-01-01T00:00:00Z'}):
            with self.subTest(invalid=invalid), patch('price_history_sources.request', return_value={**valid, **invalid}):
                with self.assertRaises(ValueError):
                    fetch_naver_quote('005930.KS')

    def test_naver_quote_matches_us_listing_and_uses_its_observation_time(self):
        row = {'reutersCode': 'AAPL.O', 'closePrice': '120.25', 'currencyType': 'USD',
               'localTradedAt': self.observed_at}
        with patch('price_history_sources.request', side_effect=[NetworkError(404), [], row]) as request:
            quote = fetch_naver_quote('AAPL')
        self.assertIn('/AAPL.O/basic', request.call_args.args[0])
        self.assertEqual(quote['provider'], NAVER_US)
        self.assertEqual(quote['observed_at'], self.observed_at)

    def test_quote_failure_uses_naver_once_and_preserves_yahoo_news(self):
        news = {'kind': 'news', 'id': 'fixture'}
        alternate = {'provider': NAVER_US, 'url': 'https://m.stock.naver.com/worldstock/stock/ACME/total',
                     'price': '120', 'observed_at': self.observed_at, 'currency': 'USD'}
        with (
            patch('collectors._yahoo_worker', side_effect=[([], ['proxy denied']), ([news], [])]) as worker,
            patch('collectors.fetch_naver_quote', return_value=alternate) as naver,
        ):
            items, warnings = yahoo('ACME', 0)
            followup, _ = yahoo('ACME', 8)
        self.assertEqual(items[0]['provider'], NAVER_US)
        self.assertIn('proxy denied', warnings)
        self.assertIn(news, followup)
        self.assertEqual(worker.call_args.kwargs, {'news_only': True})
        naver.assert_called_once_with('ACME')

    def test_yahoo_success_does_not_request_naver(self):
        quote = {'kind': 'quote', 'provider': 'Yahoo Finance'}
        with patch('collectors._yahoo_worker', return_value=([quote], [])), patch('collectors.fetch_naver_quote') as naver:
            self.assertEqual(yahoo('ACME', 0), ([quote], []))
        naver.assert_not_called()

    def test_saved_valuation_uses_naver_provenance_and_preserves_old_price_on_failure(self):
        original = full()
        alternate = {'provider': NAVER_US, 'url': 'https://m.stock.naver.com/worldstock/stock/ACME/total',
                     'price': '120', 'observed_at': self.observed_at, 'currency': 'USD'}
        with (
            patch('collectors._yahoo_worker', return_value=([], ['proxy denied'])),
            patch('price_history_sources.request', side_effect=NetworkError(403)),
            patch('collectors.fetch_naver_quote', side_effect=lambda symbol, **_kwargs: alternate if symbol == 'ACME' else None),
        ):
            updated = refresh_public_prices(original, config())
        self.assertEqual(updated['positions'][0]['price'], '120')
        self.assertTrue(updated['positions'][0]['price_source'].startswith(NAVER_US))
        self.assertEqual(updated['positions'][0]['price_url'], alternate['url'])
        self.assertEqual(updated['fx'], original['fx'])

        # Isolate the unavailable-source scenario from the still-valid
        # five-minute quote collected above.
        reset_yahoo_cache()

        with (
            patch('collectors._yahoo_worker', return_value=([], ['proxy denied'])),
            patch('price_history_sources.request', side_effect=NetworkError(403)),
        ):
            unavailable = refresh_public_prices(original, config())
        self.assertEqual(unavailable['positions'], [{**p, 'price_refresh_status': 'failed'}
                                                   for p in original['positions']])
        self.assertTrue(any('네이버 대체 시세 실패' in note for note in unavailable['snapshot_warnings']))
