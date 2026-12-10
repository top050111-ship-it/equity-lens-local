"""Report grounding, Responses transport, metering and frozen pilot regression cases."""
import copy
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from agents import Finding, Model, Report, review_report
from compare_models import (DEFAULT_BUNDLE, RUBRIC, assesses_improvement, compare, digest, read_json,
                            select, trial)
from evidence_grounding import evidence_scope_issues, interpretation_issues, period_fits
from model_runtime import ModelOutputError, openai_answer
from model_usage import record_openai_usage, usage_summary


def financial(value, start, end, basis='quarter', **overrides):
    data = dict(start=start,end=end,basis=basis,scope='consolidated',unit='USD',symbol='RKLB',
                facts=[{'metric':'revenue','value':str(value)}])
    return dict(id='F'+end,kind='financial',content=json.dumps({**data,**overrides}))


class InterpretationTests(unittest.TestCase):
    def setUp(self):
        self.q = financial(100,'2025-07-01','2025-09-30')
        self.ytd = financial(340,'2025-01-01','2025-09-30','ytd')
        self.m = read_json(DEFAULT_BUNDLE)['macro']['sources']
        self.check = lambda text,sources: interpretation_issues(text,sources,'company')

    def test_quarter_amount_is_checked_against_specific_period(self):
        also = financial(80,'2025-04-01','2025-06-30')
        for text in ['2025년 2분기 매출은 100 USD를 기록했다.','2025년 3분기 매출은 340 USD를 기록했다.',
                     '2025년 3분기 누적 매출은 100 USD를 기록했다.','연간 매출은 100 USD를 기록했다.']:
            with self.subTest(text=text):
                self.assertTrue(self.check(text,[self.q,self.ytd,also]))
        self.assertFalse(self.check('2025년 3분기 매출은 100 USD를 기록했다.',[self.q,self.ytd,also]))
        self.assertFalse(self.check('2025년 3분기 누적 매출은 340 USD를 기록했다.',[self.q,self.ytd]))

    def test_half_year_duration_and_half(self):
        half = financial(160,'2025-01-01','2025-06-30','ytd')
        self.assertFalse(self.check('상반기 매출은 160 USD를 기록했다.',[half]))
        self.assertTrue(self.check('하반기 매출은 160 USD를 기록했다.',[half]))
        self.assertTrue(self.check('반기 매출은 340 USD를 기록했다.',[self.ytd]))
        self.assertTrue(self.check('9개월 누적 매출은 160 USD를 기록했다.',[half]))
        self.assertTrue(period_fits('연간',{'basis':'annual'}))

    def test_last_comparable_pair_and_explicit_historical_exception(self):
        past = [financial(150,'2024-07-01','2024-09-30'),financial(90,'2023-07-01','2023-09-30')]
        self.assertTrue(self.check('매출이 전년 대비 증가했다.',[self.q,*past]))
        self.assertFalse(self.check('매출이 전년 대비 감소했다.',[self.q,*past]))
        self.assertFalse(self.check('2024년 3분기 매출이 전년 대비 증가했다.',[self.q,*past]))

    def test_unmatched_basis_currency_or_scope_cannot_prove_growth(self):
        for prior in (self.ytd,financial(50,'2024-07-01','2024-09-30',scope='separate'),
                      financial(50,'2024-07-01','2024-09-30',unit='KRW')):
            with self.subTest(prior=prior):
                self.assertTrue(self.check('매출이 전년 대비 증가했다.',[self.q,prior]))
        self.assertFalse(self.check('매출이 증가한다면 현금 회수 시점을 살펴볼 수 있다.',[self.q]))

    def test_etf_and_business_require_right_subject_and_evidence(self):
        self.assertTrue(interpretation_issues('ETF의 영업이익이 증가했다.',[self.q],'fund'))
        self.assertTrue(interpretation_issues('신규 계약이 성사됐다.',[self.q],'company','catalyst'))
        self.assertTrue(interpretation_issues('상품 구조',[], 'company','fund_structure'))
        source={'kind':'fund_document','content':'The fund seeks daily leveraged exposure.'}
        self.assertFalse(interpretation_issues('추종 목표의 기준은 일간이다.',[source],'fund','fund_structure'))
        self.assertTrue(evidence_scope_issues('수주잔고가 커지면 매출이 늘 수 있다.',[self.q]))

    def test_rate_level_direction_and_causal_guard(self):
        self.assertTrue(self.check('국채금리가 하락했다.',self.m))
        self.assertFalse(self.check('국채금리가 상승했다.',self.m))
        self.assertFalse(self.check('금리가 하락한다면 할인율 경로가 달라질 수 있다.',self.m))
        self.assertTrue(evidence_scope_issues('금리 상승이 경제 활동을 촉진한다.',self.m))

    def test_segment_revenue_does_not_establish_launch_activity_or_test_completion(self):
        sources=read_json(DEFAULT_BUNDLE)['portfolio']['sources']
        segment=[s for s in sources if s['id']=='E0aacd34776aa']
        self.assertTrue(evidence_scope_issues('발사 활동 증가 및 시험 프로세스 성공으로 인한 수요 증가',segment))
        self.assertTrue(evidence_scope_issues('시험 프로세스의 성공적 완료가 지속될 수 있다.',segment))
        self.assertFalse(evidence_scope_issues('사업부 매출이 유지된다면 해당 부문의 기여도를 지켜볼 수 있다.',segment))
        cadence={'kind':'filing_excerpt','content':'The company conducted 12 orbital launches.'}
        self.assertFalse(evidence_scope_issues('발사 활동 증가 가능성을 검토한다.',[cadence]))

    def test_prerequisite_in_filing_cannot_be_reversed(self):
        sources=read_json(DEFAULT_BUNDLE)['portfolio']['sources']
        release=[s for s in sources if s['id']=='Eb7cb2c73d306']
        self.assertTrue(evidence_scope_issues('첫 번째 발사 이후 시험 이정표가 성공적으로 완료되지 않으면 지연될 수 있다.',release))
        self.assertTrue(evidence_scope_issues('첫 번째 발사 후, 우주 시스템의 품질 검증 및 수락 프로그램이 완료될 때까지 자금이 필요하다.',release))
        self.assertTrue(evidence_scope_issues('첫 번째 발사가 성공적으로 완료되면, 품질 검증 및 수락 프로그램이 진행된다.',release))
        self.assertFalse(evidence_scope_issues('자격시험 완료 후 첫 발사 준비로 이어질 수 있다.',release))

    def test_observation_count_is_not_a_calendar_duration(self):
        from evidence_grounding import indicator_issues
        self.assertTrue(indicator_issues('국채금리가 3일간 상승했다.',self.m))
        self.assertFalse(indicator_issues('최근 세 관측에서 확인한 국채금리다.',self.m))

    def test_countercase_copied_from_monitor_rejected_pre_review(self):
        note='다음 공시의 부문 실적을 확인한다.'
        f=Finding(subject='RKLB',claim='조달 여건의 변화를 살펴볼 수 있다.',kind='scenario',
                  evidence_ids=[self.m[0]['id']],confidence='medium',counterpoint=note,revisit_when=note)
        draft=Report(summary='',findings=[f],conflicts=[],watchlist=[],limitations=[])
        checked,audit=review_report(object(),'macro',draft,{'sources':self.m})
        self.assertFalse(checked.findings)
        self.assertIn('반대 설명',audit[0]['reason'])


USAGE={'input_tokens':1000,'input_tokens_details':{'cached_tokens':200},'output_tokens':300,
       'output_tokens_details':{'reasoning_tokens':140}}


def response(answer, **kwargs):
    return {'status':'completed','model':'gpt-5.4','usage':copy.deepcopy(USAGE),
            'output':[{'type':'reasoning','summary':[{'text':'reasoning summary'}]},
                      {'type':'message','role':'assistant','content':[{'type':'output_text','text':json.dumps(answer)}]}],
            **kwargs}


class OpenAIContractTests(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'OPENAI_API_KEY':'fake-test-token','OPENAI_MAX_OUTPUT_TOKENS':'22000',
                                  'OPENAI_REASONING_EFFORT':'high','OPENAI_PRICE_MODEL':''})
        env.start()
        self.addCleanup(env.stop)
        self.model=Model(backend='openai',model='gpt-5.4')
        self.bundle=read_json(DEFAULT_BUNDLE)

    def test_all_roles_accept_realistic_responses_format_and_emit_citations(self):
        requests = {}
        def transport(role,url,**kwargs):
            self.assertEqual(url,'https://api.openai.com/v1/responses')
            body=kwargs['body']
            payload=json.loads(body['input'])
            requests[role]=payload
            self.assertIs(body['store'],False)
            self.assertEqual(body['max_output_tokens'],22000)
            self.assertEqual(body['reasoning'],{'effort':'high'})
            fmt=body['text']['format']
            self.assertTrue(fmt['strict'])
            for obj in (fmt['schema'],*fmt['schema'].get('$defs',{}).values()):
                if obj.get('type')=='object':
                    self.assertFalse(obj['additionalProperties'])
                    self.assertEqual(set(obj['required']),set(obj['properties']))
            if role=='macro':
                return response({'findings':[dict(observation_id='O0',kind='scenario',confidence='medium',
                    interpretation='금리가 높게 유지되면 할인율 부담이 커질 수 있다.',
                    counterpoint='기대 현금흐름이 커지면 영향이 상쇄될 수 있다.',revisit_when='다음 장기금리 관측을 확인한다.')]})
            if role=='issuer_research':
                choices=payload['observation_choices']
                chosen=next(c for c in choices if c['evidence_id']=='Eb7cb2c73d306')
                return response({'insights':[dict(topic='catalyst',title='뉴트론 시험 일정',kind='scenario',
                    observation_ids=[chosen['observation_id']],counter_observation_id='',
                    interpretation='시험이 완료되면 첫 비행 준비가 진행될 수 있다.',
                    mechanism='검증을 마쳐야 다음 단계에 착수할 수 있다.',horizon='자격시험 결과가 공개되는 시점',
                    countercase='설계 수정이 필요하면 일정이 늦어질 수 있다.',
                    monitor='다음 공식 발표에서 자격시험 완료 여부를 확인한다.',impact='uncertain')]})
            if role=='synthesis':
                g=payload['source_groups']
                return response({'findings':[dict(company_evidence_id=g['portfolio'][0],macro_evidence_id=g['macro'][0],
                    mechanism='장기 금리가 높은 상태로 유지되면 개발이 늦어질 때 미래 현금흐름의 할인 부담이 커질 수 있다.',
                    counterpoint='일정 진척이 확인되면 예상 현금흐름의 시점이 달라질 수 있다.', horizon='medium',
                    timeframe='다음 시험 결과와 이후 장기 금리 관측까지',monitor='차기 시험 결과와 국채금리를 확인한다.',
                    counter_evidence_id='')]})
            self.assertTrue(role.endswith('_review'),role)
            decisions=[]
            for item in payload['items']:
                spans=[next(s['span_id'] for s in payload['source_spans']
                            if s['evidence_id']==eid and s['field']=='content') for eid in item['evidence_ids']]
                decisions.append(dict(item_id=item['item_id'],supported=True,portfolio_linked=role=='synthesis_review',
                                      duplicate_of='',reason='고정 입력에서 선택한 원문 구절을 반환하는 계약 검사',span_ids=spans))
            return response({'decisions':decisions})
        with tempfile.TemporaryDirectory() as tmp, patch('agents.progress_request',side_effect=transport):
            path=Path(tmp)
            data=select(self.bundle,['RKLB'])
            result=trial(data,'openai','gpt-5.4',path)
            self.assertTrue(result['complete'],read_json(path/'report.json')['warnings'])
            self.assertEqual(set(requests),{'macro','macro_review','issuer_research','portfolio_review','synthesis','synthesis_review'})
            self.assertNotIn('positions',requests['macro_review'])
            self.assertEqual(result['usage']['reasoning_tokens'],6*140)
            self.assertEqual(result['quality']['structural_errors'],[])
            c=read_json(path/'report.json')['research_v2']['companies'][0]
            self.assertIn('대안 가정',c['insights'][0]['countercase'])
            self.assertTrue(c['macro_links'])
            md=(path/'report.md').read_text()
            self.assertIn('공식 재무수치',md)
            self.assertIn('9개월 누적',md)
            self.assertIn('뉴트론 시험 일정',md)
            log=(path/'calls.jsonl').read_text()
            self.assertNotIn('fake-test-token',log)

    def test_refusal_truncation_failed_and_empty_are_measured(self):
        failures=[
            (response({},output=[{'type':'message','role':'assistant','content':[{'type':'refusal','refusal':'no'}]}]),'MODEL_REFUSAL'),
            (response({},status='incomplete',incomplete_details={'reason':'max_output_tokens'}),'MODEL_OUTPUT_TRUNCATED'),
            (response({},status='failed'),'MODEL_RESPONSE_FAILED'),(response({},output=[]),'MODEL_EMPTY_OUTPUT')]
        for raw,code in failures:
            with self.subTest(code=code),patch('agents.progress_request',return_value=raw):
                with self.assertRaises(ModelOutputError):
                    self.model.analyze('macro',self.bundle['macro'])
                event=self.model.telemetry[-1]
                self.assertEqual(event['error_code'],code)
                self.assertEqual(Decimal(event['cost_usd']),Decimal('.00655'))
                self.assertEqual(event['reasoning_tokens'],140)

    def test_response_text_combination_ignores_nonassistant_messages(self):
        items=[{'type':'message','role':'user','content':[{'type':'output_text','text':'wrong'}]},
               {'type':'reasoning','content':[{'type':'output_text','text':'wrong'}]},
               {'type':'message','role':'assistant','content':[{'type':'output_text','text':'{"a":'},
                                                           {'type':'output_text','text':'2}'}]}]
        self.assertEqual(json.loads(openai_answer(response({},output=items))),{'a':2})

    def test_dynamic_selection_counts_and_unknown_ids_fail_closed(self):
        bad=dict(observation_id='absent',kind='scenario',confidence='medium',
                 interpretation='조건부 영향',counterpoint='대안',revisit_when='다음 공시')
        for values in ([bad],[{**bad,'observation_id':'O0'}]*5):
            with patch('agents.progress_request',return_value=response({'findings':values})):
                with self.assertRaises(ModelOutputError):
                    self.model.analyze('macro',self.bundle['macro'])
                self.assertEqual(self.model.telemetry[-1]['error_code'],'MODEL_SELECTION_INVALID')

    def test_cache_write_read_and_reasoning_are_not_double_charged(self):
        usage=copy.deepcopy(USAGE)
        usage['input_tokens_details'].update(cache_write_tokens=100,cache_write_tokens_details={'ttl_12h_tokens':10})
        event={'model':'gpt-6.2-astra','status':'validated'}
        record_openai_usage(event,{'model':'gpt-6.2-astra','usage':usage})
        self.assertEqual(Decimal(event['cost_usd']),Decimal('.01878'))
        sums=usage_summary([event,event],'openai')
        self.assertEqual(sums['output_tokens'],600)
        self.assertEqual(sums['reasoning_tokens'],280)
        self.assertEqual(Decimal(sums['provider_cost_usd']),Decimal('.03756'))

    def test_unknown_or_missing_usage_is_not_zero_dollars(self):
        for raw in ({'model':'unpriced','usage':USAGE},{'model':'gpt-6.2-astra','usage':USAGE},{'model':'gpt-5.4'}):
            event={'model':raw['model'],'status':'failed'}
            record_openai_usage(event,raw)
            self.assertIsNone(usage_summary([event],'openai')['provider_cost_usd'])
        self.assertEqual(usage_summary([{'status':'validated','output_tokens':100}],'ollama')['provider_cost_usd'],'0')
        self.assertIsNone(usage_summary([{'status':'validated','output_tokens':100}],'ollama')['reasoning_tokens'])

    def test_explicitly_priced_model_and_invalid_override(self):
        event={'model':'custom','status':'validated'}
        with patch.dict(os.environ,{'OPENAI_PRICE_MODEL':'custom','OPENAI_STANDARD_PRICES':'2.5,.25,15,0,0'}):
            record_openai_usage(event,{'usage':USAGE})
            self.assertEqual(Decimal(event['cost_usd']),Decimal('.00655'))
        with patch.dict(os.environ,{'OPENAI_PRICE_MODEL':'custom','OPENAI_STANDARD_PRICES':'-2,0,1,0,0'}):
            record_openai_usage(event,{'usage':USAGE})
            self.assertIsNone(event['cost_usd'])
            self.assertEqual(event['cost_status'],'invalid_custom_rates')


class ComparisonTests(unittest.TestCase):
    def test_pilot_does_not_modify_input_or_consume_an_api_call_without_a_key(self):
        bundle=read_json(DEFAULT_BUNDLE)
        original=digest(bundle)
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{'OPENAI_API_KEY':''}),patch('compare_models.trial') as call:
            result=compare(bundle,['RKLB'],Path(tmp),['openai'],'gpt-5.4')
            self.assertEqual(result['status'],{'ollama':'not_run','openai':'missing_api_key'})
            self.assertFalse(result['approved_for_six'])
            call.assert_not_called()
            self.assertEqual(original,digest(bundle))
            altered=copy.deepcopy(bundle)
            altered['as_of']='2025-11-11T00:00:00Z'
            with self.assertRaises(ValueError):
                compare(altered,['RKLB'],Path(tmp),[],'gpt-5.4')

    def test_saved_trial_is_reused_without_rebilling(self):
        bundle=read_json(DEFAULT_BUNDLE)
        with tempfile.TemporaryDirectory() as tmp,patch('compare_models.trial') as call:
            out=Path(tmp)
            compare(bundle,['RKLB'],out,[],'gpt-5.4')
            (out/'openai').mkdir()
            (out/'openai'/'result.json').write_text(json.dumps(dict(complete=False,quality={},usage={})))
            second=compare(bundle,['RKLB'],out,['openai'],'gpt-5.4')
            self.assertEqual(second['status']['openai'],'partial')
            call.assert_not_called()

    def test_interrupt_preserves_partial_usage_and_blocks_retry(self):
        bundle=read_json(DEFAULT_BUNDLE)
        with tempfile.TemporaryDirectory() as tmp,patch('compare_models.trial') as call:
            out=Path(tmp); dst=out/'openai'; dst.mkdir()
            (dst/'started.json').write_text('{}')
            (dst/'calls.jsonl').write_text(json.dumps({'status':'validated','cost_usd':'.001','input_tokens':10,'output_tokens':1})+'\n')
            second=compare(bundle,['RKLB'],out,['openai'],'gpt-5.4')
            self.assertEqual(second['status']['openai'],'interrupted_check_usage')
            self.assertIsNone(second['results']['openai']['usage']['provider_cost_usd'])
            self.assertEqual(second['results']['openai']['usage']['accounted_cost_usd'],'0.001')
            call.assert_not_called()

    def test_expansion_needs_grounded_review_measured_cost_and_identical_inputs(self):
        trial_result=dict(complete=True,quality={'structural_errors':[]},issuer_inputs={'RKLB':['P']},macro_inputs=['M'],
                          usage={'output_tokens':10,'provider_cost_usd':'0.001'})
        results={p:copy.deepcopy(trial_result) for p in ('openai','ollama')}
        review={'signature':'s',**{p:{k:{'score':1,'evidence_note':'P · 실제 평가란의 예제'} for k in RUBRIC}
                                   for p in ('openai','ollama')}}
        self.assertFalse(assesses_improvement(results,review,'s'))
        review['openai']['readability']['score']=2
        self.assertTrue(assesses_improvement(results,review,'s'))
        review['openai']['facts']['score']=0
        self.assertFalse(assesses_improvement(results,review,'s'))
        review['openai']['facts']['score']=1
        results['openai']['usage']['provider_cost_usd']=None
        self.assertFalse(assesses_improvement(results,review,'s'))
        results['openai']['usage']['provider_cost_usd']='.002'
        results['openai']['macro_inputs']=['different']
        self.assertFalse(assesses_improvement(results,review,'s'))
