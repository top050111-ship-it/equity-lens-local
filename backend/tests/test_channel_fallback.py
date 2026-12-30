# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Diversified collection channels: macro series/feeds/symbols, symbol
news, and ETF product documents.

Synthetic payloads and fake transports only; no network, no real keys.
The contract under test: a first channel answering 429 (or 403) falls
through to the next channel and the datum completes with provenance;
only an all-channel failure stays a partial/gap warning.
"""
import os
import sys
import unittest
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collectors
import official_sources
from collectors import (CollectionError, fred_csv, fred_series_chain,
                        gdelt_news, macro_bundle, macro_feed_chain,
                        macro_symbol_chain, portfolio_bundle,
                        reset_channel_cache, treasury_par_yield)
from common import NetworkError, evidence, reset_provider_gate
from diagnostics import (classify_collection_warning,
                         informational_collection_warning)
from official_sources import OfficialError, collect_official

ENV = {'SEC_USER_AGENT': 'Fixture tests@local.example'}


def recent_day(days_ago=1):
    return (datetime.now(timezone.utc).date() - timedelta(days=days_ago)).isoformat()


def fred_csv_payload(series_id, value='4.25'):
    return (f'observation_date,{series_id}\n'
            f'{recent_day(2)},4.20\n{recent_day(1)},{value}\n').encode()


def indicator(series_id='DGS10'):
    return evidence('FRED', 'fixture', 'https://fred.stlouisfed.org/series/' + series_id,
                    {'series_id': series_id}, recent_day(1) + 'T00:00:00+00:00',
                    kind='indicator', structured=True)


class ChannelCase(unittest.TestCase):
    def setUp(self):
        reset_provider_gate()
        reset_channel_cache()
        collectors.reset_yahoo_cache()
        self.addCleanup(reset_provider_gate)
        self.addCleanup(reset_channel_cache)
        self.addCleanup(collectors.reset_yahoo_cache)

    def assert_info(self, warning, sources=(), scope='portfolio',
                    symbols=()):
        # A fallback note is informational only with matching
        # delivered-source evidence, never by wording alone.
        self.assertTrue(
            informational_collection_warning(
                warning, symbols, scope=scope, sources=list(sources)),
            warning)

    def assert_gap(self, warning):
        self.assertIsNotNone(
            classify_collection_warning(warning, assume_collection=True), warning)


class FredChannelTests(ChannelCase):
    def test_api_429_falls_through_to_keyless_csv_and_completes(self):
        with patch('collectors.fred',
                   side_effect=CollectionError('x', 'HTTP 429 (rate limit)')), \
                patch('collectors.request', return_value=fred_csv_payload('DGS10')):
            items, warnings = fred_series_chain('DGS10', key='fixture-key')
        self.assertEqual(len(items), 1)
        self.assertIn('fredgraph.csv', items[0]['content_scope'])
        self.assertIn('HTTP 429', items[0]['fallback_reason'])
        self.assertEqual(len(warnings), 1)
        self.assert_info(warnings[0], items, scope='macro')

    def test_no_key_csv_is_first_class_not_a_gap(self):
        with patch('collectors.request', return_value=fred_csv_payload('CPIAUCSL', '337.2')):
            items, warnings = fred_series_chain('CPIAUCSL', key=None)
        self.assertEqual(warnings, [])
        self.assertEqual(items[0]['quality'], '최근 관측')
        self.assertNotIn('FRED_API_KEY', str(items))

    def test_csv_failure_falls_through_to_treasury_par_yield(self):
        xml = ('<QR><G_NEW_DATE><NEW_DATE>'
                + datetime.now(timezone.utc).strftime('%m-%d-%Y')
                + '</NEW_DATE><BC_10YEAR>4.31</BC_10YEAR></G_NEW_DATE></QR>').encode()

        def route(url, **kwargs):
            if 'fredgraph' in url:
                raise AssertionError('request wrapper should be patched below')
            return xml

        with patch('collectors.fred_csv',
                   side_effect=CollectionError('x', 'HTTP 429 (rate limit)')), \
                patch('collectors.request', side_effect=route):
            items, warnings = fred_series_chain('DGS10', key=None)
        self.assertEqual(items[0]['provider'], 'U.S. Treasury')
        self.assertIn('4.31', items[0]['content'])
        self.assert_info(warnings[0], items, scope='macro')

    def test_all_channels_fail_is_a_gap_naming_each_cause(self):
        with patch('collectors.fred',
                   side_effect=CollectionError('x', 'HTTP 429 (rate limit)')), \
                patch('collectors.fred_csv',
                      side_effect=CollectionError('x', 'HTTP 503')), \
                patch('collectors.treasury_par_yield',
                      side_effect=CollectionError('x', 'timeout')):
            with self.assertRaises(CollectionError) as caught:
                fred_series_chain('DGS10', key='fixture-key')
        for cause in ('FRED API', 'HTTP 429', 'fredgraph.csv', 'HTTP 503',
                      '재무부', 'timeout'):
            self.assertIn(cause, caught.exception.label)

    def test_csv_timeout_rests_channel_for_remaining_series(self):
        with patch('collectors.request', return_value=None), \
                patch('collectors.request_error_label',
                      return_value='timeout (응답 시간 초과)') as label, \
                patch('collectors._transport_request') as transport:
            with self.assertRaises(CollectionError):
                fred_csv('DGS10')
            # The next series fails fast to its next channel instead
            # of burning another full timeout.
            with self.assertRaises(CollectionError) as caught:
                fred_csv('CPIAUCSL')
        self.assertIn('휴식 중', caught.exception.label)
        transport.assert_not_called()

    def test_csv_empty_holiday_values_are_missing_not_zero(self):
        payload = (f'observation_date,DGS10\n{recent_day(3)},4.20\n'
                   f'{recent_day(2)},\n{recent_day(1)},4.25\n').encode()
        with patch('collectors.request', return_value=payload):
            items = fred_csv('DGS10')
        self.assertIn('4.25', items[0]['content'])

    def test_unregistered_series_never_invents_csv_metadata(self):
        with patch('collectors.request') as transport:
            with self.assertRaises(CollectionError):
                fred_csv('NOTREGISTERED')
        transport.assert_not_called()

    def test_treasury_stale_value_warns(self):
        old = (datetime.now(timezone.utc).date() - timedelta(days=30))
        xml = ('<QR><G_NEW_DATE><NEW_DATE>' + old.strftime('%m-%d-%Y')
               + '</NEW_DATE><BC_2YEAR>4.10</BC_2YEAR></G_NEW_DATE></QR>').encode()
        with patch('collectors.request', return_value=xml):
            items = treasury_par_yield('DGS2')
        self.assertTrue(any('stale' in w for w in items[0]['warnings']))
        self.assert_gap(items[0]['warnings'][0])


class MacroBundleChannelTests(ChannelCase):
    def test_macro_bundle_without_key_completes_via_csv(self):
        config = {'macro_feeds': [], 'macro_symbols': ['^GSPC', 'CL=F'],
                  'fred_series': ['DGS10'], 'news_lookback_hours': 48}
        with patch.dict(os.environ, {}, clear=False), \
                patch('collectors.request',
                      side_effect=lambda url, **kw: fred_csv_payload(
                          url.split('id=')[1].split('&')[0], '100.5')):
            os.environ.pop('FRED_API_KEY', None)
            bundle = macro_bundle(config)
        self.assertEqual(len(bundle['sources']), 3)
        self.assertFalse(any('FRED_API_KEY' in w for w in bundle['warnings']))
        oil = [s for s in bundle['sources'] if s.get('substitute_for') == 'CL=F'][0]
        self.assertIn('현물가격', oil['content_scope'])
        self.assertIn('선물(CL=F) 가격 아님', oil['content_scope'])

    def test_macro_bundle_all_channels_fail_stays_partial(self):
        config = {'macro_feeds': [{'name': 'FixtureFeed',
                                   'url': 'https://example.com/feed.xml'}],
                  'macro_symbols': ['^HSI'], 'fred_series': ['SP500'],
                  'news_lookback_hours': 48}
        with patch.dict(os.environ, {}, clear=False), \
                patch('collectors._transport_request',
                      side_effect=NetworkError(429)), \
                patch('collectors.yahoo',
                      return_value=([], ['^HSI: Yahoo chart 시세 실패 (HTTP 429 (rate limit))'])):
            os.environ.pop('FRED_API_KEY', None)
            bundle = macro_bundle(config)
        self.assertEqual(bundle['sources'], [])
        self.assertEqual(len(bundle['warnings']), 3)
        for warning in bundle['warnings']:
            self.assert_gap(warning)
            self.assertIn('429', warning)

    def test_feed_429_uses_alternate_official_feed(self):
        feed = {'name': 'Federal Reserve',
                'url': 'https://www.federalreserve.gov/feeds/press_monetary.xml'}
        item = evidence('Federal Reserve 전체 보도자료', 'fixture release',
                        'https://example.com/release', 'fixture',
                        datetime.now(timezone.utc).isoformat())
        with patch('collectors.rss',
                   side_effect=[CollectionError('x', 'HTTP 429 (rate limit)'),
                                [item]]) as rss, \
                patch('collectors.gdelt_news') as gdelt:
            items, warnings = macro_feed_chain(feed)
        self.assertEqual(rss.call_count, 2)
        gdelt.assert_not_called()
        self.assertIn('HTTP 429', items[0]['fallback_reason'])
        self.assert_info(warnings[0], items, scope='macro')

    def test_empty_feed_is_a_failure_not_silent_zero(self):
        feed = {'name': 'FixtureFeed', 'url': 'https://example.com/feed.xml'}
        with patch('collectors.rss', return_value=[]), \
                patch('collectors.gdelt_news',
                      side_effect=CollectionError('x', 'HTTP 429 (rate limit)')):
            with self.assertRaises(CollectionError) as caught:
                macro_feed_chain(feed)
        self.assertIn('빈 피드', caught.exception.label)
        self.assertIn('GDELT', caught.exception.label)

    def test_symbol_fred_failure_then_yahoo_quote_completes(self):
        quote = evidence('Yahoo Finance', '^GSPC 시세',
                         'https://finance.yahoo.com/quote/%5EGSPC/', 'fixture',
                         datetime.now(timezone.utc).isoformat(), kind='quote',
                         symbols=['^GSPC'])
        with patch('collectors.fred_series_chain',
                   side_effect=CollectionError('x', 'FRED fredgraph.csv HTTP 429')), \
                patch('collectors.yahoo',
                      return_value=([quote],
                                    ['^GSPC: Yahoo RSS 뉴스 실패 (HTTP 429 (rate limit))'])):
            items, warnings = macro_symbol_chain('^GSPC', key=None)
        self.assertEqual(items[0]['kind'], 'quote')
        self.assertIn('Yahoo RSS 뉴스 실패', items[0]['fallback_reason'])
        self.assert_info(warnings[0], items, scope='macro')


class GdeltTests(ChannelCase):
    def payload(self):
        seen = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        return {'articles': [
            {'title': 'Acme Corp shares rise', 'url': 'https://example.com/a',
             'seendate': seen, 'domain': 'example.com', 'language': 'English'},
            {'title': 'Unrelated weather story', 'url': 'https://example.com/b',
             'seendate': seen, 'domain': 'example.com', 'language': 'English'},
        ]}

    def test_relevance_filter_and_seendate_labelling(self):
        with patch('collectors.request', return_value=self.payload()):
            items = gdelt_news('"Acme Corp"', symbols=['ACME'],
                               require_terms=['ACME', 'Acme'])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['symbols'], ['ACME'])
        self.assertIn('seendate', items[0]['content_scope'])

    def test_429_is_a_labelled_failure_not_a_burst(self):
        with patch('collectors.request', return_value=None), \
                patch('collectors.request_error_label',
                      return_value='HTTP 429 (rate limit)'):
            with self.assertRaises(CollectionError) as caught:
                gdelt_news('"Acme Corp"')
        self.assertIn('429', caught.exception.label)

    def test_success_is_cached_within_ttl(self):
        with patch('collectors.request', return_value=self.payload()) as transport:
            gdelt_news('"Acme Corp"', require_terms=['Acme'])
            gdelt_news('"Acme Corp"', require_terms=['Acme'])
        transport.assert_called_once()


class SymbolNewsFallbackTests(ChannelCase):
    def bundle(self, gdelt_side_effect):
        snapshot = {'positions': [{'symbol': 'ACME', 'name': 'Acme Corp',
                                   'market': 'NASDAQ', 'currency': 'USD',
                                   'price_quality': 'fixture'}],
                    'warnings': []}
        config = {'news_lookback_hours': 48, 'yahoo_overrides': {}}
        quote = evidence('Yahoo Finance', 'ACME 시세',
                         'https://finance.yahoo.com/quote/ACME/', 'fixture',
                         datetime.now(timezone.utc).isoformat(), kind='quote',
                         symbols=['ACME'])
        with patch('collectors.yahoo',
                   return_value=([quote],
                                 ['ACME: Yahoo RSS 뉴스 실패 (HTTP 429 (rate limit))'])), \
                patch('collectors.gdelt_news', side_effect=gdelt_side_effect), \
                patch('official_sources.collect_official',
                      return_value={'sources': [], 'warnings': [], 'dossiers': {}}):
            return portfolio_bundle(snapshot, config)

    def test_yahoo_rss_429_gdelt_news_resolves_the_gap(self):
        item = evidence('GDELT', 'Acme Corp shares rise', 'https://example.com/a',
                        'example.com', datetime.now(timezone.utc).isoformat(),
                        symbols=['ACME'])
        bundle = self.bundle(lambda *a, **kw: [item])
        self.assertFalse(any('Yahoo RSS 뉴스 실패' in w
                             for w in bundle['warnings']))
        self.assertTrue(any('대체 채널 확보' in w for w in bundle['warnings']))
        for warning in bundle['warnings']:
            self.assert_info(warning, bundle['sources'], symbols=['ACME'])
        gdelt_item = [s for s in bundle['sources'] if s['provider'] == 'GDELT'][0]
        self.assertIn('HTTP 429', gdelt_item['fallback_reason'])

    def test_yahoo_rss_and_gdelt_both_fail_stays_partial(self):
        bundle = self.bundle(
            CollectionError('x', 'HTTP 429 (rate limit)'))
        gap = [w for w in bundle['warnings'] if 'Yahoo RSS 뉴스 실패' in w]
        self.assertEqual(len(gap), 1)
        self.assertIn('GDELT 대체도 확보 못함', gap[0])
        self.assert_gap(gap[0])


def fund_snapshot(symbol='VOO'):
    return {'positions': [{'symbol': symbol, 'name': symbol + ' ETF',
                           'market': 'NASDAQ', 'currency': 'USD',
                           'price_quality': 'fixture'}],
            'warnings': []}


def sec_doc(symbol='VOO'):
    return (f'<p>{symbol} Ticker: {symbol}. Investment objective: this '
            'fixture fund seeks to track an index. Principal investment '
            'strategies use an indexing approach. Total annual fund '
            'operating expenses are disclosed in the fee table.</p>').encode()


class EtfDocumentChannelTests(ChannelCase):
    def test_issuer_403_then_dynamic_sec_497k_completes(self):
        def fetch(url, **kwargs):
            if urlparse(url).hostname and (urlparse(url).hostname == 'vanguard.com' or urlparse(url).hostname.endswith('.vanguard.com')):
                raise OfficialError('IR', 'HTTP_403')
            if url.endswith('company_tickers.json'):
                return {'0': {'cik_str': 36405, 'ticker': 'VOO',
                              'title': 'VANGUARD INDEX FUNDS'}}
            if '/submissions/' in url:
                return {'cik': 36405, 'filings': {'recent': {
                    'form': ['497K', 'N-CSR'],
                    'filingDate': [recent_day(30), recent_day(10)],
                    'accessionNumber': ['0000036405-26-000001',
                                        '0000036405-26-000002'],
                    'primaryDocument': ['voo497k.htm', 'ncsr.htm'],
                    'reportDate': [recent_day(60), recent_day(90)]}}}
            if url.endswith('voo497k.htm'):
                return sec_doc('VOO')
            raise AssertionError(url)

        with patch.dict(os.environ, ENV), \
                patch('official_sources.PublicCache') as cache:
            cache.return_value.get.side_effect = fetch
            cache.return_value.drain_fallback_warnings.return_value = []
            result = collect_official(fund_snapshot('VOO'), {})
        self.assertTrue(result['dossiers']['VOO']['source_ids'])
        self.assertTrue(all(s['provider'] == 'SEC' for s in result['sources']))
        self.assertIn('497K', result['sources'][0]['content_scope'])
        self.assertIn('HTTP_403', result['sources'][0]['fallback_reason'])
        for warning in result['warnings']:
            self.assert_info(warning, result['sources'], symbols=['VOO'])

    def test_no_documents_key_uses_sec_dynamic_channel(self):
        # No documents key at all: the SEC dynamic channel is the
        # product-document path.
        def fetch(url, **kwargs):
            if url.endswith('company_tickers.json'):
                return {'0': {'cik_str': 111, 'ticker': 'QQQM', 'title': 'FUND'}}
            if '/submissions/' in url:
                return {'cik': 111, 'filings': {'recent': {
                    'form': ['497K'], 'filingDate': [recent_day(5)],
                    'accessionNumber': ['0000000111-26-000001'],
                    'primaryDocument': ['qqqm.htm'],
                    'reportDate': [recent_day(40)]}}}
            return sec_doc('QQQM')

        with patch.dict(os.environ, ENV), \
                patch('official_sources.PublicCache') as cache:
            cache.return_value.get.side_effect = fetch
            cache.return_value.drain_fallback_warnings.return_value = []
            result = collect_official(fund_snapshot('QQQM'), {})
        self.assertTrue(result['dossiers']['QQQM']['source_ids'])

    def test_empty_documents_is_an_opt_out(self):
        # documents: [] is the restored opt-out of the automatic
        # channel: no SEC lookup, disclosed informationally, and
        # removing the key re-enables it (previous test).
        with patch.dict(os.environ, ENV), \
                patch('official_sources.PublicCache') as cache:
            cache.return_value.drain_fallback_warnings.return_value = []
            result = collect_official(
                fund_snapshot('QQQM'),
                {'instruments': {'QQQM': {'documents': []}}})
        cache.return_value.get.assert_not_called()
        self.assertFalse(result['dossiers']['QQQM']['source_ids'])
        for warning in result['warnings']:
            self.assert_info(warning, symbols=['QQQM'])

    def test_skip_official_documents_is_the_explicit_opt_out(self):
        with patch.dict(os.environ, ENV), \
                patch('official_sources.PublicCache') as cache:
            cache.return_value.drain_fallback_warnings.return_value = []
            result = collect_official(
                fund_snapshot('QQQM'),
                {'instruments': {'QQQM': {'documents': [],
                                          'skip_official_documents': True}}})
        cache.return_value.get.assert_not_called()
        self.assertFalse(result['dossiers']['QQQM']['source_ids'])

    def test_all_document_channels_fail_stays_partial(self):
        with patch.dict(os.environ, ENV), \
                patch('official_sources.PublicCache') as cache:
            cache.return_value.get.side_effect = OfficialError('IR', 'HTTP_429')
            cache.return_value.drain_fallback_warnings.return_value = []
            result = collect_official(fund_snapshot('VOO'), {})
        self.assertFalse(result['dossiers']['VOO']['source_ids'])
        gaps = [w for w in result['warnings']
                if classify_collection_warning(w, assume_collection=True)]
        self.assertTrue(gaps)
        self.assertTrue(any('HTTP_429' in w for w in gaps))

    def test_other_series_document_is_skipped_for_matching_one(self):
        # The newer filing is another series (Ticker: BND) that also
        # mentions QQQM once; a bare ticker mention is not identity,
        # so the scan continues to the matching document.
        def fetch(url, **kwargs):
            if url.endswith('company_tickers.json'):
                return {'0': {'cik_str': 222, 'ticker': 'QQQM',
                              'title': 'TRUST'}}
            if '/submissions/' in url:
                return {'cik': 222, 'tickers': ['QQQM', 'BND'],
                        'filings': {'recent': {
                            'form': ['497K', '497K'],
                            'filingDate': [recent_day(5), recent_day(50)],
                            'accessionNumber': ['0000000222-26-000002',
                                                '0000000222-26-000001'],
                            'primaryDocument': ['other.htm', 'qqqm.htm'],
                            'reportDate': [recent_day(30), recent_day(80)]}}}
            if url.endswith('other.htm'):
                return sec_doc('BND') + b'<p>Compare QQQM performance.</p>'
            return sec_doc('QQQM')

        with patch.dict(os.environ, ENV), \
                patch('official_sources.PublicCache') as cache:
            cache.return_value.get.side_effect = fetch
            cache.return_value.drain_fallback_warnings.return_value = []
            result = collect_official(fund_snapshot('QQQM'), {})
        self.assertTrue(result['dossiers']['QQQM']['source_ids'])
        self.assertTrue(all('qqqm.htm' in s['url'] for s in result['sources']))

    def test_skip_does_not_disable_user_documents(self):
        # skip_official_documents disables only the automatic SEC
        # channel; a user-specified document is still attempted.
        def fetch(url, **kwargs):
            if urlparse(url).hostname == 'example.com':
                return sec_doc('QQQM')
            raise AssertionError(url)

        with patch.dict(os.environ, ENV), \
                patch('official_sources.PublicCache') as cache:
            cache.return_value.get.side_effect = fetch
            cache.return_value.drain_fallback_warnings.return_value = []
            result = collect_official(
                fund_snapshot('QQQM'),
                {'instruments': {'QQQM': {
                    'skip_official_documents': True,
                    'documents': [{'title': 'fixture doc',
                                   'url': 'https://example.com/qqqm'}]}}})
        self.assertTrue(result['dossiers']['QQQM']['source_ids'])

    def test_missing_sec_user_agent_is_informational_skip(self):
        with patch.dict(os.environ, {'SEC_USER_AGENT': ''}), \
                patch('official_sources.PublicCache') as cache:
            cache.return_value.drain_fallback_warnings.return_value = []
            result = collect_official(fund_snapshot('QQQM'), {})
        self.assertFalse(result['dossiers']['QQQM']['source_ids'])
        self.assertTrue(any('SEC_USER_AGENT 미설정' in w
                            for w in result['warnings']))
        for warning in result['warnings']:
            self.assert_info(warning, symbols=['QQQM'])


class LatencyBudgetTests(ChannelCase):
    def test_fred_api_success_is_cached_and_single_attempt(self):
        meta = {'seriess': [{'title': 'Fixture', 'units': 'Percent',
                             'frequency': 'Daily',
                             'last_updated': '2026-12-29 07:00:00-06'}]}
        rows = {'observations': [{'date': recent_day(1), 'value': '4.25'}]}
        with patch('collectors.request', side_effect=[meta, rows]) as req:
            first = collectors.fred('DGS10', 'fixture-key')
            second = collectors.fred('DGS10', 'fixture-key')
        self.assertEqual(req.call_count, 2)  # second call served from cache
        for call in req.call_args_list:
            self.assertEqual(call.kwargs.get('attempts'), 1)
        self.assertEqual(first[0]['id'], second[0]['id'])

    def test_cached_csv_served_while_channel_rests(self):
        with patch('collectors.request',
                   return_value=fred_csv_payload('DGS10')):
            fred_csv('DGS10')
        collectors._CHANNEL_REST['fredgraph_csv'] = \
            collectors.time.monotonic() + 120.0
        with patch('collectors.request') as req:
            items = fred_csv('DGS10')
        req.assert_not_called()
        self.assertEqual(len(items), 1)

    def test_treasury_xml_downloaded_once_for_all_maturities(self):
        xml = ('<QR><G_NEW_DATE><NEW_DATE>'
               + datetime.now(timezone.utc).strftime('%m-%d-%Y')
               + '</NEW_DATE><BC_2YEAR>4.10</BC_2YEAR>'
                 '<BC_10YEAR>4.31</BC_10YEAR></G_NEW_DATE></QR>').encode()
        with patch('collectors.request', return_value=xml) as req:
            treasury_par_yield('DGS2')
            treasury_par_yield('DGS10')
        req.assert_called_once()

    def test_feed_chain_caps_alternate_urls_and_deadline(self):
        feed = {'name': 'FixtureFeed', 'url': 'https://example.com/a.xml',
                'alternate_urls': [f'https://example.com/{i}.xml'
                                   for i in range(6)]}
        with patch('collectors.rss',
                   side_effect=CollectionError('x', 'HTTP 429')) as rss, \
                patch('collectors.gdelt_news',
                      side_effect=CollectionError('x', 'HTTP 429')):
            with self.assertRaises(CollectionError):
                macro_feed_chain(feed)
        # Primary + at most two configured alternates.
        self.assertEqual(rss.call_count, 3)
        # An already-expired deadline starts no channel at all.
        with patch('collectors.rss') as rss, \
                patch('collectors.gdelt_news',
                      side_effect=CollectionError('x', '수집 시간 예산 초과')):
            with self.assertRaises(CollectionError) as caught:
                macro_feed_chain(
                    feed, deadline=collectors.time.monotonic() - 1)
        rss.assert_not_called()
        self.assertIn('시간 예산', caught.exception.label)

    def test_gdelt_429_rests_channel_and_success_clears(self):
        with patch('collectors.request', return_value=None), \
                patch('collectors.request_error_label',
                      return_value='HTTP 429 (rate limit)'):
            with self.assertRaises(CollectionError):
                gdelt_news('"Acme Corp"')
        with patch('collectors.request') as req:
            with self.assertRaises(CollectionError) as caught:
                gdelt_news('"Other Corp"')
        req.assert_not_called()
        self.assertIn('휴식 중', caught.exception.label)

    def test_channel_cache_size_is_capped(self):
        for index in range(collectors._CHANNEL_CACHE_MAX + 20):
            collectors._channel_cached(('fixture', index),
                                       lambda i=index: [i])
        self.assertLessEqual(len(collectors._CHANNEL_CACHE),
                             collectors._CHANNEL_CACHE_MAX)


if __name__ == '__main__':
    unittest.main()
