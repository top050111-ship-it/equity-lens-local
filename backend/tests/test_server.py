"""Offline bridge tests; no broker credentials or model calls required."""
import copy
import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient
import server
from app import demo


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.old_data,self.old_mode,self.old_job=server.DATA,server.MODE,server.job
        server.DATA=Path(self.temp.name)
        server.MODE='local'
        server.job=None
        self.client=TestClient(server.api,base_url='http://127.0.0.1:8000',client=('127.0.0.1',32000))

    def tearDown(self):
        server.DATA,server.MODE,server.job=self.old_data,self.old_mode,self.old_job
        self.temp.cleanup()

    def post(self,path,**kwargs):
        return self.client.post(path,headers={'Origin':'http://127.0.0.1:8000'},**kwargs)

    def test_empty_does_not_fall_back_to_demo(self):
        r=self.client.get('/api/workspace')
        self.assertEqual(r.status_code,200)
        self.assertIsNone(r.json()['snapshot'])

    def test_compiled_ui_and_deep_routes(self):
        import re
        if not (server.DIST / 'index.html').is_file():
            self.skipTest('실제 frontend 빌드가 제공되지 않아 화면 검증 생략')
        for path in ('/','/dashboard','/connect','/project'):
            response=self.client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertIn('Equity Lens',response.text)
        html=self.client.get('/').text
        for asset in re.findall(r'(?:src|href)="(/assets/[^"]+)"',html):
            self.assertEqual(self.client.get(asset).status_code,200)

    def test_python_output_and_partial_report(self):
        demo(server.DATA)
        r=self.client.get('/api/workspace')
        self.assertEqual(r.status_code,200)
        packet=r.json()
        self.assertEqual(len(packet['snapshot']['positions']),2)
        self.assertAlmostEqual(sum(p['weight_pct'] for p in packet['snapshot']['positions']),100)
        packet['report']['complete']=False
        packet['report']['macro']['status']='failed'
        result=self.post('/api/workspace',json={'report':packet['report']})
        self.assertEqual(result.status_code,200)
        self.assertFalse(self.client.get('/api/workspace').json()['report']['complete'])

    def test_public_rejects_real_data_and_actions(self):
        demo(server.DATA)
        server.MODE='public'
        for method,path in [('get','/api/workspace'),('post','/api/workspace'),('post','/api/jobs')]:
            self.assertEqual(getattr(self.client,method)(path).status_code,403)
        self.assertEqual(self.client.get('/api/config').json()['mode'],'public')

    def test_cross_origin_and_host_blocked(self):
        self.assertEqual(self.client.post('/api/jobs',headers={'Origin':'https://evil.example'}).status_code,403)
        self.assertEqual(self.client.get('/api/workspace',headers={'Host':'evil.example'}).status_code,403)
        self.assertEqual(self.client.get('/api/workspace',headers={'Sec-Fetch-Site':'cross-site'}).status_code,403)
        remote=TestClient(server.api,base_url='http://127.0.0.1:8000',client=('192.0.2.1',3000))
        self.assertEqual(remote.get('/api/workspace').status_code,403)

    def test_no_private_file_serving(self):
        for path in ('/.env','/data/latest_portfolio.json','/server.py','/api/unknown','/assets/../server.py'):
            self.assertEqual(self.client.get(path).status_code,404)

    def test_wrong_status_file_and_bad_source(self):
        self.assertEqual(self.post('/api/workspace',json={'report':'some.md'}).status_code,422)
        self.assertEqual(self.post('/api/workspace',json=[]).status_code,422)
        demo(server.DATA)
        r=self.client.get('/api/workspace').json()['report']
        r['sources'][0]['url']='javascript:alert(1)'
        self.assertEqual(self.post('/api/workspace',json={'report':r}).status_code,422)

    def test_double_job_guard(self):
        server.job={'status':'running'}
        self.assertEqual(self.post('/api/jobs').status_code,409)

    def hosted_snapshot(self, basis):
        # Shape of Portfolio.freeze() in backend/hosted/portfolio.py
        # inside a hosted report JSON ({snapshot, basic, ...}).
        at='2025-02-01T00:00:00+00:00'
        rows=[dict(symbol='FAMALPHA',name='FAMALPHA',market='NASDAQ',currency='USD',
                   asset_type='auto',price_source='사용자 입력',price_at=at,price_quality='입력 기준일'),
              dict(symbol='010009',name='010009',market='KOSPI',currency='KRW',
                   asset_type='auto',price_source='사용자 입력',price_at=at,price_quality='입력 기준일')]
        if basis=='value':
            rows[0].update(value_krw='300000',weight_pct=75.0)
            rows[1].update(value_krw='100000',weight_pct=25.0)
            total='400000'
        else:
            rows[0].update(value_krw=None,weight_pct=75.0)
            rows[1].update(value_krw=None,weight_pct=25.0)
            total=None
        return dict(as_of=at,valuation_at=at,holdings_source='manual',scope='입력한 주식·ETF',
                    basis=basis,positions=rows,calculated_equity_value_krw=total)

    def test_hosted_value_snapshot_imports_with_placeholder_warning(self):
        result=self.post('/api/workspace',json={'snapshot':self.hosted_snapshot('value')})
        self.assertEqual(result.status_code,200)
        # The conversion is announced at import time, not silent.
        self.assertTrue(any('자리표시자' in warning for warning in result.json()['warnings']))
        snapshot=self.client.get('/api/workspace').json()['snapshot']
        self.assertEqual(snapshot['calculated_equity_value_krw'],400000)
        self.assertEqual([p['value_krw'] for p in snapshot['positions']],[300000,100000])
        self.assertEqual([p['weight_pct'] for p in snapshot['positions']],[75,25])
        # Quantity/price cannot be derived from a KRW valuation; the
        # placeholder preserves the value and is labelled as unknown.
        self.assertEqual([(p['quantity'],p['price']) for p in snapshot['positions']],
                         [(1,300000),(1,100000)])
        self.assertTrue(all(p['price_quality']=='수량·가격 미확인' for p in snapshot['positions']))
        self.assertTrue(any('자리표시자' in warning for warning in snapshot['warnings']))

    def test_hosted_weight_snapshot_rejected_with_reason_and_alternative(self):
        result=self.post('/api/workspace',json={'snapshot':self.hosted_snapshot('weight')})
        self.assertEqual(result.status_code,422)
        error=result.json()['error']
        self.assertIn('비중만 있는 호스팅 스냅샷은 로컬 포트폴리오로 가져올 수 없습니다',error)
        self.assertIn('원화 평가액 방식으로 다시 입력',error)
        self.assertIn('로컬 수기 입력',error)
        # Nothing was stored from the rejected import.
        self.assertIsNone(self.client.get('/api/workspace').json()['snapshot'])


if __name__=='__main__':
    unittest.main()
