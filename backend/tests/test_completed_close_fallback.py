"""Offline regressions for the completed-close / diversified-channel fallback.

The observed failure pattern: every Yahoo chart call answers 429,
the Naver alternate answers HTTP 409, Nasdaq times out, yet the
price-history cache already holds the last completed session's close
for every position (and USD/KRW). These tests pin the chain
quote -> cached completed close -> live completed close (positions)
and quote -> cached close -> ECB reference -> optional FRED (FX),
plus the freshness rule that decides informational vs partial.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import collectors
import server
from broker import value_snapshot
from common import NetworkError, evidence, now, reset_provider_gate
from diagnostics import classify_collection_warning, collection_offset_reason
from market_sessions import (LONDON_FX, NEW_YORK, SEOUL,
                             completed_close_is_current,
                             last_completed_session, session_close_epoch)
from price_history import (DEFAULT_CHART_RANGE, TOTAL_RETURN_CHART_RANGE, PriceHistoryUnavailable,
                           _cache_path, _write_cache, cached_completed_close)
from price_history_sources import (fetch_nasdaq, fetch_naver_quote,
                                   fetch_naver_us, fetch_completed_close_quote,
                                   NAVER_US, NASDAQ, parse_ecb_usd_krw,
                                   reset_channel_circuits)
from research_runtime import _fred_usd_krw, refresh_public_prices
from tests.test_research import FixtureModel, bundles
from tests.test_transfer import config, full


def _close(provider, session_date, price, currency, *, fresh=True):
    return {'provider': provider, 'url': 'https://finance.yahoo.com/quote/X/',
            'observed_at': now(), 'session_date': session_date,
            'price': price, 'currency': currency, 'fresh': fresh,
            'fetched_at': now(), 'cache_age_seconds': 2520.0}


class CompletedCloseFallbackTests(TestCase):
    def setUp(self):
        collectors.reset_yahoo_cache()
        reset_provider_gate()
        reset_channel_circuits()
        self.addCleanup(collectors.reset_yahoo_cache)
        self.addCleanup(reset_provider_gate)
        self.addCleanup(reset_channel_circuits)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('FRED_API_KEY', None)

    # --- freshness rule -------------------------------------------------
    def test_freshness_rule_bound_holiday_and_publication_lag(self):
        # 2026-12-30 22:00 KST: US bound 2026-12-29, Seoul bound 2026-12-30.
        moment = datetime(2026, 12, 30, 13, tzinfo=timezone.utc).timestamp()
        self.assertTrue(completed_close_is_current(
            '2026-12-29', NEW_YORK, moment - 86400, moment))
        self.assertTrue(completed_close_is_current(
            '2026-12-30', SEOUL, moment - 3600, moment))
        # Holiday gap: refetched well after the bound close and still
        # ending earlier means the bound day had no bar.
        bound_close = session_close_epoch(NEW_YORK, '2026-12-29')
        self.assertTrue(completed_close_is_current(
            '2026-12-24', NEW_YORK, bound_close + 3600, moment))
        # Fetched before the final bar could be published: not current.
        self.assertFalse(completed_close_is_current(
            '2026-12-24', NEW_YORK, bound_close - 3600, moment))
        # Four weekdays behind the bound is beyond any regular
        # holiday stretch (cap is three): a data hole, not current.
        self.assertFalse(completed_close_is_current(
            '2026-12-23', NEW_YORK, bound_close + 3600, moment))
        # A full trading week of missing sessions stays partial.
        self.assertFalse(completed_close_is_current(
            '2026-12-18', NEW_YORK, moment, moment))
        # Future sessions are never current.
        self.assertFalse(completed_close_is_current(
            '2026-12-30', NEW_YORK, moment, moment))
        # Slow-publication providers (FRED H.10): only the bound counts.
        self.assertFalse(completed_close_is_current(
            '2026-12-24', NEW_YORK, moment, moment, prompt_publication=False))

    # --- cache reader ---------------------------------------------------
    def test_cached_completed_close_reads_both_ranges_and_checks_identity(self):
        bound = last_completed_session(NEW_YORK).isoformat()
        parsed = {'dates': [bound], 'closes': [120.5], 'volumes': [1000],
                  'adjusted_closes': [120.5], 'currency': 'USD',
                  'meta_symbol': 'ACME', 'instrument_type': 'EQUITY',
                  'exchange_timezone': NEW_YORK, 'complete_through': bound,
                  'partial_session_excluded': None}
        with TemporaryDirectory() as directory:
            path = _cache_path(Path(directory), 'ACME', TOTAL_RETURN_CHART_RANGE)
            # A record naming another instrument is a miss.
            _write_cache(path, 'ACME', 'ACME', TOTAL_RETURN_CHART_RANGE,
                         {**parsed, 'meta_symbol': 'OTHER'},
                         datetime.now(timezone.utc).timestamp(),
                         'Yahoo Finance chart')
            self.assertIsNone(cached_completed_close(
                'ACME', 'ACME', 'NASDAQ', cache_dir=directory))
            _write_cache(path, 'ACME', 'ACME', TOTAL_RETURN_CHART_RANGE,
                         parsed, datetime.now(timezone.utc).timestamp(),
                         'Yahoo Finance chart')
            close = cached_completed_close('ACME', 'ACME', 'NASDAQ',
                                           cache_dir=directory)
            self.assertEqual(close['provider'], 'Yahoo Finance')
            self.assertEqual(close['session_date'], bound)
            self.assertEqual(close['price'], '120.5')
            self.assertEqual(close['currency'], 'USD')
            self.assertTrue(close['fresh'])

    def test_cached_completed_close_rejects_lag_beyond_window(self):
        bound = last_completed_session(NEW_YORK)
        old = (bound - timedelta(days=8)).isoformat()
        parsed = {'dates': [old], 'closes': [100], 'volumes': None,
                  'adjusted_closes': None, 'currency': 'USD',
                  'meta_symbol': 'ACME', 'instrument_type': 'EQUITY',
                  'exchange_timezone': NEW_YORK, 'complete_through': old,
                  'partial_session_excluded': None}
        with TemporaryDirectory() as directory:
            path = _cache_path(Path(directory), 'ACME', '1y')
            _write_cache(path, 'ACME', 'ACME', '1y', parsed,
                         datetime.now(timezone.utc).timestamp(),
                         'Yahoo Finance chart')
            self.assertIsNone(cached_completed_close(
                'ACME', 'ACME', 'NASDAQ', cache_dir=directory))

    def test_unnamed_naver_daily_series_is_not_a_verified_valuation_close(self):
        moment = datetime(2026, 12, 31, 5, 24, tzinfo=timezone.utc).timestamp()
        day = last_completed_session(NEW_YORK, moment).isoformat()
        parsed = {'dates': [day], 'closes': [120], 'volumes': None,
                  'currency': 'USD', 'complete_through': day}
        with TemporaryDirectory() as directory:
            path = _cache_path(Path(directory), 'ACME', '1y')
            _write_cache(path, 'ACME', 'ACME', '1y', parsed, moment, NAVER_US)
            self.assertIsNone(cached_completed_close('ACME', 'ACME', 'NASDAQ',
                                                     cache_dir=directory, now=moment))
            _write_cache(path, 'ACME', 'ACME', '1y', {**parsed, 'listing_identity_confirmed': True},
                         moment, NAVER_US)
            close = cached_completed_close('ACME', 'ACME', 'NASDAQ', cache_dir=directory, now=moment)
            self.assertEqual(close['price'], '120')

    # --- end-to-end refresh ---------------------------------------------
    def _snapshot_two_positions(self):
        sample = full()
        sample['positions'].append(
            dict(symbol='005930', name='Sample KR', market='KOSPI',
                 currency='KRW', quantity='2', price='70000',
                 price_at=sample['positions'][0]['price_at'],
                 price_source='Toss REST'))
        return sample

    def test_all_live_channels_fail_but_fresh_cache_covers_quote_stage(self):
        closes = {
            'ACME': _close('Yahoo Finance',
                           last_completed_session(NEW_YORK).isoformat(),
                           '120', 'USD'),
            '005930.KS': _close('네이버페이 증권',
                                last_completed_session(SEOUL).isoformat(),
                                '71000', 'KRW'),
            'KRW=X': _close('Yahoo Finance',
                            last_completed_session(LONDON_FX).isoformat(),
                            '1400', 'KRW'),
        }

        def worker(symbol, news_count, *, news_only=False):
            return [], [f'{symbol}: Yahoo chart 시세 실패 (HTTP 429 (rate limit))']

        with patch('collectors._yahoo_worker', side_effect=worker), \
                patch('collectors.fetch_naver_quote',
                      side_effect=NetworkError(409)), \
                patch('collectors.cached_completed_close',
                      side_effect=lambda base, symbol, market=None, asset_type=None: closes[symbol]), \
                patch('research_runtime.fetch_completed_close_quote') as live, \
                patch('research_runtime.fetch_ecb_usd_krw') as ecb:
            out = value_snapshot(refresh_public_prices(
                self._snapshot_two_positions(), config()))
        # Fresh cache short-circuits the live alternate channels.
        live.assert_not_called()
        ecb.assert_not_called()
        self.assertEqual([p['price_refresh_status'] for p in out['positions']],
                         ['completed_close', 'completed_close'])
        self.assertEqual(out['fx_refresh_status'], 'completed_close')
        self.assertEqual(out['positions'][0]['price'], '120')
        self.assertEqual(out['positions'][1]['price'], '71000')
        # Every warning is informational provenance, not a partial gap.
        for warning in out['warnings']:
            self.assertIsNone(
                classify_collection_warning(warning, assume_collection=True),
                warning)

    def test_stale_cache_close_tries_live_channel_and_keeps_fx_warning(self):
        stale_day = (last_completed_session(NEW_YORK)
                     - timedelta(days=3)).isoformat()
        closes = {
            'ACME': _close('Yahoo Finance', stale_day, '118', 'USD',
                           fresh=False),
            'KRW=X': _close('Yahoo Finance', stale_day, '1390', 'KRW',
                            fresh=False),
        }

        def worker(symbol, news_count, *, news_only=False):
            return [], [f'{symbol}: Yahoo chart 시세 실패 (HTTP 429 (rate limit))']

        with patch('collectors._yahoo_worker', side_effect=worker), \
                patch('collectors.fetch_naver_quote',
                      side_effect=NetworkError(409)), \
                patch('collectors.cached_completed_close',
                      side_effect=lambda base, symbol, market=None, asset_type=None: closes.get(symbol)), \
                patch('research_runtime.fetch_completed_close_quote',
                      side_effect=ValueError(
                          '네이버페이 증권(미국): HTTP 409 · Nasdaq: timeout')) as live, \
                patch('research_runtime.fetch_ecb_usd_krw',
                      side_effect=NetworkError(503)):
            sample = full()
            out = value_snapshot(refresh_public_prices(sample, config()))
        live.assert_called_once()
        self.assertEqual(out['positions'][0]['price_refresh_status'],
                         'completed_close')
        self.assertEqual(out['positions'][0]['price'], '118')
        gaps = [w for w in out['warnings']
                if classify_collection_warning(w, assume_collection=True)]
        self.assertTrue(any('환율' in warning for warning in gaps))

    def test_repeated_provider_outage_completes_reports_with_verified_close_cache(self):
        original = full()
        original['positions'][0].update(symbol='TEST', price_at='2020-01-01T00:00:00+00:00')
        _, portfolio, macro = bundles()
        bound = last_completed_session(NEW_YORK)
        prior_day = next(bound - timedelta(days=n) for n in range(1, 8)
                         if (bound - timedelta(days=n)).weekday() < 5)
        dates = [(prior_day - timedelta(days=n)).isoformat() for n in range(220, -1, -1)
                 if (prior_day - timedelta(days=n)).weekday() < 5]
        parsed = {'dates': dates, 'closes': [118.0] * len(dates), 'volumes': [1000] * len(dates),
                  'currency': 'USD', 'meta_symbol': 'TEST', 'instrument_type': 'EQUITY',
                  'exchange_timezone': NEW_YORK, 'complete_through': dates[-1]}
        fx_quote = evidence('Yahoo Finance', 'USD/KRW', 'https://finance.yahoo.com/quote/KRW=X/',
                            {'regularMarketPrice': 1400, 'currency': 'KRW'}, now(),
                            kind='quote', structured=True)

        def quote(symbol, *_args, **_kwargs):
            return ([fx_quote], []) if symbol == 'KRW=X' else ([], [f'{symbol}: Yahoo chart 시세 실패 (HTTP 429)'])

        def alternate(provider, *_args, **_kwargs):
            if provider == NAVER_US:
                raise NetworkError(409)
            raise NetworkError(0, category='timeout')

        with TemporaryDirectory() as directory, patch.dict(os.environ, {'EQUITY_PRICE_HISTORY_CACHE': directory}), \
                patch('collectors._run_yahoo_worker', side_effect=quote), \
                patch('collectors.fetch_naver_quote', side_effect=NetworkError(409)), \
                patch('price_history_sources.fetch_alternate', side_effect=alternate), \
                patch('price_history.fetch_alternate', side_effect=alternate), \
                patch('price_history._default_fetch', side_effect=PriceHistoryUnavailable('HTTP 429')), \
                patch('official_sources.collect_official', return_value=portfolio), \
                patch('research_runtime.macro_bundle', return_value=macro):
            cache = _cache_path(Path(directory), 'TEST', DEFAULT_CHART_RANGE)
            _write_cache(cache, 'TEST', 'TEST', DEFAULT_CHART_RANGE, parsed,
                         session_close_epoch(NEW_YORK, prior_day) + 30, 'Yahoo Finance chart')
            for index in range(2):
                with self.subTest(run=index + 1):
                    valued = value_snapshot(refresh_public_prices(original, config()))
                    path = app.analyze_cycle(FixtureModel(), valued, config(), Path(directory))
                    raw = json.loads(path.with_suffix('.json').read_text())
                    self.assertTrue(raw['complete'], raw['partial_reasons'])
                    self.assertTrue(server.report(raw)['complete'])
                    self.assertEqual(raw['price_history_status']['TEST']['status'], 'ok')
                    self.assertEqual(raw['technical_analysis']['TEST']['status'], 'ok')
                    text = path.read_text()
                    self.assertIn('분석 단계: 완료', text)
                    self.assertIn(f'종가 기준일: TEST {prior_day}', text)
                    self.assertIn('대체 완료 일봉 확인 실패', text)
            with patch('price_history.get_price_history', return_value={'status': 'missing', 'reason': '일봉 이력 없음'}):
                path = app.analyze_cycle(FixtureModel(), valued, config(), Path(directory))
            raw = json.loads(path.with_suffix('.json').read_text())
            self.assertEqual(raw['collection_status']['status'], 'completed')
            self.assertFalse(server.report(raw)['complete'])
            self.assertIn('일봉 이력 없음', raw['partial_reasons'])
            cache.unlink()
            collectors.reset_yahoo_cache()
            valued = value_snapshot(refresh_public_prices(original, config()))
            path = app.analyze_cycle(FixtureModel(), valued, config(), Path(directory))
            raw = json.loads(path.with_suffix('.json').read_text())
            self.assertFalse(server.report(raw)['complete'])
            self.assertEqual(raw['price_history_status']['TEST']['status'], 'missing')

    def test_delayed_quote_reuses_current_completed_close_without_a_live_probe(self):
        original = full()
        original['positions'][0]['price_at'] = '2020-01-01T00:00:00+00:00'
        previous_session = last_completed_session(NEW_YORK).isoformat()
        close = _close('Yahoo Finance', previous_session, '121', 'USD')
        delayed = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        quote = evidence('Yahoo Finance', 'ACME 시세', 'https://finance.yahoo.com/quote/ACME/',
                         {'regularMarketPrice': 119, 'currency': 'USD'}, delayed,
                         kind='quote', structured=True)
        fx_quote = evidence('Yahoo Finance', 'USD/KRW', 'https://finance.yahoo.com/quote/KRW=X/',
                            {'regularMarketPrice': 1400, 'currency': 'KRW'}, now(),
                            kind='quote', structured=True)
        with patch('research_runtime.yahoo', side_effect=lambda symbol, *_args, **_kwargs:
                   ([fx_quote if symbol == 'KRW=X' else quote], [])), \
                patch('research_runtime.cached_completed_close', return_value=close) as cached, \
                patch('research_runtime.fetch_completed_close_quote') as live:
            out = value_snapshot(refresh_public_prices(original, config()))
        cached.assert_called_once()
        live.assert_not_called()
        self.assertEqual(out['positions'][0]['price'], '121')
        self.assertEqual(out['positions'][0]['price_refresh_status'], 'completed_close')
        self.assertTrue(all(classify_collection_warning(w, assume_collection=True) is None
                            for w in out['warnings']))

    def test_stored_close_offsets_quote_channel_failure_only_when_current(self):
        original = full()
        with patch('collectors.yahoo', return_value=([], [])), \
                patch('official_sources.collect_official', return_value={'sources': [], 'warnings': [], 'dossiers': {}}):
            for lag in (0, 2):
                with self.subTest(lag=lag):
                    day = (last_completed_session(NEW_YORK) - timedelta(days=lag)).isoformat()
                    original['positions'][0].update(
                        price_at=now(), price_source=f'Yahoo Finance · {day} 완료 일봉 종가 참고치 · 저장 수량 기준',
                        price_url='https://finance.yahoo.com/quote/ACME/', price_refresh_status='completed_close',
                        price_session_date=day, price_session_zone=NEW_YORK,
                        price_close_fetched_at=day + 'T22:00:00+00:00')
                    bundle = collectors.portfolio_bundle(value_snapshot(original), config())
                    self.assertIs(bundle['sources'][0]['fresh'], lag == 0)
                    for warning in ('ACME: Yahoo 공급처 회로차단 중 (HTTP 429)',
                                    'ACME: 네이버 대체 시세의 응답·종목·통화·관측 시각 확인 실패'):
                        offset = collection_offset_reason(warning, ['ACME'], sources=bundle['sources'])
                        self.assertEqual(bool(offset), lag == 0, warning)

    def test_no_cache_and_live_failure_retains_saved_price(self):
        def worker(symbol, news_count, *, news_only=False):
            return [], [f'{symbol}: Yahoo chart 시세 실패 (HTTP 429 (rate limit))']

        with patch('collectors._yahoo_worker', side_effect=worker), \
                patch('collectors.fetch_naver_quote',
                      side_effect=NetworkError(409)), \
                patch('collectors.cached_completed_close', return_value=None), \
                patch('research_runtime.fetch_completed_close_quote',
                      side_effect=ValueError(
                          '네이버페이 증권(미국): HTTP 409 · Nasdaq: timeout')), \
                patch('research_runtime.fetch_ecb_usd_krw',
                      side_effect=NetworkError(503)):
            sample = full()
            out = refresh_public_prices(sample, config())
        self.assertEqual(out['positions'][0]['price_refresh_status'], 'failed')
        self.assertEqual(out['positions'][0]['price'],
                         sample['positions'][0]['price'])
        self.assertEqual(out['fx_refresh_status'], 'failed')
        self.assertTrue(any('저장 가격·시각 유지' in note
                            for note in out['snapshot_warnings']))

    def test_repeated_refresh_keeps_bounded_failure_cache_in_one_process(self):
        # A second collection in a persistent worker must not re-probe
        # Yahoo before the negative cache expires. No source succeeds, so
        # both valuations must remain explicit references.
        with patch('collectors._yahoo_worker', return_value=(
                [], ['Yahoo chart 시세 실패 (HTTP 429)'])) as worker, \
                patch('collectors.fetch_naver_quote', side_effect=NetworkError(409)), \
                patch('collectors.cached_completed_close', return_value=None), \
                patch('research_runtime.fetch_completed_close_quote',
                      side_effect=ValueError('Nasdaq: timeout')), \
                patch('research_runtime.fetch_ecb_usd_krw',
                      side_effect=NetworkError(503)):
            first = refresh_public_prices(full(), config())
            calls = worker.call_count
            reset_provider_gate()  # isolate cache reuse from Yahoo's cooldown
            second = refresh_public_prices(full(), config())
        self.assertGreaterEqual(calls, 1)  # Yahoo cooldown may skip the FX worker
        self.assertEqual(worker.call_count, calls)
        self.assertEqual(first['positions'][0]['price_refresh_status'], 'failed')
        self.assertEqual(second['positions'][0]['price_refresh_status'], 'failed')
        self.assertEqual(second['fx_refresh_status'], 'failed')

    def test_newer_nasdaq_close_supersedes_older_naver_close(self):
        moment = datetime(2026, 12, 31, 5, 24, tzinfo=timezone.utc)
        older = {'dates': ['2026-12-29'], 'closes': [118],
                 'currency': 'USD', 'listing_identity_confirmed': True}
        latest = {'dates': ['2026-12-30'], 'closes': [120], 'currency': 'USD'}
        with patch('price_history_sources.fetch_alternate',
                   side_effect=[older, latest]) as fetch:
            close = fetch_completed_close_quote(
                'ACME', 'ACME', 'NASDAQ', 'company', now=moment)
        self.assertEqual([call.args[0] for call in fetch.call_args_list],
                         [NAVER_US, NASDAQ])
        self.assertEqual((close['provider'], close['session_date'], close['price'], close['fresh']),
                         (NASDAQ, '2026-12-30', '120', True))

    def test_older_verified_close_survives_newer_channel_timeout(self):
        moment = datetime(2026, 12, 31, 5, 24, tzinfo=timezone.utc)
        older = {'dates': ['2026-12-29'], 'closes': [118],
                 'currency': 'USD', 'listing_identity_confirmed': True}
        with patch('price_history_sources.fetch_alternate',
                   side_effect=[older, NetworkError(0, category='timeout')]):
            close = fetch_completed_close_quote(
                'ACME', 'ACME', 'NASDAQ', 'company', now=moment)
        self.assertEqual((close['provider'], close['session_date'], close['fresh']),
                         (NAVER_US, '2026-12-29', True))

    # --- ECB / FRED FX channels ------------------------------------------
    def test_ecb_cross_rate_parse(self):
        payload = b"""<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"
 xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
 <Cube><Cube time='2026-12-29'>
  <Cube currency='USD' rate='1.0662'/><Cube currency='KRW' rate='1419.40'/>
 </Cube></Cube></gesmes:Envelope>"""
        moment = datetime(2026, 12, 30, 13, tzinfo=timezone.utc).timestamp()
        row = parse_ecb_usd_krw(payload, moment)
        self.assertEqual(row['provider'], 'ECB')
        self.assertEqual(row['session_date'], '2026-12-29')
        self.assertEqual(row['price'], '1331.2699')
        self.assertTrue(row['fresh'])
        self.assertIn('교차 계산', row['detail'])

    def test_fx_falls_back_to_ecb_when_yahoo_and_cache_fail(self):
        quote = evidence('Yahoo Finance', 'ACME 시세', 'https://finance.yahoo.com/',
                         {'regularMarketPrice': 120, 'currency': 'USD'},
                         now(), kind='quote', structured=True)
        berlin_bound = last_completed_session('Europe/Berlin').isoformat()
        ecb = {'provider': 'ECB', 'url': 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml',
               'observed_at': now(), 'session_date': berlin_bound,
               'price': '1331.2699', 'currency': 'KRW', 'fresh': True,
               'fetched_at': now(), 'detail': 'ECB 유로 기준환율 교차 계산; 매매 체결환율 아님'}

        def fake_yahoo(symbol, *args, **kwargs):
            if symbol == 'KRW=X':
                return [], ['KRW=X: Yahoo chart 시세 실패 (HTTP 429 (rate limit))']
            return [quote], []

        with patch('research_runtime.yahoo', side_effect=fake_yahoo), \
                patch('research_runtime.fetch_ecb_usd_krw', return_value=ecb):
            out = refresh_public_prices(full(), config())
        self.assertEqual(out['fx_refresh_status'], 'completed_close')
        self.assertIn('ECB', out['fx']['source'])
        self.assertEqual(out['fx']['midRate'], '1331.2699')
        for warning in out['snapshot_warnings']:
            self.assertIsNone(
                classify_collection_warning(warning, assume_collection=True),
                warning)

    def test_fred_fx_is_byok_only(self):
        self.assertIsNone(_fred_usd_krw())
        day = last_completed_session(NEW_YORK).isoformat()
        payload = [{'content': json.dumps(
            {'observations': [{'date': day, 'value': '1401.5'}]})}]
        with patch.dict(os.environ, {'FRED_API_KEY': 'fixture'}), \
                patch('collectors.fred', return_value=payload) as fred:
            row = _fred_usd_krw()
        fred.assert_called_once_with('DEXKOUS', 'fixture')
        self.assertEqual(row['provider'], 'FRED (DEXKOUS)')
        self.assertEqual(row['price'], '1401.5')
        self.assertTrue(row['fresh'])

    # --- channel circuits -------------------------------------------------
    def test_naver_409_tries_next_code_spelling(self):
        row = {'reutersCode': 'AAPL', 'closePrice': '120.25',
               'currencyType': 'USD', 'localTradedAt': now()}
        with patch('price_history_sources.request',
                   side_effect=[NetworkError(409), row]) as request:
            quote = fetch_naver_quote('AAPL', market='NASDAQ')
        self.assertEqual(request.call_count, 2)
        self.assertEqual(quote['price'], '120.25')

    def test_naver_409_circuit_rests_channel_after_two_failures(self):
        with patch('price_history_sources.request',
                   side_effect=NetworkError(409)) as request:
            with self.assertRaises(NetworkError):
                fetch_naver_us('ACME', 'NASDAQ', 5)
            calls_after_first = request.call_count
            self.assertLessEqual(calls_after_first, 2)
            with self.assertRaises(NetworkError) as raised:
                fetch_naver_us('OTHER', 'NASDAQ', 5)
            self.assertEqual(raised.exception.status, 409)
            self.assertEqual(request.call_count, calls_after_first)

    def test_nasdaq_timeout_circuit_rests_channel(self):
        timeout = NetworkError(0, category='timeout')
        with patch('price_history_sources.request',
                   side_effect=timeout) as request:
            for ticker in ('ACME', 'OTHER'):
                with self.assertRaises(NetworkError):
                    fetch_nasdaq(ticker, 'company', 5)
            calls = request.call_count
            with self.assertRaises(NetworkError) as raised:
                fetch_nasdaq('THIRD', 'company', 5)
            self.assertIn('회로차단', raised.exception.category)
            self.assertEqual(request.call_count, calls)

    # --- Yahoo request economy ---------------------------------------------
    def test_yahoo_chart_headerless_429_not_retried_and_rss_skipped(self):
        from email.message import Message
        from urllib.error import HTTPError
        error = HTTPError('https://query1.finance.yahoo.com/', 429,
                          'fixture', Message(), None)
        with patch('common._open_url', side_effect=error) as opener:
            items, warnings = collectors._yahoo_fetch('ACME', 8)
        self.assertEqual(opener.call_count, 1)
        self.assertFalse(items)
        self.assertTrue(any('RSS 뉴스 실패' in w for w in warnings))

    def test_yahoo_chart_429_with_retry_after_retries_once(self):
        from email.message import Message
        from urllib.error import HTTPError
        headers = Message()
        headers['Retry-After'] = '1'
        error = HTTPError('https://query1.finance.yahoo.com/', 429,
                          'fixture', headers, None)
        payload = {'chart': {'result': [{'meta': {
            'symbol': 'ACME', 'regularMarketPrice': 120, 'currency': 'USD',
            'regularMarketTime': int(datetime.now(timezone.utc).timestamp())}}]}}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                body = json.dumps(payload).encode()
                return body if size < 0 else body[:size]

        with patch('common._open_url',
                   side_effect=[error, FakeResponse()]) as opener, \
                patch('common.time.sleep'):
            items, warnings = collectors._yahoo_fetch('ACME', 0)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(items[0]['kind'], 'quote')

    def test_macro_fx_symbol_skips_rss(self):
        # The official daily channel is tried first (channel
        # diversification); when it fails, the Yahoo fallback leg
        # still skips the headline RSS for FX/futures symbols.
        cfg = config()
        cfg['macro_symbols'] = ['KRW=X', '^GSPC']
        cfg['macro_feeds'] = []
        cfg['fred_series'] = []
        with patch('collectors.fred_series_chain',
                   side_effect=collectors.CollectionError('x', 'HTTP 429')), \
                patch('collectors.yahoo', return_value=([], [])) as yahoo:
            collectors.macro_bundle(cfg)
        counts = {call.args[0]: call.args[1] for call in yahoo.call_args_list}
        self.assertEqual(counts, {'KRW=X': 0, '^GSPC': 4})

    # --- diagnostics wording ---------------------------------------------
    def test_diagnostics_info_vs_partial_wording(self):
        info = ('ACME: 실시간 시세 대신 Yahoo Finance · 2026-12-29 완료 일봉 종가 '
                '사용 (통화 USD; 시각은 정규장 마감 기준, 실제 체결시각 미제공).')
        self.assertIsNone(classify_collection_warning(info, assume_collection=True))
        partial = ('ACME: 실시간 시세 누락으로 Yahoo Finance · 2026-12-24 완료 일봉 '
                   '종가 참고치 사용 (통화 USD).')
        self.assertIsNotNone(
            classify_collection_warning(partial, assume_collection=True))
        failed = 'ACME: 실시간 시세 대신 완료 일봉 종가 사용 실패 (HTTP 429).'
        self.assertEqual(
            classify_collection_warning(failed, assume_collection=True)['status'],
            'failed')
