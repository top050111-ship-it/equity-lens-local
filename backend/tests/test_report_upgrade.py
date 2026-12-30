from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from common import NetworkError, evidence, reset_provider_gate
from diagnostics import summarize_report
from evidence_grounding import causal_scope_issues, citation_issues, interpretation_issues
from price_history import get_price_history
from price_history_sources import reset_channel_circuits
from research_render import technical_summary
from research_runtime import attach_technical_analysis, build_section_status
from server import _technical_analysis_list
from technical_analysis import analyze_technical


class ReportUpgradeTests(unittest.TestCase):
    def setUp(self):
        # The provider gate is process-wide; a synthetic 429 in one test
        # must not rest Yahoo for the next.
        reset_provider_gate()
        self.addCleanup(reset_provider_gate)
        # Same for the alternate-channel circuit breaker: these tests
        # mock at request level, below the breaker.
        reset_channel_circuits()
        self.addCleanup(reset_channel_circuits)
    def test_financial_periods_can_be_compared_but_amounts_must_stay_with_their_period(self):
        sources = [
            evidence('SEC', basis, 'https://example.com/filing', {
                'symbol': 'RKLB', 'start': start, 'end': '2025-09-30', 'basis': basis, 'unit': 'USD',
                'facts': [{'metric': 'revenue', 'value': value}],
            }, kind='financial', structured=True)
            for basis, start, value in [('quarter', '2025-07-01', 155080000), ('ytd', '2025-01-01', 420000000)]
        ]
        correct = '3분기 매출은 155080000 USD이고 9개월 누적 매출은 420000000 USD였다.'
        swapped = '3분기 매출은 420000000 USD이고 9개월 누적 매출은 155080000 USD였다.'
        self.assertEqual(interpretation_issues(correct, sources), [])
        self.assertTrue(interpretation_issues(swapped, sources))

    def test_hypothetical_recession_and_nonconsecutive_price_falls(self):
        self.assertEqual(causal_scope_issues('경기 침체 가능성을 재평가해야 한다.', []), [])

        def price_evidence(values):
            return evidence('FRED', 'CPI', 'https://example.com/cpi', {
                'series_id': 'CPIAUCSL',
                'observations': [{'date': f'2025-{index:02d}-01', 'value': value}
                                 for index, value in enumerate(values, 1)],
            }, kind='indicator', structured=True)

        assertion = '디플레이션이 발생했다.'
        self.assertTrue(causal_scope_issues(assertion, [price_evidence([110, 108, 109, 107])]))
        self.assertEqual(causal_scope_issues(assertion, [price_evidence([110, 109, 108])]), [])

    def test_a_quote_cannot_span_multiple_sources(self):
        sources = [
            evidence('SEC', 'Filing', f'https://example.com/{index}', body)
            for index, body in enumerate(['a sufficiently long fragment', 'from another filing'])
        ]
        self.assertTrue(citation_issues('"a sufficiently long fragment Filing from another filing"', sources))

    def test_yahoo_history_is_sorted_in_exchange_time_and_missing_volume_stays_missing(self):
        def epoch(day, hour):
            return datetime(2025, 1, day, hour, tzinfo=timezone.utc).timestamp()

        chart = {'chart': {'result': [{
            'meta': {'exchangeTimezoneName': 'America/New_York'},
            'timestamp': [epoch(3, 21), epoch(3, 1), epoch(3, 17)],
            'indicators': {'quote': [{'close': [105, 100, 102], 'volume': [2000, None, 1000]}]},
        }]}}
        fetch = Mock(return_value=chart)
        with TemporaryDirectory() as path:
            result = get_price_history('RKLB', cache_dir=path, fetch=fetch, now=epoch(6, 22))
            cached = get_price_history('RKLB', cache_dir=path, fetch=fetch, now=epoch(6, 22))
        self.assertEqual(result['dates'], ['2025-01-02', '2025-01-03'])
        self.assertEqual(result['closes'], [100, 105])
        self.assertIsNone(result['volumes'])
        self.assertTrue(cached['cached'])
        self.assertIsNone(cached['volumes'])
        fetch.assert_called_once()

    def test_proxy_denial_is_reported_without_repeating_the_request(self):
        with TemporaryDirectory() as path, patch('common._open_url') as urlopen:
            urlopen.side_effect = URLError(OSError('Tunnel connection failed: 403 Forbidden'))
            result = get_price_history('KRW=X', cache_dir=path, sleep=Mock())
        self.assertEqual(result['status'], 'missing')
        self.assertEqual(result['attempts'], 1)
        self.assertEqual(result['reason'], 'HTTP 403 (proxy tunnel)')
        urlopen.assert_called_once()

    def test_yahoo_429_uses_naver_for_korean_listing_and_preserves_source_in_cache(self):
        day = datetime.now(timezone.utc).date() - timedelta(days=2)
        naver = (f'<?xml version="1.0" encoding="euc-kr"?><protocol><chartdata symbol="005930" name="삼성전자">'
                 f'<item data="{day:%Y%m%d}|70000|72000|69000|71000|34567"/>'
                 '</chartdata></protocol>').encode('cp949')
        with TemporaryDirectory() as path, \
             patch('common._open_url', side_effect=HTTPError('https://example.com', 429, '', {}, None)) as yahoo, \
             patch('price_history_sources.request', return_value=naver) as other:
            result = get_price_history('005930', yahoo_symbol='005930.KS', cache_dir=path)
            cached = get_price_history('005930', yahoo_symbol='005930.KS', cache_dir=path)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['as_of'], day.isoformat())
        self.assertEqual(result['closes'], [71000])
        self.assertEqual(result['volumes'], [34567])
        self.assertEqual(result['source'], '네이버페이 증권')
        self.assertTrue(cached['cached'])
        self.assertEqual(cached['source'], result['source'])
        yahoo.assert_called_once()
        other.assert_called_once()

    def test_yahoo_429_uses_nasdaq_etf_series_in_date_order(self):
        day = datetime.now(timezone.utc).date() - timedelta(days=2)
        previous = day - timedelta(days=1)
        nasdaq = {'data': {'symbol': 'SCHD', 'tradesTable': {'rows': [
            {'date': day.strftime('%m/%d/%Y'), 'close': '$28.50', 'volume': '1,200'},
            {'date': previous.strftime('%m/%d/%Y'), 'close': '$28.20', 'volume': '1,100'},
        ]}}}
        with TemporaryDirectory() as path, \
             patch('common._open_url', side_effect=HTTPError('https://example.com', 429, '', {}, None)), \
             patch('price_history_sources.request', side_effect=[NetworkError(403), nasdaq]) as other:
            result = get_price_history('SCHD', cache_dir=path, asset_type='fund')
        self.assertEqual(result['source'], 'Nasdaq')
        self.assertEqual(result['dates'], [previous.isoformat(), day.isoformat()])
        self.assertEqual(result['closes'], [28.2, 28.5])
        self.assertEqual(result['volumes'], [1100, 1200])
        self.assertEqual(other.call_count, 2)
        self.assertIn('api.stock.naver.com/chart/foreign/item/', other.call_args_list[0].args[0])
        self.assertIn('assetclass=etf', other.call_args.args[0])

    def test_yahoo_429_uses_naver_us_listing_codes_and_caches_provenance(self):
        today = datetime.now(timezone.utc).date()
        day = today - timedelta(days=2)
        prior = day - timedelta(days=1)
        future = today + timedelta(days=2)
        naver = [
            {'localDate': f'{day:%Y%m%d}', 'closePrice': '123.45', 'accumulatedTradingVolume': '12,345'},
            {'localDate': f'{prior:%Y%m%d}', 'closePrice': 120.5, 'accumulatedTradingVolume': 5100},
            {'localDate': f'{future:%Y%m%d}', 'closePrice': 9000},
        ]
        for symbol, market, codes in [
            ('RKLB', 'NASDAQ', ['RKLB.O']),
            ('SPCX', 'NASDAQ', ['SPCX.O']),
            ('SCHD', 'NASDAQ', ['SCHD.O', 'SCHD', 'SCHD.K']),
            ('URA', 'AMEX', ['URA']),
            ('BRK.B', 'NYSE', ['BRKb']),
        ]:
            reset_provider_gate()
            with self.subTest(symbol=symbol), TemporaryDirectory() as path, \
                 patch('common._open_url', side_effect=HTTPError('https://example.com', 429, '', {}, None)) as yahoo, \
                 patch('price_history_sources.request', side_effect=[[]] * (len(codes) - 1) + [naver]) as other:
                result = get_price_history(symbol, yahoo_symbol=symbol.replace('.', '-'), cache_dir=path, market=market)
                cached = get_price_history(symbol, yahoo_symbol=symbol.replace('.', '-'), cache_dir=path, market=market)
            self.assertEqual(result['source'], '네이버페이 증권(미국)')
            self.assertEqual(result['dates'], [prior.isoformat(), day.isoformat()])
            self.assertEqual(result['closes'], [120.5, 123.45])
            self.assertEqual(result['volumes'], [5100, 12345])
            self.assertTrue(cached['cached'])
            self.assertEqual(cached['source'], result['source'])
            self.assertEqual(other.call_count, len(codes))
            for call, code in zip(other.call_args_list, codes):
                self.assertIn(f'api.stock.naver.com/chart/foreign/item/{code}/day?startDateTime=', call.args[0])
            yahoo.assert_called_once()

    def test_public_failure_can_use_csv_and_recent_cache_but_not_old_series(self):
        day = datetime.now(timezone.utc).date() - timedelta(days=2)
        # A real Yahoo daily bar is stamped at the exchange open
        # (09:30 New York = 14:30 UTC), not UTC midnight, which is
        # still the previous New York date.
        timestamp = (datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
                     + timedelta(hours=14, minutes=30)).timestamp()
        chart = {'chart': {'result': [{'timestamp': [timestamp],
                 'indicators': {'quote': [{'close': [100], 'volume': [400]}]}}]}}
        failed = Mock(side_effect=TimeoutError('offline'))
        with TemporaryDirectory() as path, patch('price_history.fetch_alternate', side_effect=NetworkError(403)):
            get_price_history('RKLB', cache_dir=path, fetch=Mock(return_value=chart))
            options = {'cache_dir': path, 'import_dir': path, 'fetch': failed, 'attempts': 1, 'ttl': 0}
            cached = get_price_history('RKLB', **options)
            csv_path = Path(path) / 'SCHD.csv'
            csv_path.write_text(f'Date,Close\n{day.isoformat()},28.5\n', encoding='utf-8')
            imported = get_price_history('SCHD', **options)
            csv_path.write_text('Date,Close\n2000-01-01,28.5\n', encoding='utf-8')
            expired = get_price_history('SCHD', **options)
        self.assertTrue(cached['cached'])
        self.assertEqual(cached['as_of'], day.isoformat())
        self.assertEqual(imported['source'], '사용자 CSV')
        self.assertIsNone(imported['volumes'])
        self.assertEqual(expired['status'], 'missing')

    def test_price_history_failure_names_the_alternate_source(self):
        with TemporaryDirectory() as path, \
             patch('common._open_url', side_effect=HTTPError('https://example.com', 429, '', {}, None)), \
             patch('price_history_sources.request', side_effect=NetworkError(403)):
            result = get_price_history('RKLB', cache_dir=path, import_dir=path)
        self.assertEqual(result['status'], 'missing')
        self.assertIn('네이버페이 증권(미국): HTTP 403', result['reason'])
        self.assertIn('Nasdaq: HTTP 403', result['reason'])

    def test_partial_report_names_the_missing_macro_link(self):
        result = {'research_v2': {'companies': [{'symbol': 'URA', 'status': 'ok', 'macro_status': 'failed',
            'macro_warnings': ['보유 수량 기준: 2026-10-19', '통과한 주장이 없어 이 단계를 실패로 표시합니다.']}]}}
        company = build_section_status(result)['sections']['companies']['companies'][0]
        self.assertIn('통과한 주장이 없어', company['reason'])
        self.assertNotIn('보유 수량 기준', company['reason'])

    def test_invalid_optional_history_does_not_hide_other_symbols_or_mark_them_complete(self):
        report = {'complete': False, 'research_v2': {'companies': [{'symbol': 'RKLB'}]}}
        snapshot = {'positions': [{'symbol': 'RKLB', 'market': 'NASDAQ'},
                                  {'symbol': '005930', 'market': 'KOSPI'}]}
        bad_source = {'kind': 'price_history', 'symbols': ['RKLB'], 'content': '[]'}

        def collect(symbol, *, yahoo_symbol):
            if symbol == 'RKLB':
                return {'status': 'ok', 'closes': [100] * 12}
            self.assertEqual(yahoo_symbol, '005930.KS')
            return {'status': 'missing', 'reason': 'HTTP 429'}

        attach_technical_analysis(report, snapshot, [bad_source], price_history_fn=collect)
        status = build_section_status(report)
        self.assertFalse(report['complete'])
        self.assertEqual(status['sections']['technical_analysis']['status'], 'failed')
        self.assertEqual({t['symbol'] for t in status['missing_items'] if t['section'] == 'technical_analysis'},
                         {'RKLB', '005930'})
        self.assertEqual(summarize_report(report)['sections']['technical_analysis']['status'], 'failed')
        self.assertEqual([x['status'] for x in _technical_analysis_list(report['technical_analysis'])],
                         ['failed', 'failed'])
        markdown = '\n'.join(technical_summary(report))
        self.assertIn('HTTP 429', markdown)
        self.assertIn('12개만 제공되었습니다', markdown)


    def test_flat_price_does_not_emit_an_above_moving_average_signal(self):
        result = analyze_technical('RKLB', [100] * 200)
        self.assertEqual(result['indicators']['trend']['price_vs_ma200'], 'at')
        self.assertFalse(any(signal['indicator'] == 'ma200' for signal in result['signals']))
