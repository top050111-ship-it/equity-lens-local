# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Worker B regressions: S-1 financials, adjusted-close basis, FRED
freshness, Yahoo Retry-After, FCF/cash-conversion reasons, explicit
stale-cache and quote-cache freshness. Offline fixtures only."""
import json
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import collectors
from collectors import fred_evidence, reset_yahoo_cache, yahoo
from common import NetworkError
from financials import (comparable_period, compute_metrics, deduplicate_records,
                        financial_evidence, financial_summaries, sec_records)
from price_history import get_price_history
from research_render import financial_summary as render_financial_summary
from research_runtime import run_technical_agent
from official_sources import OfficialError, PublicCache
from price_history import PriceHistoryUnavailable, _fetch_with_retry
from technical_analysis import analyze_technical
from tests.test_research import record, sec_payload, sec_row


class RegistrationStatementTests(TestCase):
    def test_s1_financials_included_and_named(self):
        rows, warnings = sec_records(
            sec_payload([{**sec_row(), 'form': 'S-1'}]), 'SPCX', cutoff='2026-11-16')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['form'], 'S-1')
        self.assertTrue(rows[0]['registration_statement'])
        self.assertTrue(any('등록신고서' in w and 'S-1' in w for w in warnings))
        sources = financial_evidence(rows, 'SPCX', '1')
        body = json.loads(sources[0]['content'])
        self.assertEqual(body['form'], 'S-1')
        self.assertTrue(body['registration_statement'])

    def test_periodic_supersedes_registration_same_day(self):
        rows, _ = sec_records(sec_payload([
            {**sec_row(value=100), 'form': 'S-1'},
            sec_row(value=120),
        ]), 'SPCX', cutoff='2026-11-16')
        self.assertEqual([(r['value'], r['form']) for r in rows],
                         [('120', '10-Q')])


class AdjustedBasisTests(TestCase):
    def test_complete_adjusted_switches_basis(self):
        closes = [100.0] * 20 + [95.0]
        result = analyze_technical('ACME', closes, [1000.0] * 21,
                                   adjusted_closes=[95.0] * 21)
        self.assertIn('조정종가', result['price_basis'])
        self.assertEqual(result['indicators']['ma']['ma20'], 95.0)
        self.assertEqual(
            result['indicators']['support_resistance']['basis'], '조정종가 극값')

    def test_incomplete_adjusted_keeps_warning(self):
        adjusted = [95.0] * 20 + [None]
        result = analyze_technical('ACME', [100.0] * 21, [1000.0] * 21,
                                   adjusted_closes=adjusted)
        self.assertNotIn('조정종가(', result['price_basis'])
        self.assertTrue(any('누락' in w and '왜곡' in w
                            for w in result['warnings']))

    def test_no_adjusted_warns(self):
        result = analyze_technical('ACME', [100.0] * 21, [1000.0] * 21)
        self.assertTrue(any('조정종가가 없어' in w for w in result['warnings']))


class FredFreshnessTests(TestCase):
    def test_stale_and_observed_at_and_revision(self):
        source = fred_evidence(
            'DGS10',
            dict(title='10Y', units='Percent', frequency='Daily',
                 last_updated='2026-01-05 07:00:00-06'),
            [{'date': '2026-01-02', 'value': '4.1',
              'realtime_start': '2026-01-05', 'realtime_end': '9999-12-31'}],
            now=datetime(2026, 2, 1, tzinfo=timezone.utc))
        self.assertEqual(source['observed_at'], '2026-01-05T07:00:00-06:00')
        self.assertIn('stale', source['quality'])
        self.assertTrue(any('stale' in w for w in source['warnings']))
        body = json.loads(source['content'])
        self.assertTrue(body['freshness']['stale'])
        self.assertEqual(body['revision']['realtime_start'], '2026-01-05')

    def test_fresh_monthly_not_stale(self):
        source = fred_evidence(
            'CPIAUCSL',
            dict(title='CPI', units='Index', frequency='Monthly',
                 last_updated='2026-12-10'),
            [{'date': '2026-11-01', 'value': '310'}],
            now=datetime(2026, 12, 30, tzinfo=timezone.utc))
        self.assertFalse(json.loads(source['content'])['freshness']['stale'])
        self.assertEqual(source['observed_at'], '2026-12-10T00:00:00+00:00')


class RetryAfterTests(TestCase):
    def test_retry_after_within_cap_retries_bounded(self):
        sleeps = []
        fetch = Mock(side_effect=[
            PriceHistoryUnavailable('HTTP 429', retry_after=2),
            {'ok': True}])
        payload, attempts, error = _fetch_with_retry(
            fetch, 'ACME', '1y', 5, 3, sleeps.append)
        self.assertEqual(payload, {'ok': True})
        self.assertEqual(attempts, 2)
        self.assertIsNone(error)
        self.assertEqual(sleeps, [2])

    def test_long_retry_after_and_bare_429_fail_fast(self):
        for exc in (PriceHistoryUnavailable('HTTP 429', retry_after=120),
                    PriceHistoryUnavailable('HTTP 429')):
            fetch = Mock(side_effect=exc)
            payload, attempts, error = _fetch_with_retry(
                fetch, 'ACME', '1y', 5, 3, lambda _: None)
            self.assertIsNone(payload)
            self.assertEqual(attempts, 1)
            self.assertIs(error, exc)

    def test_attempts_capped(self):
        fetch = Mock(side_effect=RuntimeError('down'))
        _, attempts, _ = _fetch_with_retry(
            fetch, 'ACME', '1y', 5, 99, lambda _: None)
        self.assertEqual(attempts, 3)
        self.assertEqual(fetch.call_count, 3)


class MetricReasonTests(TestCase):
    def test_negative_fcf_sign_and_reason(self):
        metrics, _ = compute_metrics(
            [record('operating_cashflow', '-10'),
             record('ppe_purchases', '20')], 'TEST')
        fcf = metrics[0]
        self.assertEqual(fcf['value'], '-30.00')
        self.assertEqual(fcf['display_value'], '-30.00 USD')
        self.assertEqual(fcf['sign'], 'negative')
        self.assertIn('음수', fcf['note'])
        self.assertIn('영업현금흐름 자체가 음수', fcf['note'])

    def test_negative_capex_named_not_abs(self):
        warnings = []
        metrics, _ = compute_metrics(
            [record('operating_cashflow', '10'),
             record('ppe_purchases', '-20')], 'TEST', warnings)
        self.assertFalse(metrics)
        self.assertTrue(any('FCF' in w and '절댓값' in w for w in warnings))

    def test_loss_cash_conversion_reason(self):
        warnings = []
        metrics, _ = compute_metrics(
            [record('operating_cashflow', '10'),
             record('net_income', '-20')], 'TEST', warnings)
        self.assertFalse(any(m['name'] == 'cash_conversion' for m in metrics))
        self.assertTrue(any('현금전환비율' in w and '순손실' in w
                            for w in warnings))


class StaleCacheTests(TestCase):
    def _seed_cache(self, directory, stored_at):
        cache = PublicCache(directory)
        with patch('official_sources.request',
                   return_value={'status': '000'}):
            cache.get('https://example.com', provider='DART')
        path = next(Path(directory).glob('*.json'))
        stored = json.loads(path.read_text())
        stored['at'] = stored_at
        path.write_text(json.dumps(stored))
        return cache

    def test_exactly_seven_days_old_cache_is_the_last_fallback(self):
        # Boundary: age == MAX_STALE_FALLBACK_SECONDS (exactly 7 days)
        # may still stand in for a failed live request, with the
        # explicit stale warning; one second older may not.  The clock
        # is pinned so the boundary is exact, not racy.
        stored_at = 1_700_000_000.0
        limit = PublicCache.MAX_STALE_FALLBACK_SECONDS
        self.assertEqual(limit, 7 * 86400)
        with tempfile.TemporaryDirectory() as directory:
            cache = self._seed_cache(directory, stored_at)
            fake_time = Mock()
            fake_time.time.return_value = stored_at + limit
            warnings = []
            with patch('official_sources.time', fake_time), \
                    patch('official_sources.request',
                          side_effect=TimeoutError):
                value = cache.get('https://example.com', provider='DART',
                                  ttl=0, warnings=warnings)
            self.assertEqual(value, {'status': '000'})
            self.assertTrue(any('만료 캐시 사용' in w and '최대 7일' in w
                                for w in warnings), warnings)
            fake_time.time.return_value = stored_at + limit + 1
            with patch('official_sources.time', fake_time), \
                    patch('official_sources.request',
                          side_effect=TimeoutError):
                with self.assertRaises(OfficialError):
                    cache.get('https://example.com', provider='DART', ttl=0)

    def test_too_old_expired_cache_not_used(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = PublicCache(directory)
            with patch('official_sources.request',
                       return_value={'status': '000'}):
                cache.get('https://example.com', provider='DART')
            path = next(Path(directory).glob('*.json'))
            stored = json.loads(path.read_text())
            stored['at'] = time.time() - 8 * 86400
            path.write_text(json.dumps(stored))
            with patch('official_sources.request', side_effect=TimeoutError):
                with self.assertRaises(OfficialError):
                    cache.get('https://example.com', provider='DART', ttl=0)


class QuoteCacheFreshnessTests(TestCase):
    def tearDown(self):
        reset_yahoo_cache()

    def test_cached_quote_names_age_and_regrades(self):
        reset_yahoo_cache()
        old = datetime.now(timezone.utc).isoformat()
        quote = {'kind': 'quote', 'provider': 'Yahoo Finance',
                 'observed_at': '2020-01-01T00:00:00+00:00',
                 'quality': '최근 관측'}
        with patch('collectors._yahoo_worker', return_value=([quote], [])):
            yahoo('ACME', 0)
            items, warnings = yahoo('ACME', 0)
        self.assertTrue(any('시세 캐시 사용' in w and 'TTL 300초' in w
                            for w in warnings), warnings)
        self.assertEqual(items[0]['quality'], '오래된 관측 또는 휴장')
        self.assertTrue(old)  # fixture sanity, no network involved


class CrossReviewCollectionFixTests(TestCase):
    """Cross-review fixes: form priority, FRED period-end staleness,
    quote/price-history cache age honesty, stale-fallback scope."""

    def tearDown(self):
        reset_yahoo_cache()

    # 1. A late S-1 must not overwrite a periodic report.
    def test_late_registration_does_not_overwrite_periodic(self):
        rows, _ = sec_records(sec_payload([
            sec_row(value=120, filed='2026-05-01'),
            {**sec_row(value=100, filed='2026-09-01'), 'form': 'S-1/A'},
        ]), 'SPCX', cutoff='2026-11-16')
        self.assertEqual([(r['value'], r['form']) for r in rows],
                         [('120', '10-Q')])
        # Latest periodic amendment still wins within periodic forms.
        rows, _ = sec_records(sec_payload([
            sec_row(value=120, filed='2026-05-01'),
            {**sec_row(value=130, filed='2026-06-01'), 'form': '10-Q/A'},
            {**sec_row(value=100, filed='2026-09-01'), 'form': 'S-1'},
        ]), 'SPCX', cutoff='2026-11-16')
        self.assertEqual(rows[0]['value'], '130')
        # Deduplication applies the same rule to merged records.
        periodic = record(value='120', form='10-Q',
                          registration_statement=False)
        registration = record(value='100', form='S-1',
                              registration_statement=True)
        registration['filed'] = '2026-09-01'
        deduped, _ = deduplicate_records([registration, periodic])
        self.assertEqual(deduped[0]['value'], '120')

    # 2. form/registration_statement propagate; cross-form comparison flagged.
    def test_form_propagates_to_summaries_and_metric_inputs(self):
        current = record(value='120', form='10-Q',
                         registration_statement=False)
        prior = record(value='100', start='2025-01-01', end='2025-03-31',
                       form='S-1', registration_statement=True)
        prior['evidence_id'] = 'Eprior'
        summaries = financial_summaries([current], 'TEST')
        body = json.loads(summaries[0]['content'])
        self.assertEqual(body['forms'], ['10-Q'])
        self.assertFalse(body['registration_statement'])
        self.assertEqual(body['facts'][0]['form'], '10-Q')
        warnings = []
        metrics, _ = compute_metrics([current, prior], 'TEST', warnings)
        yoy = next(m for m in metrics if m['name'] == 'revenue_yoy')
        self.assertEqual([i['form'] for i in yoy['inputs']], ['10-Q', 'S-1'])
        self.assertEqual([i['registration_statement'] for i in yoy['inputs']],
                         [False, True])
        self.assertIn('공시 양식 차이', yoy['note'])
        self.assertTrue(any('공시 양식 차이' in w for w in warnings))
        rendered = '\n'.join(render_financial_summary([current, prior]))
        self.assertIn('양식 차이: S-1→10-Q', rendered)

    def test_comparable_period_prefers_same_form_kind(self):
        current = record(value='120', form='10-Q',
                         registration_statement=False)
        prior_periodic = record(value='100', start='2025-01-01',
                                end='2025-03-31', form='10-Q',
                                registration_statement=False)
        prior_s1 = record(value='90', start='2025-01-01', end='2025-03-31',
                          form='S-1', registration_statement=True)
        chosen = comparable_period(current, [prior_s1, prior_periodic])
        self.assertEqual(chosen['form'], '10-Q')

    # 3. FRED staleness from period end + publication grace.
    def test_quarterly_normal_value_not_stale(self):
        source = fred_evidence(
            'GDPC1',
            dict(title='GDP', units='Billions', frequency='Quarterly',
                 last_updated='2026-06-25 07:00:00-05'),
            [{'date': '2026-01-01', 'value': '23000'}],
            now=datetime(2026, 7, 20, tzinfo=timezone.utc))
        body = json.loads(source['content'])
        self.assertFalse(body['freshness']['stale'])
        self.assertEqual(body['freshness']['period_end'], '2026-03-31')
        self.assertEqual(source['quality'], '최근 관측')

    def test_unknown_frequency_not_asserted_recent(self):
        source = fred_evidence(
            'XXXX',
            dict(title='X', units='Index', frequency='Irregular',
                 last_updated='2026-12-29'),
            [{'date': '2026-12-01', 'value': '1'}],
            now=datetime(2026, 12, 30, tzinfo=timezone.utc))
        body = json.loads(source['content'])
        self.assertIsNone(body['freshness']['stale'])
        self.assertEqual(source['quality'], '신선도 판정 불가')
        self.assertTrue(any('판정할 수 없습니다' in w
                            for w in source['warnings']))

    def test_old_last_updated_is_stale_even_if_period_recent(self):
        source = fred_evidence(
            'DGS10',
            dict(title='10Y', units='Percent', frequency='Daily',
                 last_updated='2025-01-05 07:00:00-06'),
            [{'date': '2026-01-30', 'value': '4.1'}],
            now=datetime(2026, 2, 1, tzinfo=timezone.utc))
        body = json.loads(source['content'])
        self.assertTrue(body['freshness']['stale'])
        self.assertTrue(any('last_updated' in w and '초과' in w
                            for w in source['warnings']))

    # 4. Quote cache age is the quote's age, preserved through merges.
    def test_merged_quote_news_cache_age_preserved(self):
        reset_yahoo_cache()
        quote = {'kind': 'quote', 'provider': 'Yahoo Finance',
                 'observed_at': datetime.now(timezone.utc).isoformat(),
                 'quality': '최근 관측'}
        stored = time.monotonic() - 290
        collectors._YAHOO_CACHE[('ACME', 0, True, None)] = (
            stored, ([quote], []), stored)
        news = {'kind': 'news', 'provider': 'Yahoo Finance',
                'observed_at': datetime.now(timezone.utc).isoformat()}
        with patch('collectors._yahoo_worker', return_value=([news], [])):
            _items, warnings = yahoo('ACME', 8)
            _items, hit_warnings = yahoo('ACME', 8)
        self.assertTrue(any('약 290초 전 수집' in w for w in warnings),
                        warnings)
        # The merged entry must not reset the quote age to ~0.
        self.assertTrue(any('약 290초 전 수집' in w for w in hit_warnings),
                        hit_warnings)

    def test_quote_less_cache_gets_no_quote_cache_warning(self):
        reset_yahoo_cache()
        stored = time.monotonic() - 60
        collectors._YAHOO_CACHE[('ACME', 0, True, None)] = (
            stored, ([], ['Yahoo 실패']), None)
        with patch('collectors.fetch_naver_quote',
                   side_effect=ValueError('down')):
            items, warnings = yahoo('ACME', 0)
        self.assertFalse(any(i.get('kind') == 'quote' for i in items))
        self.assertFalse(any('시세 캐시 사용' in w for w in warnings),
                         warnings)

    def test_fresh_naver_quote_named_as_new_not_cached(self):
        reset_yahoo_cache()
        stored = time.monotonic() - 290
        collectors._YAHOO_CACHE[('ACME', 0, True, None)] = (
            stored, ([], ['Yahoo 실패']), None)
        alternate = {'provider': '네이버페이 증권(미국)',
                     'url': 'https://m.stock.naver.com/worldstock/stock/ACME/total',
                     'price': '120',
                     'observed_at': datetime.now(timezone.utc).isoformat(),
                     'currency': 'USD'}
        with patch('collectors.fetch_naver_quote', return_value=alternate):
            items, warnings = yahoo('ACME', 0)
            _items, hit_warnings = yahoo('ACME', 0)
        self.assertTrue(any(i.get('kind') == 'quote' for i in items))
        self.assertTrue(any('새로 수집' in w for w in warnings), warnings)
        self.assertFalse(any('시세 캐시 사용' in w for w in warnings),
                         warnings)
        # Next hit ages from the Naver collection, not the failure.
        self.assertTrue(any('약 0초 전 수집' in w for w in hit_warnings),
                        hit_warnings)

    # 5. Price-history cache age/warning and adjusted price_basis.
    def _yahoo_chart(self, adjusted):
        stamps = [datetime(2026, 12, day, 14, 30,
                           tzinfo=timezone.utc).timestamp()
                  for day in (28, 29)]
        indicators = {'quote': [{'close': [100.0, 101.0],
                                 'volume': [1000, 1000]}]}
        if adjusted is not None:
            indicators['adjclose'] = [{'adjclose': adjusted}]
        return {'chart': {'result': [{
            'meta': {'symbol': 'ACME', 'currency': 'USD',
                     'exchangeTimezoneName': 'America/New_York',
                     'instrumentType': 'EQUITY'},
            'timestamp': stamps, 'indicators': indicators}]}}

    def test_price_history_cache_age_and_adjusted_basis(self):
        now_epoch = datetime(2026, 12, 30, 12, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as directory:
            first = get_price_history(
                'ACME', cache_dir=directory, now=now_epoch,
                fetch=Mock(return_value=self._yahoo_chart([99.0, 100.0])))
            self.assertEqual(first['price_basis'], '조정종가(배당·분할 조정)')
            second = get_price_history(
                'ACME', cache_dir=directory, now=now_epoch + 3600,
                fetch=Mock(side_effect=AssertionError('cache hit expected')))
        self.assertTrue(second['cached'])
        self.assertEqual(second['cache_age_seconds'], 3600)
        self.assertTrue(any('가격 이력 캐시 사용' in w and '1.0시간' in w
                            for w in second['warnings']))
        self.assertEqual(second['price_basis'], '조정종가(배당·분할 조정)')

    def test_price_history_incomplete_adjusted_stays_raw(self):
        now_epoch = datetime(2026, 12, 30, 12, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as directory:
            result = get_price_history(
                'ACME', cache_dir=directory, now=now_epoch,
                fetch=Mock(return_value=self._yahoo_chart([99.0, None])))
        self.assertIn('원시 종가', result['price_basis'])

    def test_price_history_expired_fallback_named_with_age(self):
        now_epoch = datetime(2026, 12, 30, 12, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as directory:
            get_price_history(
                'ACME', cache_dir=directory, now=now_epoch,
                fetch=Mock(return_value=self._yahoo_chart([99.0, 100.0])))
            with patch('price_history.fetch_alternate',
                       side_effect=NetworkError(403)):
                result = get_price_history(
                    'ACME', cache_dir=directory, import_dir=directory,
                    now=now_epoch + 2 * 86400, sleep=lambda _: None,
                    fetch=Mock(side_effect=RuntimeError('down')))
        self.assertTrue(result['cached'])
        self.assertEqual(result['cache_age_seconds'], 2 * 86400)
        self.assertTrue(any('만료된 가격 이력 캐시' in w
                            for w in result['warnings']))

    def test_research_runtime_status_reflects_adjusted_basis_and_cache(self):
        closes = [100.0] * 21
        history = {'status': 'ok', 'symbol': 'ACME', 'yahoo_symbol': 'ACME',
                   'closes': closes, 'volumes': [1000.0] * 21,
                   'dates': [f'2026-12-{day:02d}' for day in range(1, 22)],
                   'adjusted_closes': [99.0] * 21,
                   'price_basis': '원시 종가(배당·분할 미조정)',
                   'currency': 'USD', 'cached': True,
                   'cache_age_seconds': 3600,
                   'warnings': ['ACME: 가격 이력 캐시 사용 (약 1.0시간 전 수집)'],
                   'data_points': 21, 'as_of': '2026-12-21', 'attempts': 0,
                   'source': 'Yahoo Finance chart'}
        snapshot = {'positions': [{'symbol': 'ACME', 'market': 'NASDAQ',
                                   'currency': 'USD'}]}
        result = run_technical_agent(
            snapshot, [], price_history_fn=lambda symbol, *, yahoo_symbol: history)
        status = result['price_history_status']['ACME']
        self.assertEqual(status['price_basis'], '조정종가(배당·분할 조정)')
        self.assertEqual(status['cache_age_seconds'], 3600)
        self.assertTrue(any('캐시 사용' in w for w in
                            result['technical_analysis']['ACME']['warnings']))

    # 6. README wording matches the adjusted-close basis and cache scope.
    def test_readme_adjusted_basis_and_hosted_cache_scope(self):
        readme = (Path(__file__).resolve().parents[2]
                  / 'README.md').read_text(encoding='utf-8')
        self.assertIn('조정종가가 전 세션 완전하면 조정종가 기준으로', readme)
        self.assertIn('호스팅에서는 만료된 가격 이력 캐시를', readme)
        self.assertNotIn('최근 1년의 일반 종가·거래량을 사용합니다', readme)

    # 7. FCF negative causes are exact, not duplicated.
    def test_fcf_causes_exact(self):
        def note(ocf, capex):
            metrics, _ = compute_metrics(
                [record('operating_cashflow', ocf),
                 record('ppe_purchases', capex)], 'TEST')
            return next(m for m in metrics
                        if m['name'] == 'fcf_ppe_proxy')['note']
        zero_capex = note('-10', '0')
        self.assertIn('영업현금흐름 자체가 음수', zero_capex)
        self.assertNotIn('초과', zero_capex)
        self.assertNotIn('더해짐', zero_capex)
        excess = note('10', '20')
        self.assertIn('초과', excess)
        self.assertNotIn('자체가 음수', excess)
        both = note('-10', '20')
        self.assertIn('자체가 음수', both)
        self.assertIn('더해짐', both)
        self.assertNotIn('초과', both)

    # 8. Expired official cache: transient only, identified warnings.
    def _seed_expired_cache(self, directory):
        cache = PublicCache(directory)
        with patch('official_sources.request',
                   return_value={'status': '000'}):
            cache.get('https://data.sec.gov/api/xbrl/companyfacts/CIK1.json',
                      provider='SEC')
        path = next(Path(directory).glob('*.json'))
        stored = json.loads(path.read_text())
        stored['at'] = time.time() - 2 * 86400
        path.write_text(json.dumps(stored))
        return cache

    def test_permanent_errors_do_not_use_expired_cache(self):
        for status in (400, 403, 404, 410):
            with self.subTest(status=status), \
                    tempfile.TemporaryDirectory() as directory:
                cache = self._seed_expired_cache(directory)
                with patch('official_sources.request',
                           side_effect=NetworkError(status)):
                    with self.assertRaises(OfficialError):
                        cache.get(
                            'https://data.sec.gov/api/xbrl/companyfacts/CIK1.json',
                            provider='SEC', ttl=0)
                self.assertEqual(cache.fallback_warnings, [])

    def test_transient_error_uses_expired_cache_with_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = self._seed_expired_cache(directory)
            with patch('official_sources.request',
                       side_effect=NetworkError(503)):
                value = cache.get(
                    'https://data.sec.gov/api/xbrl/companyfacts/CIK1.json',
                    provider='SEC', ttl=0)
        self.assertEqual(value, {'status': '000'})
        self.assertTrue(any('CIK1.json' in w and '만료 캐시' in w
                            for w in cache.fallback_warnings))

    # 9. Missing paired input still names the blank's reason.
    def test_missing_pair_input_reasons(self):
        warnings = []
        compute_metrics([record('operating_cashflow', '10')], 'TEST',
                        warnings)
        self.assertTrue(any('FCF 참고치 미계산' in w and '짝 입력' in w
                            for w in warnings), warnings)
        self.assertTrue(any('현금전환비율' in w and '짝 입력' in w
                            for w in warnings), warnings)
        warnings = []
        compute_metrics([record('revenue', '100')], 'TEST', warnings)
        self.assertTrue(any('영업이익률 미계산' in w and '짝 입력' in w
                            for w in warnings), warnings)
        warnings = []
        compute_metrics([record('operating_income', '20')], 'TEST',
                        warnings)
        self.assertTrue(any('영업이익률 미계산' in w and '매출액' in w
                            for w in warnings), warnings)
