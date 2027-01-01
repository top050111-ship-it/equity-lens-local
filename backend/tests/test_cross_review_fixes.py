"""Cross-review fixes (2026-12-20): synthetic/offline regressions only."""
import copy
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import patch

import common
import research_runtime as runtime
import server
from broker import value_snapshot
from common import NetworkError, reset_provider_gate
from evidence_grounding import prohibited_expression_issues
from retention import strip_diagnostics
from tests.test_agents_quality import Stub, P, M
from tests.test_collection_resilience import http_error
from tests.test_transfer import full, config


def source(text):
    return [{'title': '', 'content': text}]


class PreliminaryLatchTests(unittest.TestCase):
    def test_preliminary_save_failure_does_not_discard_final_report(self):
        saved = Event()
        preliminary = {}

        def on_base_report(result):
            preliminary.update(complete=result['complete'],
                               preliminary=result['preliminary'])
            result['portfolio']['section_status'] = 'failed'
            saved.set()
            raise OSError('transient write failure')

        dates = [(date(2025, 1, 1) + timedelta(days=i)).isoformat()
                 for i in range(220)]
        history = {'status': 'ok', 'dates': dates,
                   'closes': [float(100 + i) for i in range(220)],
                   'data_points': 220, 'as_of': dates[-1], 'source': 'fixture'}

        def delayed_history(*args, **kwargs):
            if not saved.wait(timeout=5):
                raise RuntimeError('preliminary report was not saved')
            return history

        with patch('research_runtime.portfolio_bundle',
                   return_value={'sources': [P], 'warnings': []}), \
                patch('research_runtime.macro_bundle',
                      return_value={'sources': [M], 'warnings': []}), \
                patch('price_history.get_price_history',
                      side_effect=delayed_history):
            result = runtime.collect_research(
                Stub(), value_snapshot(full()), config(),
                on_base_report=on_base_report)
        self.assertEqual(preliminary, {'complete': False, 'preliminary': True})
        self.assertFalse(result['preliminary'])
        self.assertEqual(result['portfolio']['section_status'], 'completed')
        self.assertTrue(result['complete'], result.get('partial_reasons'))


class StripDiagnosticsTests(unittest.TestCase):
    def test_research_v2_model_calls_and_unverified_output_removed(self):
        report = {'research_v2': {'model_calls': [{'x': 1}],
                                  'companies': [{'unverified_output': 'draft',
                                                 'diagnostic_draft': 'd',
                                                 'insights': [1]}]},
                  'diagnostics': {'usage': 1}, 'complete': True}
        cleaned = strip_diagnostics(report)
        self.assertNotIn('model_calls', cleaned['research_v2'])
        company = cleaned['research_v2']['companies'][0]
        self.assertEqual(company, {'insights': [1]})
        self.assertNotIn('diagnostics', cleaned)
        self.assertIn('model_calls', report['research_v2'])


class SubsetReplayTests(unittest.TestCase):
    def test_subset_replay_is_partial(self):
        from research_tools import replay_report
        stage = {'status': 'ok', 'report': {'summary': '', 'findings': [],
                                           'conflicts': [], 'watchlist': [],
                                           'limitations': []}}
        deep_result = {
            'portfolio': copy.deepcopy(stage), 'macro': copy.deepcopy(stage),
            'synthesis': copy.deepcopy(stage), 'sources': [], 'warnings': [],
            'complete': True, 'created_at': '2026-01-01T00:00:00+00:00',
            'research_v2': {'companies': [
                {'symbol': 'ACME', 'status': 'ok', 'macro_status': 'ok',
                 'coverage': [], 'insights': [], 'macro_links': []}]}}
        previous = {
            'created_at': '2026-01-01T00:00:00+00:00', 'sources': [],
            'technical_analysis': {'ACME': {'status': 'ok'}},
            'research_v2': {'companies': [
                {'symbol': 'ACME', 'source_ids': [], 'warnings': []},
                {'symbol': 'BETA', 'source_ids': [], 'warnings': []}],
                'source_groups': {'portfolio': [], 'macro': []}}}
        snapshot = {'as_of': '2026-01-01T00:00:00+00:00',
                    'fx': {'midRate': '1400',
                           'validFrom': '2026-01-01T00:00:00+00:00',
                           'validUntil': '2027-01-01T00:00:00+00:00'},
                    'broker_equity_value_krw': '200000',
                    'positions': [
                        {'symbol': 'ACME', 'name': 'A', 'market': 'NASDAQ',
                         'currency': 'USD', 'quantity': '1', 'price': '100',
                         'price_at': '2026-01-01T00:00:00+00:00'},
                        {'symbol': 'BETA', 'name': 'B', 'market': 'NASDAQ',
                         'currency': 'USD', 'quantity': '1', 'price': '100',
                         'price_at': '2026-01-01T00:00:00+00:00'}]}
        model = Stub()
        with patch('deep_research.run_deep_research',
                   return_value=deep_result):
            result, _ = replay_report(previous, snapshot, symbols=['ACME'],
                                      model=model)
        self.assertFalse(result['complete'])
        self.assertEqual(result['report_status'], 'partial')
        self.assertTrue(any('일부 종목만' in reason
                            for reason in result['partial_reasons']))
        self.assertFalse(result['research_v2']['replay']['full_portfolio'])


class ProhibitedExpressionTests(unittest.TestCase):
    def test_attribution_amount_scale_and_currency(self):
        ok = '증권사 리포트에 따르면 목표주가는 15만원이다.'
        self.assertFalse(prohibited_expression_issues(
            ok, source('증권사 리포트 목표주가 150,000원 제시.')))
        self.assertTrue(prohibited_expression_issues(
            ok, source('증권사 리포트 목표주가 15원 제시.')))
        self.assertTrue(prohibited_expression_issues(
            '증권사 리포트에 따르면 목표주가는 15만달러이다.',
            source('증권사 리포트 목표주가 150,000원 제시.')))
        # No value: attribution alone never exempts.
        self.assertTrue(prohibited_expression_issues(
            '증권사에 따르면 목표주가를 제시했다.',
            source('증권사 목표주가 제시.')))

    def test_bypass_forms_and_attributed_reporting(self):
        for text in ('매수를 추천드립니다.', '매도 추천합니다.',
                     '손절하세요.', '익절하십시오.',
                     'Rating: Buy', 'Rating: Sell',
                     'target price is $150.', 'price target $150.'):
            self.assertTrue(prohibited_expression_issues(text, []), text)
        self.assertFalse(prohibited_expression_issues(
            'According to analysts, Rating: Buy.',
            source('Analysts rating: Buy.')))
        self.assertFalse(prohibited_expression_issues(
            'According to analysts, target price is $150.',
            source('Analysts price target $150.')))


def raw_report(**overrides):
    finding = {'subject': 'ACME', 'claim': 'claim', 'kind': 'fact',
               'evidence_ids': ['s1'], 'confidence': 'medium',
               'counterpoint': 'c', 'revisit_when': 'r'}
    stage = {'status': 'ok',
             'report': {'summary': '', 'findings': [finding], 'conflicts': [],
                        'watchlist': [], 'limitations': []}}
    raw = {'created_at': '2026-01-01T00:00:00+00:00', 'complete': True,
           'warnings': [],
           'sources': [{'id': 's1', 'provider': 'fixture', 'title': 't',
                        'content': 'c', 'url': 'https://example.com/',
                        'kind': 'news', 'observed_at': '2026-01-01T00:00:00+00:00',
                        'retrieved_at': '2026-01-01T00:00:00+00:00',
                        'quality': 'fixture', 'content_scope': 'fixture',
                        'symbols': ['ACME'], 'primary': False}],
           'portfolio': copy.deepcopy(stage), 'macro': copy.deepcopy(stage),
           'synthesis': copy.deepcopy(stage)}
    raw.update(overrides)
    return raw


class ServerCompleteTests(unittest.TestCase):
    def test_contradictory_complete_normalised_to_partial(self):
        self.assertTrue(server.report(raw_report())['complete'])
        self.assertTrue(server.report(raw_report(research_v2=None))['complete'])
        for overrides in (
                {'section_status': {'macro': {'status': 'partial'}}},
                {'missing_items': [{'section': 'macro', 'reason': 'gap'}]},
                {'missing_items': ['gap']},
                {'technical_analysis': {'ACME': {'status': 'missing',
                                                  'reason': 'x'}}}):
            self.assertFalse(server.report(raw_report(**overrides))['complete'],
                             overrides)
        # Coverage checklist alone does not clear complete.
        self.assertTrue(server.report(raw_report(missing_items=[
            {'section': 'coverage', 'reason': '미충족 주제: x'}]))['complete'])


    def test_browser_import_roundtrip_keeps_coverage_and_price_diagnostics(self):
        from fastapi.testclient import TestClient
        raw = raw_report(missing_items=[
            {'section': 'coverage', 'symbol': 'ACME', 'reason': '미충족 주제: x'}],
            price_history_status={'ACME': {'status': 'ok', 'symbol': 'ACME',
                'data_points': 220, 'cached': True, 'cache_age_seconds': 3600,
                'cache_fetched_at': '2026-01-01T00:00:00+00:00',
                'warnings': ['TTL 안 시세 캐시 사용']}})
        first = server.report(raw)
        self.assertTrue(first['complete'])
        self.assertTrue(server.report(first)['complete'])
        self.assertEqual(first['missing_items'], ['ACME: 미충족 주제: x'])
        # The browser serialises the display strings, structured companion
        # and array form of the price history, not the original map.
        browser = copy.deepcopy(first)
        browser['price_history_status'] = list(browser['price_history_status'].values())
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, 'DATA', Path(tmp)), \
                patch.object(server, 'MODE', 'local'), patch.object(server, 'job', None):
            client = TestClient(server.api, base_url='http://127.0.0.1:8000',
                                client=('127.0.0.1', 32000))
            response = client.post('/api/workspace', json={'report': browser},
                                   headers={'Origin': 'http://127.0.0.1:8000'})
            self.assertEqual(response.status_code, 200, response.text)
            saved = client.get('/api/workspace').json()['report']
            self.assertTrue(saved['complete'])
            self.assertEqual(saved['missing_items_detail'], first['missing_items_detail'])
            self.assertEqual(saved['price_history_status'], first['price_history_status'])
            self.assertEqual(saved['collection_status'], first['collection_status'])
            self.assertEqual(server.report(saved), saved)

    def test_missing_items_block_without_matching_coverage_type(self):
        coverage = {'section': 'coverage', 'symbol': 'ACME', 'reason': '미충족 주제: x'}
        label = 'ACME: 미충족 주제: x'
        for overrides in (
            {'missing_items': [label]},  # legacy text alone proves no category
            {'missing_items': [label], 'missing_items_detail': [coverage,
                {**coverage, 'section': 'technical_analysis'}]},
            {'missing_items': [coverage, label]},  # exact same label in another slot
            {'missing_items': [label], 'diagnostics': {'missing_items': [coverage]}},
            {'missing_items': ['a'*300 + ' blocking suffix'], 'missing_items_detail': [
                {'section': 'coverage', 'reason': 'a'*300, 'field': 'report', 'index': 0}]},
            {'diagnostics': {'missing_items': [{'section': 'macro', 'reason': 'gap'}]}},
            {'diagnostics': {'section_status': {'macro': {'status': 'partial'}}}},
            {'diagnostics': {'pipeline_error': 'SyntheticError'}},
            {'price_history_status': [{'symbol': 'ACME', 'status': 'missing'}]},
        ):
            self.assertFalse(server.report(raw_report(**overrides))['complete'], overrides)

    def test_saved_collection_verdict_merges_top_warning_and_nested_copies(self):
        good = {'status': 'completed', 'entries': [
            {'scope': 'portfolio', 'symbol': 'ACME', 'provider': 'SEC',
             'status': 'success', 'reason': '자료 확보'}]}
        bad = {'status': 'partial', 'entries': [
            {'scope': 'portfolio', 'symbol': 'ACME', 'provider': 'Yahoo Finance',
             'status': 'failed', 'reason': 'HTTP_429'}]}
        with self.assertRaises(ValueError):
            server.report(raw_report(collection_status={'status':'failed', 'entries':[]}))
        for overrides in (
            {'collection_status': bad},
            {'warnings': ['ACME: Yahoo 수집 실패 (HTTP_429)']},
            {'collection_status': good, 'diagnostics': {'collection_status': bad}},
            {'section_status': {'collection_portfolio': {'status': 'completed'}},
             'diagnostics': {'section_status': {'collection_portfolio': {
                'status': 'partial', 'reason': 'ACME: Yahoo 수집 실패 (HTTP_429)'}}}},
        ):
            parsed = server.report(raw_report(**overrides))
            self.assertFalse(parsed['complete'], overrides)
            self.assertEqual(parsed['collection_status']['status'], 'partial')
            self.assertTrue(any(entry['status'] == 'failed'
                                for entry in parsed['collection_status']['entries']))
            self.assertFalse(server.report(parsed)['complete'])

    def test_malformed_missing_item_rejected_before_serialization(self):
        for overrides in (
            {'missing_items': [{'section': 'macro', 'reason': 123}]},
            {'missing_items': {}}, {'diagnostics': {'missing_items': [None]}},
            {'missing_items_detail': [{'section': 'coverage', 'reason': 42}]},
        ):
            with self.assertRaises(ValueError):
                server.report(raw_report(**overrides))

    def test_malformed_price_history_rejected_before_serialization(self):
        for field in ([42], [None], 'bad', [{'status': 'ok'}],
                      [{'symbol': 'ACME', 'status': None}],
                      [{'symbol': 'ACME', 'status': 'missing', 'currency': 123}],
                      [{'symbol': 'ACME', 'status': 'ok', 'cache_age_seconds': float('inf')}]):
            with self.assertRaises(ValueError):
                server.report(raw_report(price_history_status=field))

    def test_malformed_collection_returns_422_not_server_error(self):
        from fastapi.testclient import TestClient
        raw = raw_report(collection_status={'status': 'partial', 'entries': [
            {'scope': {}, 'symbol': 'ACME', 'provider': 'Yahoo',
             'status': 'failed', 'reason': 'bad fixture'}]})
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, 'DATA', Path(tmp)), \
                patch.object(server, 'MODE', 'local'), patch.object(server, 'job', None):
            client = TestClient(server.api, base_url='http://127.0.0.1:8000',
                                client=('127.0.0.1', 32000))
            response = client.post('/api/workspace', json={'report': raw},
                                   headers={'Origin': 'http://127.0.0.1:8000'})
            self.assertEqual(response.status_code, 422, response.text)


class DuplicateInsightTests(unittest.TestCase):
    def test_duplicate_insight_adopted_once(self):
        import deep_research
        insight = {'topic': 'growth', 'title': '성장', 'kind': 'fact',
                   'observation': '매출이 증가했다', 'interpretation': '해석',
                   'mechanism': '경로', 'horizon': '기간',
                   'countercase': '반례', 'monitor': '지표',
                   'impact': 'positive', 'evidence_ids': ['s1']}
        draft = {'insights': [copy.deepcopy(insight), copy.deepcopy(insight)]}
        payload = {'positions': [{'symbol': 'ACME'}],
                   'sources': [{'id': 's1', 'content': '매출이 증가했다'}],
                   'asset_type': 'company'}

        def review(model, role, report, payload, *, preserve_finding_variants=False):
            self.assertTrue(preserve_finding_variants)
            return report.model_copy(update={
                'findings': report.findings[:1]}), []

        with patch('deep_research.numeric_issues', return_value=[]), \
                patch('deep_research.interpretation_issues', return_value=[]), \
                patch('agents.review_report', side_effect=review):
            kept, _, _ = deep_research.review_draft(Stub(), draft, payload)
        self.assertEqual(len(kept), 1)


class DartDateTests(unittest.TestCase):
    def test_listing_end_date_is_seoul_today(self):
        import official_sources
        dart = official_sources.DART.__new__(official_sources.DART)
        dart.key, dart.cache = 'fixture', None
        seen = {}

        class FakeDatetime:
            @staticmethod
            def now(tz=None):
                seen['tz'] = str(tz)
                return datetime(2026, 12, 20, 0, 30, tzinfo=tz)

        def get(path, params):
            seen.update(params)
            return {'list': [], 'total_page': 1}

        with patch.object(official_sources, 'datetime', FakeDatetime), \
                patch.object(official_sources.DART, 'get',
                             side_effect=lambda path, params: get(path, params)):
            dart.listing('00000001')
        self.assertEqual(seen['tz'], 'Asia/Seoul')
        self.assertEqual(seen['end_de'], '20261220')


class FallbackCacheIdentityTests(unittest.TestCase):
    def test_wrong_currency_fallback_cache_is_a_miss(self):
        import price_history
        with tempfile.TemporaryDirectory() as directory:
            now_epoch = datetime(2026, 12, 18, 12, tzinfo=timezone.utc).timestamp()
            path = price_history._cache_path(Path(directory), 'ACME', '1y')
            record = {'version': price_history.CACHE_VERSION, 'symbol': 'ACME',
                      'yahoo_symbol': 'ACME', 'chart_range': '1y',
                      'fetched_at': now_epoch - 86400, 'provider': 'Yahoo Finance',
                      'dates': ['2026-12-17'], 'closes': [100.0],
                      'volumes': [10.0], 'currency': 'EUR',
                      'meta_symbol': 'OTHER',
                      'complete_through': '2026-12-17'}
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(record), encoding='utf-8')

            def fetch(*args):
                raise RuntimeError('offline fixture')

            # The injected ``fetch`` only replaces the Yahoo leg; the
            # diversified alternate channels (Naver US, Nasdaq) must
            # also stay offline. Unmocked, they reach the real network
            # and a runner whose egress they accept returns a valid
            # ACME series, so the result is 'ok' there and 'missing'
            # only where they refuse this client (CI failure,
            # 2026-12-30). Refuse them like the observed 409/timeout.
            with patch('price_history.fetch_alternate',
                       side_effect=NetworkError(409)) as alternate:
                result = price_history.get_price_history(
                    'ACME', cache_dir=directory, attempts=1, fetch=fetch,
                    sleep=lambda _: None, import_dir=directory, now=now_epoch)
        self.assertEqual(
            [call.args[0] for call in alternate.call_args_list],
            ['네이버페이 증권(미국)', 'Nasdaq'])
        self.assertEqual(result['status'], 'missing')
        self.assertEqual(result['data_points'], 0)


class Gate403Tests(unittest.TestCase):
    def test_403_with_retry_after_rests_provider(self):
        reset_provider_gate()
        self.addCleanup(reset_provider_gate)
        with patch('common._open_url',
                   side_effect=http_error(403, retry_after=120)) as opener:
            with self.assertRaises(NetworkError) as caught:
                common.request('https://data.sec.gov/submissions/CIK1.json',
                               attempts=1, sleep=lambda _: None)
        opener.assert_called_once()
        self.assertEqual(caught.exception.status, 403)
        self.assertGreater(common.provider_gate.cooldown_remaining('sec'), 100.0)


class FinancialsAndCollectorsTests(unittest.TestCase):
    def test_ytd_months_include_year_difference(self):
        from financials import financial_evidence
        record = {'symbol': '005930', 'metric': 'revenue', 'unit': 'KRW',
                  'start': '2025-07-01', 'end': '2026-06-30', 'basis': 'ytd',
                  'scope': 'consolidated', 'provider': 'DART',
                  'accession': '20260801000001', 'filed': '2026-08-01',
                  'value': '100000000', 'tag': 'revenue',
                  'amount_field': 'thstrm_add_amount'}
        sources = financial_evidence([record], '005930')
        self.assertIn('누적 12개월', sources[0]['content'])

    def test_chart_previous_close_keeps_its_name(self):
        import collectors
        chart = {'chart': {'result': [{'meta': {
            'symbol': 'ACME', 'regularMarketPrice': 100,
            'chartPreviousClose': 90, 'regularMarketVolume': 10,
            'currency': 'USD',
            'regularMarketTime': int(datetime.now(timezone.utc).timestamp())}}]}}
        with patch('collectors.request', return_value=chart):
            items, warnings = collectors._yahoo_fetch('ACME', 0)
        details = json.loads(items[0]['content'])
        self.assertEqual(details['chartPreviousClose'], 90)
        self.assertNotIn('regularMarketPreviousClose', details)


if __name__ == '__main__':
    unittest.main()
