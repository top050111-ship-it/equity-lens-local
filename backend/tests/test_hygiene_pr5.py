"""PR 5 regressions: doctor/env hygiene and retention limits.

Synthetic fixtures only; no network, no real account data.
"""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import retention

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent


class DoctorAndEnvTests(unittest.TestCase):
    def test_doctor_covers_current_modules_without_unused_deps(self):
        source = (ROOT / 'doctor.py').read_text(encoding='utf-8')
        for name in ('market_sessions.py', 'price_history_sources.py',
                     'manual_portfolio.py', 'portfolio_scenarios.py',
                     'technical_analysis.py', 'codex_provider.py'):
            self.assertIn(name, source)
        # httpx is test-only and yfinance is imported nowhere; the
        # installation check must not require either.
        self.assertNotIn("'httpx'", source)
        self.assertNotIn("'yfinance'", source)
        requirements = (ROOT / 'requirements.txt').read_text(encoding='utf-8')
        self.assertNotIn('yfinance', requirements)
        self.assertNotIn('httpx', requirements)

    def test_env_example_defaults_to_cached_not_live(self):
        lines = {}
        for line in (ROOT / 'env.example').read_text(encoding='utf-8').splitlines():
            if '=' in line and not line.startswith('#'):
                key, _, value = line.partition('=')
                lines[key.strip()] = value.strip()
        # Copying env.example must not start querying a real account.
        self.assertEqual(lines['EQUITY_HOLDINGS_MODE'], 'cached')
        for name in ('EQUITY_PRICE_HISTORY_CACHE', 'EQUITY_YAHOO_TIMEOUT',
                     'OLLAMA_TEMPERATURE', 'OLLAMA_TOP_P',
                     'EQUITY_RETENTION_REPORTS',
                     'EQUITY_RETENTION_DIAGNOSTIC_MAX_BYTES',
                     'EQUITY_RETENTION_CACHE_FILES'):
            self.assertIn(name, lines)

    def test_hosted_env_example_lists_current_limits(self):
        text = (REPO / 'deployment' / 'hosted' / 'env.example').read_text(
            encoding='utf-8')
        for name in ('EQUITY_HOSTED_DB_POOL_SIZE',
                     'EQUITY_HOSTED_DB_POOL_TIMEOUT_SECONDS',
                     'EQUITY_HOSTED_DB_STATEMENT_TIMEOUT_MS',
                     'EQUITY_HOSTED_MAX_SESSIONS_PER_ACCOUNT'):
            self.assertIn(name + '=', text)


class RetentionLimitTests(unittest.TestCase):
    def test_diagnostics_below_old_depth_cap_are_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            deep = data / 'diagnostics'
            for level in range(12):  # old scan stopped at depth 8
                deep = deep / f'level{level}'
            deep.mkdir(parents=True)
            old = deep / 'old.jsonl'
            old.write_text('{"synthetic": true}\n', encoding='utf-8')
            newest = data / 'diagnostics' / 'new.jsonl'
            newest.write_text('{"synthetic": true}\n', encoding='utf-8')
            now = time.time()
            os.utime(old, (now - 200 * 86_400, now - 200 * 86_400))
            os.utime(newest, (now, now))
            settings = retention.retention_settings()
            removed = retention.prune_data_dir(
                data, settings=settings, now_epoch=now)
            self.assertIn(old, removed['diagnostics'])
            self.assertFalse(old.exists())
            self.assertTrue(newest.exists())

    def test_giant_single_record_leaves_parseable_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'worker.jsonl'
            log.write_text(json.dumps({'payload': 'x' * 5000}) + '\n',
                           encoding='utf-8')
            self.assertTrue(retention.trim_jsonl(log, 1024))
            lines = log.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 1)
            marker = json.loads(lines[0])  # still parseable JSONL
            self.assertTrue(marker['retention_truncated'])
            self.assertLessEqual(log.stat().st_size, 1024)

    def test_trim_keeps_newest_complete_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'worker.jsonl'
            log.write_text(''.join(
                json.dumps({'n': n, 'pad': 'y' * 200}) + '\n'
                for n in range(20)), encoding='utf-8')
            self.assertTrue(retention.trim_jsonl(log, 1024))
            kept = [json.loads(line)['n'] for line in
                    log.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(kept, sorted(kept))
            self.assertEqual(kept[-1], 19)
            self.assertLessEqual(log.stat().st_size, 1024)

    def test_cap_smaller_than_marker_empties_file_within_cap(self):
        # The retention_truncated marker is 86 bytes; a cap below
        # that must still be honoured (empty log), never exceeded.
        for cap in (1, 10, 85):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as tmp:
                log = Path(tmp) / 'worker.jsonl'
                log.write_text(json.dumps({'payload': 'x' * 5000}) + '\n',
                               encoding='utf-8')
                self.assertTrue(retention.trim_jsonl(log, cap))
                self.assertLessEqual(log.stat().st_size, cap)
                self.assertEqual(log.read_bytes(), b'')
        # keep_bytes below the cap (append-time amortized trim) too.
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'worker.jsonl'
            log.write_text(json.dumps({'payload': 'x' * 5000}) + '\n',
                           encoding='utf-8')
            self.assertTrue(retention.trim_jsonl(log, 10, keep_bytes=5))
            self.assertLessEqual(log.stat().st_size, 10)

    def test_cap_exactly_marker_size_keeps_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'worker.jsonl'
            log.write_text(json.dumps({'payload': 'x' * 5000}) + '\n',
                           encoding='utf-8')
            self.assertTrue(retention.trim_jsonl(log, 86))
            self.assertLessEqual(log.stat().st_size, 86)
            marker = json.loads(log.read_text(encoding='utf-8'))
            self.assertTrue(marker['retention_truncated'])


class HoldingsModeDefaultTests(unittest.TestCase):
    """Live (real-account) holdings only when explicitly configured."""

    def test_no_code_path_defaults_holdings_mode_to_live(self):
        for path in ROOT.glob('*.py'):
            self.assertNotIn("EQUITY_HOLDINGS_MODE', 'live'",
                             path.read_text(encoding='utf-8'), path.name)
            self.assertNotIn('EQUITY_HOLDINGS_MODE", "live"',
                             path.read_text(encoding='utf-8'), path.name)

    def test_server_job_defaults_to_cached_without_toss_keys(self):
        import server
        from fastapi.testclient import TestClient
        stamp = datetime.now(timezone.utc).isoformat()
        snapshot = {
            'as_of': stamp, 'scope': 'fixture stored portfolio',
            'positions': [{'symbol': 'ACME', 'name': 'Sample',
                           'market': 'KRX', 'currency': 'KRW',
                           'quantity': '10', 'average_price': '90000',
                           'price': '100000', 'price_at': stamp,
                           'price_source': 'fixture'}]}
        for configured in (None, ''):  # unset and empty both cached
            with self.subTest(configured=configured), \
                    tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp)
                (data / 'frozen_portfolio.json').write_text(
                    json.dumps(snapshot), encoding='utf-8')
                old = server.DATA, server.job, server.MODE
                server.DATA, server.job, server.MODE = data, None, 'local'
                env = {'LLM_BACKEND': 'ollama', 'LLM_MODEL': 'fixture',
                       'TOSS_CLIENT_ID': '', 'TOSS_CLIENT_SECRET': '',
                       'EQUITY_RESEARCH_FILE': ''}
                try:
                    with patch.dict(os.environ, env), \
                            patch.object(server, 'threading',
                                         SimpleNamespace(Thread=Mock())):
                        if configured is None:
                            os.environ.pop('EQUITY_HOLDINGS_MODE', None)
                        else:
                            os.environ['EQUITY_HOLDINGS_MODE'] = configured
                        client = TestClient(
                            server.api, base_url='http://127.0.0.1:8000',
                            client=('127.0.0.1', 32000))
                        response = client.post(
                            '/api/jobs',
                            headers={'Origin': 'http://127.0.0.1:8000'})
                    # Defaulting to live would 409 on the missing
                    # Toss keys; cached starts without them.
                    self.assertEqual(response.status_code, 202, response.text)
                    self.assertEqual(response.json()['mode'], 'cached')
                finally:
                    server.DATA, server.job, server.MODE = old

    def test_site_worker_defaults_to_cached_and_live_is_explicit(self):
        import site_worker

        class Chosen(Exception):
            pass

        for configured, expected in ((None, 'cached'), ('', 'cached'),
                                     ('live', 'live')):
            with self.subTest(configured=configured), \
                    tempfile.TemporaryDirectory() as tmp:
                env = {'LLM_BACKEND': 'ollama',
                       'EQUITY_LENS_URL': 'https://example.invalid',
                       'EQUITY_LENS_TOKEN': 'el_' + 'x' * 64,
                       'EQUITY_DATA_DIR': tmp, 'EQUITY_RESEARCH_FILE': ''}
                research = Mock(side_effect=Chosen('cached'))
                toss = Mock(side_effect=Chosen('live'))
                with patch.dict(os.environ, env), \
                        patch.object(site_worker, 'ResearchPortfolio',
                                     research), \
                        patch.object(site_worker, 'CachedToss', toss):
                    if configured is None:
                        os.environ.pop('EQUITY_HOLDINGS_MODE', None)
                    else:
                        os.environ['EQUITY_HOLDINGS_MODE'] = configured
                    with self.assertRaises(Chosen) as caught:
                        site_worker.run({})
                self.assertEqual(str(caught.exception), expected)
                chosen, other = ((research, toss) if expected == 'cached'
                                 else (toss, research))
                chosen.assert_called_once()
                other.assert_not_called()


if __name__ == '__main__':
    unittest.main()
