# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Model transport, application validation and failure diagnostics kept as separate steps."""
from __future__ import annotations

import copy
import json
import math
import os
import time
import uuid
import hashlib
import platform
import threading
from pathlib import Path
from typing import TypeVar
from pydantic import BaseModel, ValidationError
from common import now
from model_usage import record_openai_usage

Output = TypeVar('Output', bound=BaseModel)
CLOUD_BACKENDS = ('openai', 'codex')
# Serializes diagnostic appends (and their size trim) within this
# process so parallel model calls cannot interleave a rewrite.
_DIAGNOSTIC_LOCK = threading.Lock()


def runtime_info():
    import pydantic
    root=Path(__file__).resolve().parent
    files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.glob('*.py'))}
    return {'python':platform.python_version(),'pydantic':pydantic.__version__,
            'platform':platform.system()+' '+platform.machine(),'code_sha256':files}


class ContextBudgetError(ValueError):
    pass


class ModelSettingsError(ValueError):
    pass


class ModelOutputError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


CODEX_USAGE_LIMIT = 'CODEX_USAGE_LIMIT'


def codex_usage_limited(model, since):
    return getattr(model, 'backend', None) == 'codex' and any(
        event.get('error_code') == CODEX_USAGE_LIMIT for event in getattr(model, 'telemetry', [])[since:]
    )


def safe_code(exc):
    if getattr(exc,'code',None)=='BUDGET_EXCEEDED':return 'BUDGET_EXCEEDED'
    if isinstance(exc,ModelSettingsError):return 'MODEL_SETTINGS_INVALID'
    if isinstance(exc, ContextBudgetError):return 'MODEL_CONTEXT_BUDGET'
    if isinstance(exc, ValidationError):return 'MODEL_SCHEMA_INVALID'
    if isinstance(exc, ModelOutputError):return exc.code
    if isinstance(exc, TimeoutError):return 'MODEL_TIMEOUT'
    if getattr(exc,'category',None)=='timeout':return 'MODEL_TIMEOUT'
    if hasattr(exc,'status'):return 'MODEL_HTTP_'+str(exc.status)
    return type(exc).__name__


def bounded_int(name, default, minimum, maximum):
    try:value=int(os.getenv(name,str(default)))
    except (TypeError,ValueError):raise ModelSettingsError(name+' must be an integer') from None
    if not minimum <= value <= maximum:raise ModelSettingsError(name+' is outside its supported range')
    return value


def transport_schema(schema):
    """Keep a simple decoding grammar; validate lengths/patterns with Pydantic afterwards.

    Multilingual string regex/length constraints are not a substitute for validation.
    In particular, a digit-free grammar makes ordinary labels such as HBM3E awkward.
    """
    result=copy.deepcopy(schema)
    def visit(value):
        if isinstance(value,dict):
            for key in ('pattern','minLength','maxLength','format'):value.pop(key,None)
            for child in value.values():visit(child)
        elif isinstance(value,list):
            for child in value:visit(child)
    visit(result)
    return result


def openai_schema(schema):
    """Use a strict object grammar, enforcing application bounds after decoding."""
    def visit(node):
        if not isinstance(node,dict):
            return node
        result = {k:v for k,v in node.items() if k not in
                  ('default','title','minLength','maxLength','pattern','format','minItems','maxItems')}
        for key in ('properties','$defs'):
            if key in result:
                result[key] = {name:visit(child) for name,child in result[key].items()}
        if 'items' in result:
            result['items'] = visit(result['items'])
        for key in ('anyOf','oneOf'):
            if key in result:
                result[key] = [visit(child) for child in result[key]]
        if result.get('type') == 'object':
            result.update(required=list(result.get('properties',{})), additionalProperties=False)
        return result
    return visit(schema)


def openai_answer(response):
    if not isinstance(response,dict):
        raise ModelOutputError('MODEL_RESPONSE_INCOMPLETE','missing response')
    status = response.get('status')
    if status != 'completed':
        reason = (response.get('incomplete_details') or {}).get('reason')
        code = 'MODEL_OUTPUT_TRUNCATED' if reason == 'max_output_tokens' else (
            'MODEL_RESPONSE_FAILED' if status == 'failed' else 'MODEL_RESPONSE_INCOMPLETE')
        raise ModelOutputError(code,'model did not complete')
    texts = []
    for item in response.get('output') or []:
        if not isinstance(item,dict) or item.get('type','message') != 'message' or item.get('role','assistant') != 'assistant':
            continue
        for part in item.get('content') or []:
            if not isinstance(part,dict):
                continue
            if part.get('type') == 'refusal':
                raise ModelOutputError('MODEL_REFUSAL','model declined the request')
            if part.get('type') == 'output_text' and isinstance(part.get('text'),str):
                texts.append(part['text'])
    return ''.join(texts)


def sampling_options(model_name, think):
    # Qwen3's model card explicitly warns against greedy decoding. Other models
    # retain conservative sampling. Overrides are validated, never silently capped.
    qwen = model_name.lower().startswith('qwen3')
    defaults = (0.6, 0.95) if think else (0.7, 0.8)
    try:
        temperature=float(os.getenv('OLLAMA_TEMPERATURE',str(defaults[0] if qwen else 0.1)))
        top_p=float(os.getenv('OLLAMA_TOP_P',str(defaults[1] if qwen else 0.9)))
    except ValueError:raise ModelSettingsError('Invalid Ollama sampling settings') from None
    if not math.isfinite(temperature) or not 0 <= temperature <= 2 or not math.isfinite(top_p) or not 0 < top_p <= 1:
        raise ModelSettingsError('Invalid Ollama sampling settings')
    return {'temperature':temperature,'top_p':top_p,'top_k':20 if qwen else 40,'min_p':0}


def check_selections(value,schema):
    """Check runtime ID enums/counts that cannot live in reusable model types.

    This supplements Pydantic; it is intentionally not a general JSON Schema
    implementation. Types, required fields and model bounds remain Pydantic's job.
    """
    def visit(item,node,path):
        if '$ref' in node:
            name=node['$ref'].rsplit('/',1)[-1]
            node=schema.get('$defs',{}).get(name,{})
        if isinstance(item,str) and not node.get('minLength',0) <= len(item) <= node.get('maxLength',len(item)):
            raise ModelOutputError('MODEL_SELECTION_INVALID','invalid field length at '+path)
        if isinstance(item,dict) and not set(node.get('required',[])) <= set(item):
            raise ModelOutputError('MODEL_SCHEMA_INVALID','missing required field at '+path)
        if 'enum' in node and item not in node['enum']:
            raise ModelOutputError('MODEL_SELECTION_INVALID','invalid selection at '+path)
        if isinstance(item,list):
            if len(item)<node.get('minItems',0) or len(item)>node.get('maxItems',len(item)):
                raise ModelOutputError('MODEL_SELECTION_INVALID','invalid item count at '+path)
            for index,child in enumerate(item):visit(child,node.get('items',{}),path+'/'+str(index))
        elif isinstance(item,dict):
            for key,child in item.items():visit(child,node.get('properties',{}).get(key,{}),path+'/'+key)
    visit(value,schema,'')


def codex_issuer_selections(draft, schema, event):
    """Keep individually valid issuer candidates for the ordinary evidence review."""
    items = draft['insights']
    outer = schema['properties']['insights']
    if len(items) > outer['maxItems'] or not items:
        return draft  # Validate the envelope through the usual path below.
    accepted, rejected = [], []
    for index, item in enumerate(items):
        try:
            check_selections({'insights':[item]}, schema)
        except ModelOutputError as exc:
            if exc.code != 'MODEL_SELECTION_INVALID':
                raise
            rejected.append({'index':index,'reason':str(exc)})
        else:
            accepted.append(item)
    if rejected:
        event['rejected_model_items'] = rejected
    if not accepted:
        raise ModelOutputError('MODEL_SELECTION_INVALID', 'No issuer candidate satisfies the selection rules')
    return {**draft, 'insights':accepted}


def validated_review_output(raw, output_type, schema, wire, event):
    """A malformed row must never stand in for an independent review of another item."""
    expected = schema['$defs']['SpanDecision']['properties']['item_id']['enum']
    rows = raw.get('decisions') if isinstance(raw, dict) else None
    if not isinstance(rows, list) or set(raw) != {'decisions'} or len(rows) > 6:
        raise ModelOutputError('MODEL_SCHEMA_INVALID', 'Invalid review response envelope')

    by_id = {key: [] for key in expected}
    rejected = []
    for row in rows:
        key = row.get('item_id') if isinstance(row, dict) else None
        if not isinstance(key, str) or key not in by_id:
            rejected.append({'reason': 'unexpected_item_id'})
            continue
        by_id[key].append(row)
    # Enforce field constraints per row. The outer list is rebuilt from trusted IDs.
    row_schema = {
        '$defs':schema['$defs'],
        'properties':{'decisions':{'type':'array','items':{'$ref':'#/$defs/SpanDecision'}}},
    }
    validated = []
    for key, candidates in by_id.items():
        if len(candidates) != 1:
            reason = 'missing_decision' if not candidates else 'duplicate_item_id'
        else:
            one = {'decisions':candidates}
            try:
                output_type.model_validate(one, strict=True)
                check_selections(one, row_schema)
            except (ValidationError, ModelOutputError) as exc:
                reason = safe_code(exc)
            else:
                validated.append(candidates[0])
                continue
        rejected.append({'item_id':key,'reason':reason})
        validated.append(dict(item_id=key,supported=False,portfolio_linked=False,duplicate_of='',
                              reason='원문 검토 응답 미확인 ['+reason+']',span_ids=[]))
    if rejected:
        event['rejected_review_decisions'] = rejected
    normalized = {'decisions':validated}
    check_selections(normalized,wire)
    return output_type.model_validate(normalized)


def generate(model, system, payload, output_type: type[Output], role, request_fn, schema_override=None) -> Output:
    guard=getattr(model,'budget_guard',None)
    if guard is not None:
        guard.before_call()
    event={'call_id':uuid.uuid4().hex[:16],'role':role,'at':now(),'status':'started',
           'schema':output_type.__name__,'backend':model.backend,'model':model.model}
    if not hasattr(model,'telemetry'):model.telemetry=[]
    # Record before calling/validating, so a totally failed run still has evidence.
    model.telemetry.append(event)
    started=time.monotonic();output='';response=None
    try:
        serialized=json.dumps(payload,ensure_ascii=False,allow_nan=False)
        if len(serialized)>180_000:raise ContextBudgetError('Evidence bundle exceeds context budget')
        schema=schema_override or output_type.model_json_schema()
        if model.backend=='openai':
            max_output = bounded_int('OPENAI_MAX_OUTPUT_TOKENS', 32768, 16, 128000)
            timeout = bounded_int('OPENAI_TIMEOUT', 600, 10, 3600)
            wire = openai_schema(schema)
            body = dict(model=model.model, store=False, instructions=system, input=serialized,
                        max_output_tokens=max_output, service_tier='default',
                        text={'format':{'type':'json_schema','name':output_type.__name__,'strict':True,'schema':wire}})
            effort = os.getenv('OPENAI_REASONING_EFFORT','').strip()
            if effort:
                body['reasoning'] = {'effort':effort}
            event['settings'] = dict(max_output_tokens=max_output,timeout=timeout,reasoning_effort=effort or None)
            response = request_fn(role,'https://api.openai.com/v1/responses',timeout=timeout,attempts=1,capture_error=True,
                                  headers={'Authorization':'Bearer '+os.environ['OPENAI_API_KEY']},body=body)
            if isinstance(response,dict):
                event['response_status'] = response.get('status')
                event['incomplete_reason'] = (response.get('incomplete_details') or {}).get('reason')
                record_openai_usage(event,response)
            output = openai_answer(response)

        elif model.backend == 'codex':
            from codex_provider import run_codex
            timeout = bounded_int('EQUITY_CODEX_TIMEOUT', 480, 10, 3600)
            wire = openai_schema(schema)
            event['settings'] = {'timeout': timeout, 'auth': 'chatgpt'}
            output = run_codex(model.model, system, serialized, wire, timeout, event)

        else:
            num_predict=bounded_int('OLLAMA_NUM_PREDICT',4800,512,16384)
            num_ctx=bounded_int('OLLAMA_NUM_CTX',16384,4096,131072)
            timeout=bounded_int('OLLAMA_TIMEOUT',900,10,3600)
            num_batch=bounded_int('OLLAMA_NUM_BATCH',128,16,1024)
            # All bounded research/review contracts are answer-only. Enabling
            # thinking here can consume the entire output budget before JSON.
            think=False
            sampling=sampling_options(model.model,think)
            wire=transport_schema(schema)
            # Ground the requested object shape in the prompt, as well as the API grammar.
            grounded_system=system+'\n반드시 다음 JSON 스키마의 키와 자료형으로만 출력한다:\n'+json.dumps(wire,ensure_ascii=False,separators=(',',':'))
            estimate=(len((grounded_system+serialized+json.dumps(wire,ensure_ascii=False)).encode())+1)//2
            event['settings']={'num_predict':num_predict,'num_ctx':num_ctx,'num_batch':num_batch,'think':think,'timeout':timeout,**sampling}
            event['estimated_input_tokens']=estimate
            if estimate+num_predict>num_ctx:raise ContextBudgetError('Input and output reservation exceed OLLAMA_NUM_CTX')
            response=request_fn(role,'http://127.0.0.1:11434/api/chat',timeout=timeout,attempts=1,capture_error=True,
                body={'model':model.model,'stream':False,'think':think,'keep_alive':'10m',
                      'options':{'num_predict':num_predict,'num_ctx':num_ctx,'num_batch':num_batch,**sampling},'format':wire,
                      'messages':[{'role':'system','content':grounded_system},{'role':'user','content':serialized}]})
            if isinstance(response,dict):
                message=response.get('message')
                if isinstance(message,dict):
                    output=message.get('content','')
                    event['thinking_characters']=len(str(message.get('thinking') or ''))
                event.update(done=response.get('done'),done_reason=response.get('done_reason'))
            if isinstance(response,dict) and response.get('done_reason')=='length':
                raise ModelOutputError('MODEL_OUTPUT_TRUNCATED','local model output truncated; increase OLLAMA_NUM_PREDICT')
            if not isinstance(response,dict) or response.get('done') is not True:
                raise ModelOutputError('MODEL_RESPONSE_INCOMPLETE','local model did not complete')
        if not isinstance(output,str) or not output.strip():
            raise ModelOutputError('MODEL_EMPTY_OUTPUT','model returned no answer text')
        if (model.backend == 'codex' and role.endswith('_review') and schema_override
                and 'SpanDecision' in schema.get('$defs',{})):
            try:
                raw_review = json.loads(output)
            except ValueError:
                raise ModelOutputError('MODEL_SCHEMA_INVALID', 'Could not decode review JSON') from None
            parsed = validated_review_output(raw_review,output_type,schema,wire,event)
            event['status']='validated'
            return parsed

        parsed=output_type.model_validate_json(output)
        if model.backend in CLOUD_BACKENDS:
            raw = json.loads(output)
            if model.backend == 'codex' and role == 'issuer_research' and schema_override and 'insights' in schema['properties']:
                raw = codex_issuer_selections(raw, schema, event)
                if event.get('rejected_model_items'):
                    parsed = output_type.model_validate(raw)
            check_selections(raw,wire)
        check_selections(parsed.model_dump(mode='json'),schema)
        event['status']='validated'
        return parsed
    except BaseException as exc:
        event.update(status='cancelled' if isinstance(exc,KeyboardInterrupt) else 'failed',error_code=safe_code(exc))
        if isinstance(exc,ModelSettingsError):event['configuration_error']=str(exc)
        if isinstance(getattr(exc,'detail',None),str):event['provider_error' if model.backend=='openai' else 'local_server_error']=exc.detail
        if isinstance(exc,ValidationError):
            event['validation_errors']=[{'path':list(e['loc']),'type':e['type']} for e in exc.errors(include_input=False,include_url=False)[:12]]
        raise
    finally:
        if guard is not None:
            guard.after_call(event)
        event['elapsed_seconds']=round(time.monotonic()-started,3)
        if isinstance(response,dict):
            usage=response.get('usage')
            usage=usage if isinstance(usage,dict) else {}
            for key,value in {
                'input_tokens':usage.get('input_tokens',response.get('prompt_eval_count')),
                'output_tokens':usage.get('output_tokens',response.get('eval_count')),
                'load_duration_ns':response.get('load_duration'), 'prompt_duration_ns':response.get('prompt_eval_duration'),
                'generation_duration_ns':response.get('eval_duration'),
            }.items():
                if isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value):event[key]=value
        if isinstance(output,str):
            event['output_characters']=len(output)
            if output:
                # A type-valid answer can still fail citation/meaning checks.
                # Retain the native text for diagnosing those later failures too.
                event['unverified_output']=output[:16000]+('\n[... output omitted ...]\n'+output[-4000:] if len(output)>20000 else output[16000:])
                event['output_excerpted']=len(output)>20000
        log_path=getattr(model,'diagnostic_path',None)
        if log_path:
            # Preserve completed attempts even if a later call is interrupted.
            # Failure to save diagnostics must not replace the actual model error.
            try:
                path=Path(log_path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
                with _DIAGNOSTIC_LOCK:
                    # A single append-only log (worker/replay) must
                    # not grow without bound between retention runs:
                    # trim to the newest half-cap of lines first.
                    try:
                        from retention import retention_settings, trim_jsonl
                        cap=retention_settings()['diagnostic_max_bytes']
                        if cap:trim_jsonl(path,cap,keep_bytes=cap//2)
                    except Exception:pass
                    fd=os.open(path,os.O_WRONLY|os.O_APPEND|os.O_CREAT,0o600)
                    os.fchmod(fd,0o600)
                    with os.fdopen(fd,'a',encoding='utf-8') as f:
                        f.write(json.dumps(event,ensure_ascii=False,allow_nan=False)+'\n');f.flush();os.fsync(f.fileno())
            except OSError:event['diagnostic_write_failed']=True
