"""Local web form, disk revisions and broker-independent CLI contracts."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import server
from app import demo
from broker import analysis_positions
from common import evidence
from holdings_cache import read_snapshot_file, research_snapshot
from manual_quotes import read_marks
from web_access import COOKIE, WebAccess

KR = dict(symbol='005930', name='삼성전자', market='KOSPI', asset_type='company', quantity='2.5', price='60000')
US = dict(symbol='voo', name='ETF', market='NYSE', asset_type='fund', quantity='0.5', price='200')
FORM = dict(positions=[KR,US], usd_krw='1500')
ORIGIN = 'http://127.0.0.1:8000'


class ManualPortfolioTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        env = patch.dict(os.environ, {'LLM_BACKEND':'ollama','LLM_MODEL':'qwen3:4b','EQUITY_HOLDINGS_MODE':'live',
                                     'TOSS_CLIENT_ID':'','TOSS_CLIENT_SECRET':''})
        settings = patch.multiple(server, DATA=self.directory, MODE='local', job=None)
        env.start()
        settings.start()
        self.addCleanup(env.stop)
        self.addCleanup(settings.stop)
        self.client = TestClient(server.api, base_url=ORIGIN, client=('127.0.0.1',32000))
        self.addCleanup(self.client.close)

    def put(self, form):
        return self.client.put('/api/portfolio/manual',headers={'Origin':ORIGIN},json=form)

    def post(self, params=None):
        return self.client.post('/api/jobs',params={'source':'manual',**(params or {})},headers={'Origin':ORIGIN})

    def save(self, form=FORM):
        response = self.put(form)
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    def test_mixed_currency_fractional_and_optional_time(self):
        self.assertEqual(self.client.get('/api/portfolio/manual').json()['positions'],[])
        saved = self.save()
        self.assertRegex(saved['revision'],r'^[a-f0-9]{64}$')
        self.assertEqual([p['symbol'] for p in saved['positions']],['005930','VOO'])
        packet = self.client.get('/api/workspace?source=manual').json()
        self.assertEqual(packet['snapshot']['holdings_source'],'manual')
        self.assertEqual(packet['snapshot']['calculated_equity_value_krw'],300000)
        self.assertEqual([p['weight_pct'] for p in packet['snapshot']['positions']],[50,50])
        self.assertTrue(all(p['price_at'] is None for p in packet['snapshot']['positions']))
        self.assertIsNone(self.client.get('/api/workspace').json()['snapshot'])
        self.assertIsNone(packet['report'])
        _,envelope = read_snapshot_file(self.directory/'manual'/'portfolio.json')
        self.assertEqual(envelope['checksum'],saved['revision'])

    def test_kr_only_no_fx_and_explicit_time(self):
        entry = self.save({'positions':[KR],'quote_at':'2025-11-10T18:22:11+09:00'})
        self.assertIsNone(entry['usd_krw'])
        self.assertEqual(entry['quote_at'],'2025-11-10T18:22:11+09:00')
        self.assertEqual(self.save(entry)['revision'],entry['revision'])

    def test_dashboard_refresh_updates_marks_and_keeps_the_existing_report_and_input(self):
        at = datetime.now(timezone.utc)
        saved = self.save({**FORM, 'quote_at': at.isoformat()})
        revision = saved['revision']
        directory = self.directory / 'manual' / revision
        demo(directory)
        observed_at = (at - timedelta(minutes=3)).isoformat()
        prices = {'005930.KS': (80000, 'KRW'), 'VOO': (240, 'USD'), 'KRW=X': (1400, 'KRW')}

        def quote(symbol, count):
            self.assertEqual(count, 0)
            price, currency = prices[symbol]
            return [evidence('Yahoo Finance', '시세', 'https://example.com/quote',
                             {'regularMarketPrice': price, 'currency': currency}, observed_at, kind='quote', structured=True)], []

        def refresh_now(path, holdings):
            server.manual_quotes.refresh(path, holdings, read_marks(path))

        def request_quotes():
            response = self.client.post('/api/portfolio/manual/quotes', params={'revision': revision}, headers={'Origin': ORIGIN})
            self.assertEqual(response.status_code, 202, response.text)
            return self.client.get('/api/workspace?source=manual').json()

        with patch.object(server.manual_quotes, 'start', side_effect=refresh_now), patch('research_runtime.yahoo', side_effect=quote):
            packet = request_quotes()
        self.assertEqual(packet['revision'], revision)
        self.assertEqual(packet['quote_refresh']['status'], 'updated')
        self.assertEqual(packet['snapshot']['calculated_equity_value_krw'], 368000)
        self.assertEqual(packet['snapshot']['fx']['mid_rate'], 1400)
        self.assertEqual([p['price_at'] for p in packet['snapshot']['positions']], [observed_at, observed_at])
        self.assertIsNotNone(packet['report'])
        self.assertEqual(self.client.get('/api/portfolio/manual').json(), saved)

        with patch.object(server.manual_quotes, 'start', side_effect=refresh_now), patch('research_runtime.yahoo', return_value=([], [])):
            failure = request_quotes()
        self.assertEqual(failure['quote_refresh']['status'], 'unavailable')
        self.assertTrue(failure['quote_refresh']['fx_missing'])
        self.assertEqual(failure['snapshot']['positions'], packet['snapshot']['positions'])
        self.assertEqual(failure['snapshot']['calculated_equity_value_krw'], 368000)
        with patch('manual_quotes.threading.Thread') as worker:
            server.manual_quotes.start(directory, server.manual_context()['snapshot'])
        worker.assert_not_called()

    def test_web_login_protects_holdings_and_requires_the_configured_origin(self):
        url = 'https://equity.example'
        password = 'owner-test-token-synthetic-0123456789'
        access = WebAccess(url, WebAccess.password_key(password))
        with patch.multiple(server, MODE='web', WEB=access), TestClient(server.api, base_url=url) as visitor:
            session = {'password': password}
            self.assertEqual(visitor.get('/dashboard').status_code, 200)
            self.assertEqual(visitor.get('/api/workspace?source=manual').status_code, 401)
            self.assertEqual(visitor.post('/api/session', json=session, headers={'Origin': ORIGIN}).status_code, 403)
            self.assertEqual(visitor.post('/api/session', json={'password':'wrong'}, headers={'Origin': url}).status_code, 401)
            login = visitor.post('/api/session', json=session, headers={'Origin': url})
            self.assertEqual(login.status_code, 200, login.text)
            self.assertIn(COOKIE, login.headers['set-cookie'])
            self.assertIn('HttpOnly', login.headers['set-cookie'])
            self.assertIn('Secure', login.headers['set-cookie'])
            self.assertTrue(visitor.get('/api/config').json()['authenticated'])
            self.assertEqual(visitor.put('/api/portfolio/manual', json=FORM, headers={'Origin': ORIGIN}).status_code, 403)
            self.assertEqual(visitor.put('/api/portfolio/manual', json=FORM, headers={'Origin': url}).status_code, 200)
            self.assertEqual(visitor.get('/api/workspace?source=manual').json()['snapshot']['calculated_equity_value_krw'], 300000)
            self.assertEqual(visitor.delete('/api/session', headers={'Origin': url}).status_code, 200)
            self.assertEqual(visitor.get('/api/workspace?source=manual').status_code, 401)

    def test_web_imports_original_holdings_and_uses_them_in_the_analysis_job(self):
        url = 'https://equity.example'
        password = 'owner-test-token-synthetic-0123456789'
        self.save()
        archive = server.manual_context()
        demo(self.directory / 'fixture')
        report_path = next((self.directory / 'fixture' / 'reports').glob('*.json'))
        previous = json.loads(report_path.read_text())
        access = WebAccess(url, WebAccess.password_key(password))
        headers = {'Origin': url}
        with patch.multiple(server, MODE='web', WEB=access), patch.dict(os.environ, {'EQUITY_HOLDINGS_MODE':'cached'}), TestClient(server.api, base_url=url) as visitor:
            self.assertEqual(visitor.post('/api/session', json={'password': password}, headers=headers).status_code, 200)
            response = visitor.post('/api/workspace', json={'snapshot': archive, 'report': previous}, headers=headers)
            self.assertEqual(response.json(), {'ok': True, 'analyzable': True})
            self.assertEqual(visitor.get('/api/workspace').json()['snapshot']['calculated_equity_value_krw'], 300000)
            self.assertEqual(visitor.get('/api/report/json').json()['created_at'], previous['created_at'])
            self.assertEqual(visitor.get('/api/report/markdown').json()['code'], 'IMPORTED_REPORT')
            with patch.object(server.threading, 'Thread') as worker:
                request = visitor.post('/api/jobs', headers=headers)
                self.assertEqual(request.status_code, 202, request.text)
                worker.return_value.start.assert_called_once()
            with patch.object(server.subprocess, 'run') as child:
                server.run_job(request.json())
                cmd = child.call_args.args[0]
            self.assertEqual(cmd[cmd.index('--holdings') + 1], str(self.directory / server.IMPORTED_HOLDINGS))
            self.assertEqual(research_snapshot(self.directory / server.IMPORTED_HOLDINGS)['positions'][1]['asset_type'], 'fund')


    def test_invalid_entries_leave_saved_data_intact(self):
        saved = self.save()
        cases = [
            {'positions':[]}, {'positions':[US]}, {'positions':[KR,dict(KR)]},
            {'positions':[dict(KR,quantity=0)]},{'positions':[dict(US,price='NaN')],'usd_krw':1400},
            {'positions':[dict(KR,symbol='5930')]},{'positions':[dict(KR,quantity='-1')]},
            {'positions':[dict(US,symbol='../QQQ')],'usd_krw':1400}, {'positions':[KR],'quote_at':'2020-01-01T00:00:00'},
            {'positions':[KR],'quote_at':'2099-01-01T00:00:00Z'},{'positions':[KR]*101},
            {'positions':[US],'usd_krw':'-15'}, {'positions':[dict(KR,price='0')]},
            {'positions':[dict(KR,quantity='1e200')]},
            {'positions':[dict(US,symbol='BRK.B'),dict(US,symbol='brk.b')],'usd_krw':1400}]
        for invalid in cases:
            with self.subTest(invalid=str(invalid)[:70]):
                self.assertEqual(self.put({**invalid,'revision':saved['revision']}).status_code,422)
        self.assertEqual(self.client.get('/api/portfolio/manual').json(),saved)

    def test_optimistic_writes_isolate_old_reports(self):
        saved = self.save()
        old = self.directory/'manual'/saved['revision']
        demo(old)
        self.assertIsNotNone(self.client.get('/api/workspace?source=manual').json()['report'])
        updated = self.save({'positions':[dict(KR,quantity='5')],'revision':saved['revision']})
        self.assertNotEqual(updated['revision'],saved['revision'])
        self.assertEqual(self.put(saved).status_code,409)
        self.assertEqual(self.client.get('/api/portfolio/manual').json(),updated)
        self.assertIsNone(self.client.get('/api/workspace?source=manual').json()['report'])
        self.assertEqual(self.client.get('/api/report/markdown?source=manual').status_code,404)
        self.assertTrue((old/'latest_report.md').exists())
        self.assertEqual(self.post({'revision':saved['revision']}).status_code,409)

    def test_job_uses_same_revision_and_cached_command(self):
        self.assertEqual(self.post().status_code,409)
        saved = self.save()
        with patch.object(server.threading,'Thread') as thread:
            response=self.post({'revision':saved['revision']})
            self.assertEqual(response.status_code,202,response.text)
            thread.return_value.start.assert_called_once()
        job=response.json()
        self.assertEqual(job['mode'],'cached')
        directory=self.directory/'manual'/saved['revision']
        holdings=directory/'holdings.json'
        self.assertEqual(research_snapshot(holdings)['positions'][1]['asset_type'],'fund')
        self.save({'positions':[KR],'revision':saved['revision']})
        self.assertIsNone(self.client.get('/api/workspace?source=manual').json()['job'])
        with patch.object(server.subprocess,'run') as proc:
            server.run_job(job)
        self.assertEqual(proc.call_args.args[0],[sys.executable,str(server.ROOT/'app.py'),'cached','--holdings',
                                               str(holdings),'--output',str(directory)])
        self.assertEqual(job['status'],'failed')  # Stub returns no report. No old result is substituted.
        self.assertFalse((self.directory/'frozen_portfolio.json').exists())

    def test_cached_cli_without_credentials_and_no_model(self):
        self.save()
        holdings=self.directory/'manual'/'portfolio.json'
        dst=self.directory/'cli'
        args=[sys.executable,str(server.ROOT/'app.py'),'cached','--holdings',str(holdings),'--output',str(dst),
              '--snapshot-only','--skip-price-refresh']
        result=subprocess.run(args,capture_output=True,text=True,timeout=30,env=dict(os.environ,OPENAI_API_KEY=''))
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        snapshot=json.loads((dst/'latest_portfolio.json').read_text())
        self.assertEqual(snapshot['holdings_source'],'manual')
        self.assertEqual(float(snapshot['calculated_equity_value_krw']),300000)
        self.assertFalse((dst/'reports').exists())
        for row in analysis_positions(snapshot):
            self.assertFalse({'quantity','price','value_krw','average_price'}.intersection(row))

    def test_access_scope(self):
        self.assertEqual(self.client.put('/api/portfolio/manual',json=FORM).status_code,403)
        with patch.object(server,'MODE','public'):
            self.assertEqual(self.client.get('/api/portfolio/manual').status_code,403)
            self.assertEqual(self.put(FORM).status_code,403)
            self.assertEqual(self.post().status_code,403)
        self.assertEqual(self.client.get('/api/portfolio/manual',headers={'Host':'other.example'}).status_code,403)

    def test_detects_file_damage(self):
        self.save()
        path=self.directory/'manual'/'portfolio.json'
        packet=json.loads(path.read_text())
        packet['snapshot']['positions'][0]['quantity']='500'
        path.write_text(json.dumps(packet))
        self.assertEqual(self.client.get('/api/portfolio/manual').status_code,422)

    def test_openai_missing_key_checked_before_scheduling(self):
        saved=self.save()
        with patch.dict(os.environ,{'LLM_BACKEND':'openai','OPENAI_API_KEY':''}):
            self.assertEqual(self.post({'revision':saved['revision']}).status_code,409)
        self.assertFalse((self.directory/'manual'/saved['revision']/'holdings.json').is_file())

    def test_missing_codex_executable_is_reported_before_scheduling(self):
        saved = self.save()
        with patch.dict(os.environ, {'LLM_BACKEND': 'codex', 'EQUITY_CODEX_EXECUTABLE': '/missing/codex'}), \
             patch.object(server.threading, 'Thread') as thread:
            response = self.post()
        self.assertEqual(response.status_code, 409)
        self.assertIn('EQUITY_CODEX_EXECUTABLE', response.json()['error'])
        self.assertFalse((self.directory/'manual'/saved['revision']/'holdings.json').exists())
        thread.assert_not_called()
