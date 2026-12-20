# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared FastAPI application for local, owner-hosted and demo workspaces."""
from __future__ import annotations
import ipaddress
import json
import math
import os
import subprocess
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError
from broker import value_snapshot
from common import freshness, load_env, now, write_private, output_lock
from codex_provider import check_codex_ready
from manual_portfolio import ManualInput, edit_values, read_manual, save_manual
from manual_quotes import ManualQuotes, read_marks
from agents import Report
from holdings_cache import parse_saved_snapshot, positive_snapshot, research_file, read_snapshot_file, snapshot_digest, HoldingsCacheError
from model_runtime import ModelOutputError, ModelSettingsError
from web_access import COOKIE, SESSION_SECONDS, WebAccess

ROOT = Path(__file__).resolve().parent
load_env(ROOT / '.env')
MODE = os.getenv('APP_MODE', 'local')
if MODE not in ('local', 'public', 'web'):
    raise RuntimeError('APP_MODE must be local, public or web')
WEB = WebAccess.from_environment() if MODE == 'web' else None
if WEB and not os.environ.get('EQUITY_DATA_DIR'):
    raise RuntimeError('EQUITY_DATA_DIR must point to a dedicated private volume in web mode')
DATA = Path(os.getenv('EQUITY_DATA_DIR') or ROOT / 'data').expanduser().resolve()
DIST = ROOT.parent / 'frontend' / ('dist-public' if MODE == 'public' else 'dist')
api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
job = None
job_lock = threading.Lock()
manual_quotes = ManualQuotes(ROOT / 'config.json')
MAX_BYTES = 12_000_000
IMPORTED_HOLDINGS = 'imported_holdings.json'


def fail(message, code=400):
    raise HTTPException(code, message)


@api.exception_handler(HTTPException)
async def http_error(request, exc):
    return JSONResponse({'error': exc.detail}, status_code=exc.status_code)


@api.middleware('http')
async def boundary(request: Request, call_next):
    path = request.url.path
    private = path.startswith('/api/') and path not in ('/api/config', '/api/health')
    if private and MODE == 'public':
        return JSONResponse({'error':'공개 시연에서는 실제 자료 API를 사용할 수 없습니다.'}, status_code=403)
    if private and MODE == 'web':
        if request.headers.get('sec-fetch-site') == 'cross-site' or (
                request.method not in ('GET', 'HEAD') and request.headers.get('origin') != WEB.origin):
            return JSONResponse({'error':'같은 사이트에서 다시 요청하세요.'}, status_code=403)
        if (path != '/api/session' or request.method != 'POST') and not WEB.authenticated(request.cookies.get(COOKIE)):
            return JSONResponse({'error':'로그인이 필요합니다.'}, status_code=401, headers={'Cache-Control': 'no-store'})
    if private and MODE == 'local':
        try:
            local_client = bool(request.client and ipaddress.ip_address(request.client.host).is_loopback)
        except (ValueError, AttributeError):
            local_client = False
        if not local_client or request.url.hostname not in ('localhost', '127.0.0.1', '::1'):
            return JSONResponse({'error':'개인 API는 이 컴퓨터에서만 사용할 수 있습니다.'}, status_code=403)
        if request.headers.get('sec-fetch-site') == 'cross-site':
            return JSONResponse({'error':'외부 사이트 요청을 차단했습니다.'}, status_code=403)
        if request.method not in ('GET', 'HEAD'):
            origin = request.headers.get('origin')
            if origin != str(request.base_url).rstrip('/'):
                return JSONResponse({'error':'같은 화면에서 다시 요청하세요.'}, status_code=403)
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['X-Frame-Options'] = 'DENY'
    return response


def numeric(v):
    if isinstance(v, bool):
        raise ValueError('boolean is not a number')
    result = float(v)
    if not math.isfinite(result) or result < 0:
        raise ValueError('invalid number')
    return result


def timestamp(v):
    if not isinstance(v, str):
        raise ValueError('timestamp must be text')
    dt = datetime.fromisoformat(v.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timezone required')
    return dt.isoformat()


def snapshot(raw):
    if not isinstance(raw, dict):
        raise ValueError('snapshot must be object')
    result = {k:raw[k] for k in ('scope','stream_status','holdings_source','fallback_reason') if k in raw}
    if raw.get('account_checked_at') is not None:
        result['account_checked_at'] = timestamp(raw['account_checked_at'])
    result.update(as_of=timestamp(raw['as_of']), valuation_at=timestamp(raw.get('valuation_at', raw['as_of'])),
                  calculated_equity_value_krw=numeric(raw['calculated_equity_value_krw']), warnings=raw.get('warnings', [])[:200])
    fx = raw.get('fx')
    if isinstance(fx, dict) and (rate := fx.get('midRate', fx.get('mid_rate'))) is not None:
        result['fx'] = {'mid_rate': numeric(rate), 'observed_at': fx.get('validFrom', fx.get('observed_at')),
                        'source': fx.get('source')}
    positions = []
    for p in raw['positions']:
        if p['currency'] not in ('USD','KRW'):
            raise ValueError('currency')
        row: dict[str, object] = {k:str(p.get(k,'')) for k in ('symbol','name','market','currency','price_quality','price_source')}
        row.update(quantity=numeric(p['quantity']), price=numeric(p['price']),
                   value_krw=numeric(p.get('value_krw',p.get('val_krw'))),
                   price_at=timestamp(p['price_at']) if p.get('price_at') else None)
        row['weight_pct'] = row['value_krw']/result['calculated_equity_value_krw']*100 if result['calculated_equity_value_krw'] else 0
        positions.append(row)
    total = sum(p['value_krw'] for p in positions)
    if len(positions)>100 or len({p['symbol'] for p in positions})!=len(positions) or abs(total-result['calculated_equity_value_krw'])>max(1,total*1e-8):
        raise ValueError('position totals or symbols')
    result['positions'] = positions
    return result


def _technical_analysis_list(raw):
    """Expose symbol-keyed technical sections to clients as an array."""
    _STATUS_MAP = {'ok': 'completed', 'insufficient_data': 'failed', 'missing': 'failed'}
    _FRONTEND_STATUSES = {'completed', 'partial', 'failed'}

    def _normalise(entry):
        entry = dict(entry)
        status = entry.get('status')
        if isinstance(status, str):
            if status in _STATUS_MAP:
                entry['status'] = _STATUS_MAP[status]
            elif status not in _FRONTEND_STATUSES:
                del entry['status']
        return entry

    if isinstance(raw, dict):
        if any(isinstance(v, dict) for v in raw.values()):
            entries = []
            for symbol in sorted(raw):
                entry = raw[symbol]
                if not isinstance(entry, dict):
                    continue
                if 'symbol' not in entry:
                    entry = {'symbol': symbol, **entry}
                entries.append(_normalise(entry))
            return entries[:100]
        return [_normalise(raw)] if raw else []
    return [_normalise(entry) for entry in raw if isinstance(entry, dict)][:100]


def _missing_item_strings(raw):
    """Return main-report diagnostics as reason strings.

    v2/v3 ``build_section_status`` writes dicts of the shape
    ``{'section': ..., 'symbol'?: ..., 'reason': ...}``, but the frontend
    diagnostics / report schemas expect ``string[]`` with no ``.catch``,
    so raw dicts would fail whole-report parsing. Dicts become their
    ``reason`` string; plain strings pass through; anything else is
    dropped. Used for both the top-level and the diagnostics copies.
    """
    items = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str):
            items.append(item[:300])
        elif (isinstance(item, dict) and isinstance(item.get('reason'), str)
              and item.get('section') not in ('technical_analysis', 'price_history')):
            symbol = item.get('symbol')
            reason = f"{symbol}: {item['reason']}" if isinstance(symbol, str) and symbol else item['reason']
            items.append(reason[:300])
    return items


def report(raw):
    if not isinstance(raw, dict):
        raise ValueError('analysis_status.json is not a report')
    result = {'created_at':timestamp(raw['created_at']), 'complete':raw['complete'], 'warnings':raw.get('warnings',[])}
    if not isinstance(result['complete'], bool):
        raise ValueError('complete must be boolean')
    sources=[]
    for s in raw['sources']:
        u=urlsplit(s['url'])
        if u.scheme not in ('http','https') or not u.hostname or u.username or u.password:
            raise ValueError('unsafe source link')
        sources.append({k:s[k] for k in ('id','provider','title','content','url','kind','observed_at','retrieved_at','quality','content_scope','symbols',
                        'primary','period_start','period_end','basis','event_key','input_evidence_ids',
                        'document_date','observation_period','unit','scope') if k in s})
    ids={s['id'] for s in sources}
    if len(ids)!=len(sources) or len(sources)>3000:
        raise ValueError('source IDs')
    for key in ('portfolio','macro','synthesis'):
        stage=raw[key]
        if stage['status'] not in ('ok','failed'):
            raise ValueError('stage status')
        parsed=Report.model_validate(stage['report']).model_dump()
        for f in parsed['findings']+parsed['conflicts']:
            if not f['evidence_ids'] or any(i not in ids for i in f['evidence_ids']):
                raise ValueError('missing evidence ID')
        result[key]={'status':stage['status'],'report':parsed}
        audit = stage.get('quality_audit')
        if isinstance(audit, list) and len(audit) <= 12:
            result[key]['quality_audit'] = audit
        # v2/v3 per-stage diagnostics, passed through only when present;
        # stages without them are unaffected.
        if stage.get('section_status') in ('completed', 'partial', 'failed'):
            result[key]['section_status'] = stage['section_status']
        if isinstance(stage.get('reason'), str):
            result[key]['reason'] = stage['reason'][:1000]
        if isinstance(stage.get('missing_items'), list):
            result[key]['missing_items'] = [item for item in stage['missing_items'] if isinstance(item, str)][:100]
    if result['complete'] and any(result[k]['status']!='ok' or not result[k]['report']['findings'] for k in ('portfolio','macro','synthesis')):
        raise ValueError('inconsistent completion')
    if isinstance(raw.get('research_v2'), dict):
        from deep_research import validate_deep_result
        result['research_v2'] = validate_deep_result(raw['research_v2'], ids)
        if result['complete'] and (not result['research_v2']['companies'] or
            any(c['status']!='ok' or c.get('macro_status')!='ok' for c in result['research_v2']['companies'])):
            raise ValueError('inconsistent deep completion')
    result['sources']=sources
    for field in ('portfolio_context', 'model'):
        if isinstance(raw.get(field), dict):
            allowed = ('holdings_source','holdings_as_of','account_checked_at','fallback_reason') if field == 'portfolio_context' else ('backend','model')
            result[field] = {k: raw[field][k] for k in allowed if k in raw[field]}
    if isinstance(raw.get('run_id'), str):
        result['run_id'] = raw['run_id'][:100]
    if isinstance(raw.get('diagnostics'),dict):
        diag = {}
        for k in ('runtime','pipeline_error','model_calls','section_status'):
            if k in raw['diagnostics']:
                diag[k] = raw['diagnostics'][k]
        # v3 alignment fix: diagnostics.missing_items is written by
        # build_section_status as dicts ({section, symbol?, reason}), but
        # the frontend diagnostics schema expects string[] with no .catch,
        # so dicts would fail whole-report parsing. Normalise to reason
        # strings here, the same as the top-level missing_items below.
        if isinstance(raw['diagnostics'].get('missing_items'), list):
            diag['missing_items'] = _missing_item_strings(raw['diagnostics']['missing_items'])[:200]
        result['diagnostics'] = diag
    # v2/v3 diagnostics and technical analysis. Pass-through only: values
    # are copied as stored, never recomputed. v2 research_runtime writes
    # top-level section_status (dict of sections), partial_reasons (list of
    # strings), diagnostics.section_status / diagnostics.missing_items, and
    # technical_analysis (dict keyed by symbol, normalised above to a list).
    # research_v2.section_status / research_v2.missing_items already survive
    # via validate_deep_result, which returns a deep copy of the raw dict.
    if isinstance(raw.get('section_status'), dict):
        result['section_status'] = dict(raw['section_status'])
    if isinstance(raw.get('partial_reasons'), list):
        result['partial_reasons'] = [reason for reason in raw['partial_reasons'] if isinstance(reason, str)][:100]
    if isinstance(raw.get('missing_items'), list):
        result['missing_items'] = _missing_item_strings(raw['missing_items'])[:200]
    if isinstance(raw.get('technical_analysis'), (dict, list)):
        result['technical_analysis'] = _technical_analysis_list(raw['technical_analysis'])
    scenarios = raw.get('portfolio_scenarios')
    if isinstance(scenarios, dict) and scenarios.get('version') == 1:
        result['portfolio_scenarios'] = scenarios
    # v3: top-level price_history_status (written by research_runtime as a
    # dict keyed by symbol, values are summaries only — no price series).
    # Passed through as a shallow copy of known summary fields, capped at
    # 100 symbols. Note the frontend reportSchema does not yet declare this
    # field, so it is stripped on parse (no breakage); it is preserved here
    # for API readers and for a future frontend display.
    if isinstance(raw.get('price_history_status'), dict):
        _ph_fields = ('status', 'symbol', 'yahoo_symbol', 'data_points', 'as_of',
                      'cached', 'attempts', 'reason', 'source')
        result['price_history_status'] = {
            symbol: {k: entry[k] for k in _ph_fields if k in entry}
            for symbol, entry in list(raw['price_history_status'].items())[:100]
            if isinstance(entry, dict)}
    return result


def read_json(path):
    if path.stat().st_size>MAX_BYTES:
        raise ValueError('file too large')
    return json.loads(path.read_text(encoding='utf-8'))


def selected_report_file(directory=None):
    directory = DATA if directory is None else directory
    candidates=list((directory/'reports').glob('*.json'))
    rfile=max(candidates,key=lambda p:p.stat().st_mtime_ns) if candidates else None
    status=directory/'analysis_status.json'
    if status.exists():
        value=read_json(status)
        name=value.get('report') if isinstance(value,dict) else None
        if isinstance(name,str) and Path(name).name==name:
            candidate=directory/'reports'/Path(name).with_suffix('.json')
            # An explicit commit pointer must not fall back to another run.
            if not candidate.exists():raise ValueError('committed report missing')
            rfile=candidate
    imported=directory/'imported_report.json'
    if imported.exists() and (rfile is None or imported.stat().st_mtime>rfile.stat().st_mtime):
        rfile=imported
    return rfile


def manual_context():
    try:
        return read_manual(DATA)
    except (ValueError, OSError):
        fail('수기 포트폴리오 저장 파일을 확인하세요.', 422)


def source_directory(source, envelope):
    if source == 'manual':
        return DATA / 'manual' / (envelope['checksum'] if envelope else 'empty')
    return DATA


def selected_holdings():
    imported = DATA / IMPORTED_HOLDINGS
    explicit = os.getenv('EQUITY_RESEARCH_FILE')
    return research_file(DATA, str(imported) if MODE == 'web' and imported.is_file() else explicit)


def workspace_setup(source):
    backend = os.getenv('LLM_BACKEND', 'ollama')
    model = os.getenv('LLM_MODEL')
    toss = bool(os.getenv('TOSS_CLIENT_ID') and os.getenv('TOSS_CLIENT_SECRET'))
    holdings_mode = 'cached' if source == 'manual' else os.getenv('EQUITY_HOLDINGS_MODE', 'cached')
    return {'backend': backend, 'model': model, 'holdings_mode': holdings_mode,
            'model_configured': bool(model and (backend != 'openai' or os.getenv('OPENAI_API_KEY'))),
            'toss_configured': toss, 'imported_holdings': (DATA / IMPORTED_HOLDINGS).is_file()}


def current_workspace(source='default'):
    envelope = manual_context() if source == 'manual' else None
    directory = source_directory(source, envelope)
    sfile=directory/'latest_portfolio.json'
    marks = read_marks(directory) if envelope else None
    try:
        rfile=selected_report_file(directory)
        s=snapshot(marks['snapshot']) if marks else snapshot(read_json(sfile)) if sfile.exists() else None
        if s is None and envelope:
            s = snapshot(value_snapshot(envelope['snapshot']))
        if s and envelope:
            for position in s['positions']:
                position['price_quality'] = freshness(position['price_at'])
        r=report(read_json(rfile)) if rfile else None
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        fail('자료 형식을 확인하세요. 상태 파일 대신 reports 폴더의 보고서 JSON을 사용하세요.',422)
    times=[p.stat().st_mtime for p in (sfile,rfile) if p and p.exists()]
    if marks:
        times.append(datetime.fromisoformat(marks['refresh']['checked_at']).timestamp())
    if envelope:
        times.append(datetime.fromisoformat(envelope['snapshot']['as_of']).timestamp())
    visible_job = job if job and job.get('source', 'default') == source else None
    if visible_job and envelope and visible_job.get('revision') != envelope['checksum']:
        visible_job = None
    return dict(source=source, revision=envelope['checksum'] if envelope else None, snapshot=s,
                report=r, updated_at=datetime.fromtimestamp(max(times)).astimezone().isoformat() if times else None,
                heartbeat=now(), worker_status='web_server' if MODE == 'web' else 'local_server',
                has_token=False, job=visible_job, quote_refresh=manual_quotes.status(directory, marks) if envelope else None,
                setup=workspace_setup(source) if MODE == 'web' else None)


@api.get('/api/config')
def config(request: Request):
    if MODE == 'web':
        return {'mode': MODE, 'authenticated': WEB.authenticated(request.cookies.get(COOKIE))}
    return {'mode': MODE}


@api.post('/api/session')
async def sign_in(request: Request):
    if MODE != 'web':
        fail('웹 로그인 경로가 아닙니다.', 404)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 4096:
            fail('입력값을 확인하세요.', 413)
    try:
        body = json.loads(raw)
        password = body['password']
    except (ValueError, KeyError, TypeError):
        fail('입력값을 확인하세요.', 400)
    if not isinstance(password, str) or not WEB.accepts(password):
        fail('비밀번호를 확인하세요.', 401)
    response = JSONResponse({'ok': True})
    response.set_cookie(COOKIE, WEB.session(), max_age=SESSION_SECONDS, secure=True, httponly=True, samesite='strict')
    return response


@api.delete('/api/session')
def sign_out():
    if MODE != 'web':
        fail('웹 로그인 경로가 아닙니다.', 404)
    response = JSONResponse({'ok': True})
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite='strict')
    return response


@api.get('/api/health')
def health():
    return {'ok':True}


@api.get('/api/workspace')
def workspace(source: Literal['default','manual']='default'):
    return current_workspace(source)


@api.get('/api/portfolio/manual')
def manual_form():
    return edit_values(manual_context())


@api.put('/api/portfolio/manual')
async def update_manual(request: Request):
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 80_000:
            fail('보유 종목은 최대 100개까지 입력할 수 있습니다.', 413)
    try:
        form = ManualInput.model_validate_json(raw)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False)[0]
        field = '.'.join(map(str, error['loc']))
        fail((field + ' · ' if field else '') + error['msg'].removeprefix('Value error, '), 422)
    with job_lock:
        try:
            with output_lock(DATA/'manual'):
                saved = save_manual(DATA, form, manual_context())
        except FileExistsError as exc:
            fail(str(exc), 409)
        except ValueError:
            fail('수기 포트폴리오가 저장 중입니다. 잠시 후 다시 시도하세요.', 409)
    return edit_values(saved)


@api.post('/api/portfolio/manual/quotes', status_code=202)
def request_manual_quotes(revision: str):
    envelope = manual_context()
    if not envelope or revision != envelope['checksum']:
        fail('보유 내역을 다시 불러온 뒤 시세를 확인하세요.', 409)
    directory = source_directory('manual', envelope)
    manual_quotes.start(directory, envelope['snapshot'])
    return manual_quotes.status(directory, read_marks(directory))


@api.get('/api/report/markdown')
def detailed_markdown(source: Literal['default','manual']='default'):
    directory = source_directory(source, manual_context() if source == 'manual' else None)
    try:rfile=selected_report_file(directory)
    except (OSError,ValueError):fail('현재 보고서 저장본을 확인하세요.',409)
    if rfile is None:
        legacy=directory/'latest_report.md'
        if legacy.is_file():return FileResponse(legacy,media_type='text/markdown; charset=utf-8',filename='equity_lens_report.md')
        fail('생성된 Markdown 보고서가 없습니다.',404)
    if rfile.name=='imported_report.json':
        return JSONResponse({'error': '가져온 JSON에는 연결된 Markdown 원본이 없습니다.', 'code': 'IMPORTED_REPORT'}, status_code=409)
    target=rfile.with_suffix('.md')
    if not target.is_file():
        fail('생성된 Markdown 보고서가 없습니다.',404)
    return FileResponse(target, media_type='text/markdown; charset=utf-8', filename='equity_lens_report.md')


@api.get('/api/report/json')
def detailed_json(source: Literal['default','manual']='default'):
    directory = source_directory(source, manual_context() if source == 'manual' else None)
    try:
        path = selected_report_file(directory)
    except (OSError, ValueError):
        fail('현재 보고서 저장본을 확인하세요.', 409)
    if path is None:
        fail('저장된 보고서가 없습니다.', 404)
    return FileResponse(path, media_type='application/json', filename='equity_lens_report.json')


@api.post('/api/workspace')
async def import_workspace(request: Request):
    raw=bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw)>MAX_BYTES:
            fail('합계 12MB 이하의 JSON을 선택하세요.',413)
    try:
        packet=json.loads(raw)
        if not isinstance(packet,dict):
            raise ValueError('packet must be object')
        holding_input = packet.get('snapshot')
        holdings = None
        s = None
        if holding_input is not None:
            if isinstance(holding_input, dict) and 'snapshot' in holding_input:
                holdings, _ = parse_saved_snapshot(holding_input)
                s = snapshot(value_snapshot(holdings))
            else:
                try:
                    holdings = positive_snapshot(holding_input)
                except HoldingsCacheError:
                    # Older display snapshots may lack the FX inputs needed to revalue.
                    s = snapshot(holding_input)
                else:
                    if 'calculated_equity_value_krw' in holding_input:
                        s = snapshot(holding_input)
                    else:
                        s = snapshot(value_snapshot(holdings))
                    if not holdings['positions']:
                        holdings = None
            if holdings is not None:
                encoded = json.dumps(holdings, ensure_ascii=False, indent=2, allow_nan=False)
                if len(encoded.encode('utf-8')) > 2_000_000:
                    raise ValueError('holdings file too large')
        r=report(packet['report']) if packet.get('report') is not None else None
        if s is None and r is None:
            raise ValueError()
    except (ValueError,KeyError,TypeError,AttributeError):
        fail('포트폴리오 또는 보고서 형식이 맞지 않습니다. analysis_status.json은 보고서가 아닙니다.',422)
    with job_lock:
        if job and job['status']=='running':
            fail('분석 완료 후 가져오세요.',409)
        if s is not None:
            write_private(DATA/'latest_portfolio.json',s)
            if MODE == 'web':
                if holdings is not None:
                    write_private(DATA / IMPORTED_HOLDINGS, encoded)
                else:
                    (DATA / IMPORTED_HOLDINGS).unlink(missing_ok=True)
        if r is not None:
            write_private(DATA/'imported_report.json',r)
    return {'ok': True, 'analyzable': holdings is not None} if MODE == 'web' else {'ok': True}


def run_job(current):
    try:
        run_env = {**os.environ, 'EQUITY_RUN_ID': current['id']}
        mode = current['mode']
        timeout = int(os.getenv('EQUITY_JOB_TIMEOUT', '7200'))
        if not 120 <= timeout <= 21600:
            raise ValueError('invalid job timeout')
        directory = DATA
        cmd = [sys.executable, str(ROOT/'app.py'), mode]
        if current.get('source') == 'manual':
            directory = DATA / 'manual' / current['revision']
            cmd += ['--holdings', str(directory/'holdings.json')]
        elif MODE == 'web' and mode == 'cached':
            cmd += ['--holdings', str(selected_holdings())]
        try:
            result = subprocess.run(cmd + ['--output', str(directory)],
                                    cwd=ROOT, env=run_env, timeout=timeout)
        except subprocess.TimeoutExpired:
            result = None
        status = read_json(directory/'analysis_status.json')
        name = status.get('report')
        if not isinstance(name, str) or Path(name).name != name:
            raise ValueError('no report created')
        state = report(read_json(directory/'reports'/Path(name).with_suffix('.json')))
        if state.get('run_id') != current['id']:
            raise ValueError('report belongs to a previous run')
        if result is None or result.returncode:
            current['technical_error'] = '기술적 분석을 끝내지 못했습니다. 터미널을 확인하세요.'
        current['status'] = 'complete' if state['complete'] else 'partial'
    except Exception as exc:
        current.update(status='failed', error='새 보고서 생성 실패 (' + type(exc).__name__ + '). 터미널과 진단 결과를 확인하세요.')
    finally:
        current['updated_at'] = now()


@api.post('/api/jobs', status_code=202)
def analyze(source: Literal['default','manual']='default', revision: str | None=None):
    global job
    with job_lock:
        if job and job['status'] == 'running':
            fail('이미 분석 중입니다.', 409)
        envelope = manual_context() if source == 'manual' else None
        if source == 'manual' and not envelope:
            fail('먼저 보유 종목을 입력하고 저장하세요.', 409)
        if envelope and revision is not None and revision != envelope['checksum']:
            fail('포트폴리오가 변경됐습니다. 새로고침 후 분석하세요.', 409)
        default_holdings = 'cached' if MODE == 'web' else 'live'
        mode = 'cached' if envelope else os.getenv('EQUITY_HOLDINGS_MODE', default_holdings)
        if mode not in ('live', 'cached'):
            fail('EQUITY_HOLDINGS_MODE는 live 또는 cached여야 합니다.', 409)
        required = ['LLM_MODEL'] + (['TOSS_CLIENT_ID', 'TOSS_CLIENT_SECRET'] if mode == 'live' else [])
        if not all(os.getenv(k) for k in required):
            fail('해당 모드의 인증정보와 LLM_MODEL을 설정하세요. cached 모드에는 토스 인증이 필요 없습니다.', 409)
        backend = os.getenv('LLM_BACKEND', 'ollama')
        if backend == 'openai' and not os.getenv('OPENAI_API_KEY'):
            fail('backend/.env의 OPENAI_API_KEY를 설정하고 서버를 다시 시작하세요.', 409)
        if backend == 'codex':
            try:
                check_codex_ready()
            except (ModelSettingsError, ModelOutputError) as exc:
                fail(str(exc), 409)
        if envelope:
            directory = source_directory(source, envelope)
            marks = read_marks(directory)
            if marks:
                rated = marks['snapshot']
                envelope = {**envelope, 'snapshot': rated, 'checksum': snapshot_digest(rated)}
            write_private(directory/'holdings.json', envelope)
        elif mode == 'cached':
            try:
                read_snapshot_file(selected_holdings())
            except HoldingsCacheError:
                fail('데이터 연결에서 수량·가격과 환율이 포함된 저장 포트폴리오를 가져오세요.', 409)
        saved_revision = directory.name if envelope else None
        job = dict(id=uuid.uuid4().hex, mode=mode, source=source, revision=saved_revision,
                   status='running', created_at=now(), updated_at=now(), error=None)
        threading.Thread(target=run_job, args=(job,), daemon=True).start()
        return job


@api.get('/{path:path}')
def ui(path:str):
    if path in ('','demo','dashboard','connect','project','portfolio/manual'):
        target=DIST/'index.html'
    elif path=='favicon.svg' or path.startswith('assets/'):
        target=(DIST/path).resolve()
        if not target.is_relative_to(DIST.resolve()):
            fail('Not found',404)
    else:
        fail('Not found',404)
    if not target.is_file():
        fail('화면 빌드가 없습니다. frontend에서 pnpm build를 실행하세요.',404)
    return FileResponse(target)


if __name__=='__main__':
    import uvicorn
    uvicorn.run(api,host='127.0.0.1',port=8000,proxy_headers=False)
