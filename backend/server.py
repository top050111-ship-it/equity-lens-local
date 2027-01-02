# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Local-only FastAPI bridge. Public mode exposes synthetic UI, never account files."""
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
from broker import value_snapshot, verified_market_quote, verified_market_fx
from common import load_env, now, write_private, output_lock
from codex_provider import check_codex_ready
from manual_portfolio import ManualInput, edit_values, read_manual, save_manual
from agents import Report
from holdings_cache import research_file, read_snapshot_file, HoldingsCacheError
from model_runtime import ModelOutputError, ModelSettingsError

ROOT = Path(__file__).resolve().parent
load_env(ROOT / '.env')
MODE = os.getenv('APP_MODE', 'local')
if MODE not in ('local', 'public'):
    raise RuntimeError('APP_MODE must be local or public')
DATA = Path(os.getenv('EQUITY_DATA_DIR') or ROOT / 'data').expanduser().resolve()
DIST = ROOT.parent / 'frontend' / ('dist-public' if MODE == 'public' else 'dist')
api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
job = None
job_lock = threading.Lock()
MAX_BYTES = 12_000_000


def fail(message, code=400):
    raise HTTPException(code, message)


@api.exception_handler(HTTPException)
async def http_error(request, exc):
    return JSONResponse({'error': exc.detail}, status_code=exc.status_code)


@api.middleware('http')
async def boundary(request: Request, call_next):
    path = request.url.path
    private = path.startswith('/api/') and path not in ('/api/config', '/api/health')
    if private:
        if MODE != 'local':
            return JSONResponse({'error':'공개 시연에서는 실제 자료 API를 사용할 수 없습니다.'}, status_code=403)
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


class ImportRejected(ValueError):
    """A well-formed import the local model cannot represent.

    The message is shown to the user as the 422 reason, unlike the
    generic format error for malformed files, so it must say what
    cannot be imported, why, and what to do instead.
    """


# Keep in sync with the same warning in frontend/src/lib/data.ts,
# which converts value snapshots before they reach this server.
VALUE_SNAPSHOT_WARNING = (
    '원화 평가액만 있는 스냅샷을 로컬 형식으로 변환했습니다. 수량 1과 가격은 실제 보유 수량·주당 가격이 '
    '아니라 종목별 원화 평가액을 보존하기 위한 자리표시자입니다(USD 종목의 가격 자리표시자도 원화 평가액입니다). '
    '실제 수량·가격이 필요하면 수기 입력으로 다시 입력하세요.')
WEIGHT_SNAPSHOT_REJECTION = (
    '비중만 있는 호스팅 스냅샷은 로컬 포트폴리오로 가져올 수 없습니다. 로컬 모델은 종목별 원화 평가액'
    '(또는 수량·가격과 총액)이 필요해 비중만으로는 평가액을 만들 수 없습니다. 호스팅에서 수량·가격 또는 '
    '원화 평가액 방식으로 다시 입력해 만든 보고서·내보내기를 가져오거나, 로컬 수기 입력에 직접 입력하세요.')


def snapshot(raw, *, imported=False):
    if not isinstance(raw, dict):
        raise ValueError('snapshot must be object')
    raw_positions = raw.get('positions')
    if not isinstance(raw_positions, list) or any(not isinstance(p, dict) for p in raw_positions):
        raise ValueError('positions must be a list of objects')
    if raw.get('as_of') is None:
        raise ValueError('as_of required')
    result = {k:raw[k] for k in ('scope','stream_status','holdings_source','fallback_reason') if k in raw}
    if raw.get('valuation_status') in ('recent_market_quotes', 'reference_only'):
        result['valuation_status'] = raw['valuation_status']
    if raw.get('fx_refresh_status') in ('quote', 'completed_close', 'failed'):
        result['fx_refresh_status'] = raw['fx_refresh_status']
    fx = raw.get('fx')
    if isinstance(fx, dict) and fx.get('midRate') is not None:
        result['fx'] = {'midRate': numeric(fx['midRate']),
                        'validFrom': timestamp(fx['validFrom']) if fx.get('validFrom') else None,
                        'validUntil': timestamp(fx['validUntil']) if fx.get('validUntil') else None,
                        'source': str(fx.get('source') or '')}
    if raw.get('account_checked_at') is not None:
        result['account_checked_at'] = timestamp(raw['account_checked_at'])
    warnings = raw.get('warnings') if isinstance(raw.get('warnings'), list) else []
    warnings = [warning for warning in warnings if isinstance(warning, str)]
    result.update(as_of=timestamp(raw['as_of']),
                  valuation_at=timestamp(raw.get('valuation_at') or raw['as_of']))
    positions = []
    converted_from_value = False
    for p in raw_positions:
        if p.get('currency') not in ('USD','KRW'):
            raise ValueError('currency')
        row: dict[str, object] = {k:str(p.get(k,'')) for k in ('symbol','name','market','currency','price_quality','price_source')}
        if p.get('price_refresh_status') in ('quote', 'completed_close', 'failed'):
            row['price_refresh_status'] = p['price_refresh_status']
        if not row['name']:
            row['name'] = row['symbol']
        value = p.get('value_krw', p.get('val_krw'))
        if p.get('quantity') is not None and p.get('price') is not None:
            quantity, price = numeric(p['quantity']), numeric(p['price'])
            if value is None:
                raise ValueError('value_krw required with quantity/price')
        elif value is not None:
            # Hosted value-basis snapshot: only the KRW valuation is
            # known, quantity and per-share price cannot be derived
            # from it. The local model requires both, so store a
            # placeholder (quantity 1, price = the KRW value) that
            # preserves each position's value and weight, and say so
            # in warnings instead of silently inventing holdings.
            quantity, price = 1, numeric(value)
            row['price_quality'] = '수량·가격 미확인'
            row['price_source'] = '원화 평가액 변환'
            converted_from_value = True
        elif raw.get('basis') == 'weight' or p.get('weight_pct') is not None:
            # Hosted weight-basis snapshot: no KRW amount exists to
            # convert, and inventing a total would fabricate values.
            raise ImportRejected(WEIGHT_SNAPSHOT_REJECTION)
        else:
            raise ImportRejected(
                '종목에 수량·가격도 원화 평가액도 없어 로컬 포트폴리오로 가져올 수 없습니다. '
                '수량·가격 또는 원화 평가액이 있는 파일을 선택하거나, 로컬 수기 입력에 직접 입력하세요.')
        row.update(quantity=quantity, price=price, value_krw=numeric(value),
                   price_at=timestamp(p['price_at']) if p.get('price_at') else None)
        positions.append(row)
    total = sum(p['value_krw'] for p in positions)
    declared = raw.get('calculated_equity_value_krw')
    if declared is None and not positions:
        raise ValueError('calculated_equity_value_krw required')
    # A value-basis snapshot declares its total; if it is absent the
    # position values themselves are the total. A weight-basis
    # snapshot declares None and is rejected above, never totalled.
    result['calculated_equity_value_krw'] = numeric(declared) if declared is not None else total
    for row in positions:
        row['weight_pct'] = row['value_krw']/result['calculated_equity_value_krw']*100 if result['calculated_equity_value_krw'] else 0
    if len(positions)>100 or len({p['symbol'] for p in positions})!=len(positions) or abs(total-result['calculated_equity_value_krw'])>max(1,total*1e-8):
        raise ValueError('position totals or symbols')
    if converted_from_value and VALUE_SNAPSHOT_WARNING not in warnings:
        warnings.append(VALUE_SNAPSHOT_WARNING)
    if result.get('valuation_status') == 'recent_market_quotes':
        fx_valid = not any(p['currency'] == 'USD' for p in positions) or verified_market_fx(
            result.get('fx'), result.get('fx_refresh_status'))
        if (imported or converted_from_value or not positions or not fx_valid
                or not all(p.get('price_quality') == '최근 관측' and verified_market_quote(p) for p in positions)):
            result['valuation_status'] = 'reference_only'
            warnings.append('저장·가져온 평가금액의 현재 시세 또는 환율을 모두 검증할 수 없어 참고치로 표시합니다.')
    result['warnings'] = list(dict.fromkeys(warnings))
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
        elif isinstance(item, dict) and isinstance(item.get('reason'), str):
            symbol = item.get('symbol')
            reason = f"{symbol}: {item['reason']}" if isinstance(symbol, str) and symbol else item['reason']
            items.append(reason[:300])
    return items


def _missing_item_details(raw, raw_diag):
    """Return display-indexed structured companions and any blocking item.

    A coverage row cannot exempt an unrelated legacy string, even if
    their normalised text (or 300-character prefix) is identical.
    """
    details = []
    from diagnostics import resolved_gap_reason

    def _item_scope(item):
        if not isinstance(item, dict):
            return None
        if item.get('scope') in ('portfolio', 'macro'):
            return item['scope']
        return 'macro' if item.get('section') in ('collection_macro', 'macro') else None
    incoming = raw.get('missing_items_detail')
    if incoming is not None and not isinstance(incoming, list):
        raise ValueError('invalid missing item details')
    incoming = incoming or []
    by_slot = {}
    blocking = False
    for item in incoming:
        if not isinstance(item, dict) or not isinstance(item.get('reason'), str):
            raise ValueError('invalid missing item detail')
        if item.get('section') != 'coverage' and item['reason'] \
                and not resolved_gap_reason(item['reason'], raw,
                                            scope=_item_scope(item)):
            blocking = True
        field, index = item.get('field'), item.get('index')
        if field in ('report', 'diagnostics') and type(index) is int and 0 <= index < 200:
            by_slot.setdefault((field, index), []).append(item)

    for field, group in (('report', raw.get('missing_items')),
                         ('diagnostics', raw_diag.get('missing_items'))):
        index = 0
        if group is not None and not isinstance(group, list):
            raise ValueError('invalid missing items')
        for item in group or []:
            labels = _missing_item_strings([item])
            if not labels:
                raise ValueError('invalid missing item')
            label = labels[0]
            detail = item if isinstance(item, dict) else None
            if detail is None:
                # Only a companion at this exact field/index may explain
                # a string. Full input equality is required, not a prefix.
                matches = by_slot.get((field, index), [])
                if (matches and item == label and all(
                        _missing_item_strings([entry]) == [item]
                        and entry.get('section') == 'coverage' for entry in matches)):
                    detail = matches[0]
                elif item and not resolved_gap_reason(item, raw):
                    blocking = True
            elif detail.get('section') != 'coverage' and detail.get('reason') \
                    and not resolved_gap_reason(str(detail['reason']), raw,
                                                scope=_item_scope(detail)):
                blocking = True

            if detail is not None and detail.get('section') != 'coverage' \
                    and resolved_gap_reason(str(detail.get('reason', '')), raw,
                                            scope=_item_scope(detail)):
                detail = None  # re-judged resolved; not a missing item
            if detail is not None and index < 200:
                row = {'reason': detail['reason'][:10000], 'field': field, 'index': index}
                for key in ('section', 'symbol', 'scope', 'provider'):
                    if isinstance(detail.get(key), str):
                        row[key] = detail[key][:300]
                details.append(row)
            index += 1
    return details, blocking


def _price_history_status(raw):
    """Accept stored maps and client-normalised arrays without losing fields."""
    if raw is None:
        return None
    if not isinstance(raw, (dict, list)) or (
            isinstance(raw, list) and any(not isinstance(row, dict) for row in raw)):
        raise ValueError('invalid price history status')
    fields = ('status', 'symbol', 'yahoo_symbol', 'data_points', 'as_of',
              'cached', 'attempts', 'reason', 'source',
              'partial_session_excluded', 'complete_through',
              'currency', 'price_basis', 'cache_age_seconds',
              'cache_fetched_at', 'warnings')
    entries = (raw.items() if isinstance(raw, dict) else
               ((entry.get('symbol'), entry) for entry in raw if isinstance(entry, dict)))
    result = {}
    for symbol, entry in entries:
        if not isinstance(symbol, str) or not symbol or not isinstance(entry, dict):
            raise ValueError('invalid price history entry')
        if symbol in result or (entry.get('symbol') and entry['symbol'] != symbol):
            raise ValueError('duplicate or inconsistent price history symbol')
        if len(result) >= 100:
            raise ValueError('price history status limit')
        if entry.get('status') not in ('ok', 'missing'):
            raise ValueError('invalid price history status')
        age = entry.get('cache_age_seconds')
        if age is not None and (type(age) not in (int, float) or
                                not 0 <= age <= 1e12):
            raise ValueError('invalid price history cache age')
        for field in ('yahoo_symbol', 'as_of', 'currency', 'reason', 'source',
                      'partial_session_excluded', 'complete_through', 'price_basis',
                      'cache_fetched_at'):
            if entry.get(field) is not None and not isinstance(entry[field], str):
                raise ValueError('invalid price history text field')
        for field in ('data_points', 'attempts'):
            if field in entry and (type(entry[field]) is not int or entry[field] < 0):
                raise ValueError('invalid price history count')
        if 'cached' in entry and type(entry['cached']) is not bool:
            raise ValueError('invalid price history cache flag')
        if 'warnings' in entry and (not isinstance(entry['warnings'], list)
                or any(not isinstance(w, str) for w in entry['warnings'])):
            raise ValueError('invalid price history warnings')
        result[symbol] = {**{k: entry[k] for k in fields if k in entry}, 'symbol': symbol}
    return result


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
                        'document_date','observation_period','unit','scope','substitute_for',
                        'completed_close','fresh','session_date','fallback_reason','valuation_reference') if k in s})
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
    from diagnostics import macro_link_complete
    _raw_companies = (raw.get('research_v2') or {}).get('companies') \
        if isinstance(raw.get('research_v2'), dict) else None
    _links_finished = bool(_raw_companies) and all(
        isinstance(c, dict) and macro_link_complete(c) for c in _raw_companies)
    if result['complete'] and any(
            result[k]['status']!='ok' or not result[k]['report']['findings']
            for k in ('portfolio','macro')):
        raise ValueError('inconsistent completion')
    # A synthesis aggregate with no findings is consistent with
    # complete only when every link stage finished attempted-empty.
    if result['complete'] and not _links_finished and (
            result['synthesis']['status']!='ok'
            or not result['synthesis']['report']['findings']):
        raise ValueError('inconsistent completion')
    if isinstance(raw.get('research_v2'), dict):
        from deep_research import validate_deep_result
        result['research_v2'] = validate_deep_result(raw['research_v2'], ids)
        if result['complete'] and (not result['research_v2']['companies'] or
            any(c['status']!='ok' or not macro_link_complete(c)
                for c in result['research_v2']['companies'])):
            raise ValueError('inconsistent deep completion')
    result['sources']=sources
    for field in ('portfolio_context', 'model'):
        if isinstance(raw.get(field), dict):
            allowed = ('holdings_source','holdings_as_of','account_checked_at','fallback_reason') if field == 'portfolio_context' else ('backend','model','response_models','model_name_confirmed')
            result[field] = {k: raw[field][k] for k in allowed if k in raw[field]}
    if isinstance(raw.get('run_id'), str):
        result['run_id'] = raw['run_id'][:100]
    if isinstance(raw.get('diagnostics'),dict):
        diag = {}
        for k in ('runtime','pipeline_error','model_calls','section_status','usage','budget'):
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
    if isinstance(raw.get('preliminary'), bool):
        result['preliminary'] = raw['preliminary']
    # Older saved reports may claim complete alongside partial reasons or
    # as a preliminary save; never pass that contradiction to clients.
    # Partial reasons that re-judge as informational / offset /
    # attempted-empty are filtered in the re-judgement below.
    if result.get('preliminary'):
        result['complete'] = False
    for field in ('usage', 'budget'):
        if isinstance(raw.get(field), dict):
            result[field] = {k: v for k, v in raw[field].items()
                             if isinstance(k, str) and isinstance(v, (str, int, float, bool, list, dict, type(None)))}
    if isinstance(raw.get('missing_items'), list):
        result['missing_items'] = _missing_item_strings(raw['missing_items'])[:200]
    if isinstance(raw.get('technical_analysis'), (dict, list)):
        result['technical_analysis'] = _technical_analysis_list(raw['technical_analysis'])
    from portfolio_scenarios import rolling_scenario
    scenarios = rolling_scenario(raw.get('portfolio_scenarios'))
    if scenarios is not None:
        result['portfolio_scenarios'] = scenarios
    # Preserve diagnostics both when reading a generated file and when
    # importing a report already normalised by the browser's Zod schema.
    price_status = _price_history_status(raw.get('price_history_status'))
    if price_status is not None:
        result['price_history_status'] = price_status

    # Older reports may have only a top-level collection verdict or
    # warnings. Use the same fail-closed merged collection computation as
    # the Markdown renderer instead of silently dropping that verdict.
    from diagnostics import (collection_status_for_result, resolved_gap_reason,
                             _valid_collection_status)
    raw_diag = raw.get('diagnostics') if isinstance(raw.get('diagnostics'), dict) else {}
    candidates = (raw.get('collection_status'),
                  result.get('research_v2', {}).get('collection_status'),
                  raw_diag.get('collection_status'))
    for candidate in candidates:
        if candidate is not None and (not _valid_collection_status(candidate)
                                      or len(candidate['entries']) > 1000):
            raise ValueError('invalid collection status')
    collection = collection_status_for_result(raw)
    for candidate in candidates:
        if isinstance(candidate, dict) and candidate.get('status') in ('partial', 'failed') \
                and collection['status'] == 'completed':
            gap_entries = [e for e in candidate['entries']
                           if e.get('status') != 'success']
            if not gap_entries or not all(
                    resolved_gap_reason(str(e.get('warning') or e.get('reason')), raw,
                                        scope=e.get('scope') if e.get('scope') in ('portfolio','macro') else None)
                    for e in gap_entries):
                # A malformed/older verdict with no retained gap entry
                # (or a gap that still blocks) must not silently
                # become complete or conflict with the UI.  A verdict
                # whose gaps all re-judge as informational/offset
                # resolves retroactively.
                raise ValueError('inconsistent collection status')
    if len(collection['entries']) > 1000:
        raise ValueError('collection status limit')
    result['collection_status'] = collection
    # A stored complete=True must not survive contradictory section,
    # missing-item or technical state (older or hand-edited reports):
    # normalise to partial instead of passing the contradiction on.
    # Coverage-topic gaps alone stay a checklist, as in
    # research_runtime.record_section_status.
    deep = result.get('research_v2') if isinstance(result.get('research_v2'), dict) else {}
    _companies = deep.get('companies') or []
    def _section_resolved(key, entry):
        if not isinstance(entry, dict):
            return False
        if entry.get('status') == 'completed':
            return True
        if key in ('collection_portfolio', 'collection_macro', 'collection'):
            warnings = entry.get('warnings') or []
            key_scope = key.removeprefix('collection_') \
                if key != 'collection' else None
            return collection['status'] == 'completed' and bool(
                warnings or entry.get('reason')) and all(
                resolved_gap_reason(str(w), raw, scope=key_scope)
                for w in warnings) and (
                not entry.get('reason')
                or resolved_gap_reason(str(entry['reason']), raw,
                                       scope=key_scope))
        if key == 'synthesis':
            return bool(_companies) and all(
                macro_link_complete(c) for c in _companies)
        if key == 'macro':
            reason = str(entry.get('reason') or '')
            return result['macro']['status'] == 'ok' \
                and collection['status'] == 'completed' \
                and reason.startswith('거시 수집이 부분 완료: ') \
                and resolved_gap_reason(
                    reason.removeprefix('거시 수집이 부분 완료: '), raw,
                    scope='macro')
        if key == 'companies':
            reason = str(entry.get('reason') or '')
            return bool(_companies) and all(
                c.get('status') == 'ok' for c in _companies) \
                and collection['status'] == 'completed' \
                and reason.startswith('기업 자료 수집이 부분 완료: ') \
                and resolved_gap_reason(
                    reason.removeprefix('기업 자료 수집이 부분 완료: '), raw,
                    scope='portfolio')
        return False
    def _sections_incomplete(sections):
        if sections is None:
            return False
        return not isinstance(sections, dict) or any(
            not _section_resolved(key, entry)
            for key, entry in sections.items())
    def _normalise_sections(sections):
        if not isinstance(sections, dict):
            return sections
        normalised = {}
        for key, entry in sections.items():
            if isinstance(entry, dict) and entry.get('status') != 'completed' \
                    and _section_resolved(key, entry):
                entry = {**entry, 'status': 'completed'}
                entry.pop('reason', None)
            normalised[key] = entry
        return normalised
    details, missing_blocking = _missing_item_details(raw, raw_diag)

    def _deep_missing_incomplete(items):
        return isinstance(items, list) and any(
            (isinstance(item, str) and bool(item)
             and not resolved_gap_reason(item, raw))
            or (isinstance(item, dict) and item.get('section') != 'coverage'
                and bool(item.get('reason'))
                and not resolved_gap_reason(str(item['reason']), raw))
            for item in items)
    # Filter re-judged-resolved reasons/items from the output and
    # normalise section verdicts that rested only on them.
    if isinstance(result.get('partial_reasons'), list):
        result['partial_reasons'] = [
            reason for reason in result['partial_reasons']
            if not resolved_gap_reason(reason, raw)]
    _diag = result.get('diagnostics')
    for field, container in (('report', result), ('diagnostics', _diag)):
        if not isinstance(container, dict) or not isinstance(container.get('missing_items'), list):
            continue
        retained = [(index, item) for index, item in enumerate(container['missing_items'])
                    if not resolved_gap_reason(item, raw)]
        container['missing_items'] = [item for _, item in retained]
        positions = {old: new for new, (old, _) in enumerate(retained)}
        # Keep each typed row bound to its displayed string after a resolved
        # reason is removed from a saved report.
        details = [entry if entry['field'] != field else {**entry, 'index': positions[entry['index']]}
                   for entry in details if entry['field'] != field or entry['index'] in positions]
    if details:
        result['missing_items_detail'] = details
    if isinstance(_diag, dict):
        if isinstance(_diag.get('section_status'), dict):
            _diag['section_status'] = _normalise_sections(_diag['section_status'])
    if isinstance(result.get('section_status'), dict):
        result['section_status'] = _normalise_sections(result['section_status'])
    if isinstance(deep.get('section_status'), dict):
        deep['section_status'] = _normalise_sections(deep['section_status'])
    if isinstance(deep.get('missing_items'), list):
        deep['missing_items'] = [
            item for item in deep['missing_items']
            if isinstance(item, dict) and item.get('section') == 'coverage'
            or not (isinstance(item, dict)
                    and resolved_gap_reason(str(item.get('reason', '')), raw))
            and not (isinstance(item, str)
                     and resolved_gap_reason(item, raw))]
    from diagnostics import checklist_items as _checklist_items
    result['checklist_items'] = _checklist_items(raw)
    for _key, _section in (('portfolio', 'companies'), ('macro', 'macro'),
                           ('synthesis', 'synthesis')):
        if result[_key].get('section_status') not in (None, 'completed') \
                and _section_resolved(_section, {
                    'status': result[_key].get('section_status'),
                    'reason': result[_key].get('reason')}):
            result[_key]['section_status'] = 'completed'
            result[_key].pop('reason', None)

    if (result.get('preliminary') or result.get('partial_reasons')
            or collection['status'] != 'completed'
            or _sections_incomplete(raw.get('section_status'))
            or _sections_incomplete(deep.get('section_status'))
            or _sections_incomplete(raw_diag.get('section_status'))
            or bool(raw_diag.get('pipeline_error'))
            or missing_blocking
            or _deep_missing_incomplete(deep.get('missing_items'))
            or any(result[key].get('section_status') not in (None, 'completed')
                   and not _section_resolved(
                       {'portfolio': 'companies'}.get(key, key),
                       {'status': result[key].get('section_status'),
                        'reason': result[key].get('reason')})
                   for key in ('portfolio', 'macro', 'synthesis'))
            or any(isinstance(entry, dict)
                   and entry.get('status') not in (None, 'completed')
                   for entry in result.get('technical_analysis', []))
            or any(entry.get('status') not in (None, 'ok')
                   for entry in (price_status or {}).values())):
        result['complete'] = False
    elif not result['complete']:
        # Saved-report re-judgement through the one shared gate
        # (diagnostics.rejudged_complete): every stage re-verified,
        # technical analysis present, and the stored gap record
        # still on file.  Lost warnings never promote.
        from diagnostics import rejudged_complete
        if rejudged_complete(raw, collection,
                             [1] if missing_blocking else [],
                             result.get('partial_reasons') or []):
            result['complete'] = True
    result['report_status'] = 'complete' if result['complete'] else 'partial'
    # Reject non-finite imported/stored values before a file write or
    # JSONResponse can raise outside the local endpoint's error guard.
    json.dumps(result, allow_nan=False)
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


def current_workspace(source='default'):
    envelope = manual_context() if source == 'manual' else None
    directory = source_directory(source, envelope)
    sfile=directory/'latest_portfolio.json'
    try:
        rfile=selected_report_file(directory)
        s=snapshot(read_json(sfile)) if sfile.exists() else None
        if s is None and envelope:
            s = snapshot(value_snapshot(envelope['snapshot']))
        r=report(read_json(rfile)) if rfile else None
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        fail('자료 형식을 확인하세요. 상태 파일 대신 reports 폴더의 보고서 JSON을 사용하세요.',422)
    times=[p.stat().st_mtime for p in (sfile,rfile) if p and p.exists()]
    if envelope:
        times.append(datetime.fromisoformat(envelope['snapshot']['as_of']).timestamp())
    visible_job = job if job and job.get('source', 'default') == source else None
    if visible_job and envelope and visible_job.get('revision') != envelope['checksum']:
        visible_job = None
    return dict(source=source, revision=envelope['checksum'] if envelope else None, snapshot=s,
                report=r, updated_at=datetime.fromtimestamp(max(times)).astimezone().isoformat() if times else None,
                heartbeat=now(), worker_status='local_server', has_token=False, job=visible_job)


@api.get('/api/config')
def config():
    return {'mode':MODE}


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
        fail('가져온 JSON에는 연결된 Markdown 파일이 없습니다. 원래 실행의 reports 폴더에서 확인하세요.',409)
    target=rfile.with_suffix('.md')
    if not target.is_file():
        fail('생성된 Markdown 보고서가 없습니다.',404)
    return FileResponse(target, media_type='text/markdown; charset=utf-8', filename='equity_lens_report.md')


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
        s=snapshot(packet['snapshot'], imported=True) if packet.get('snapshot') is not None else None
        r=report(packet['report']) if packet.get('report') is not None else None
        if s is None and r is None:
            raise ValueError()
    except ImportRejected as exc:
        # A representable-format problem (e.g. weight-only snapshot):
        # the specific reason and alternative reach the user instead
        # of the generic format error below.
        fail(str(exc),422)
    except (ValueError,KeyError,TypeError,AttributeError):
        fail('포트폴리오 또는 보고서 형식이 맞지 않습니다. analysis_status.json은 보고서가 아닙니다.',422)
    with job_lock:
        if job and job['status']=='running':
            fail('분석 완료 후 가져오세요.',409)
        if s is not None:
            write_private(DATA/'latest_portfolio.json',s)
        if r is not None:
            write_private(DATA/'imported_report.json',r)
    # Conversion warnings (e.g. value snapshot placeholders) are
    # returned so the import UI can show them at import time; they
    # are also stored in the snapshot's own warnings.
    return {'ok':True,'warnings':s['warnings'] if s is not None else []}


def run_job(current):
    try:
        run_env = {**os.environ, 'EQUITY_RUN_ID': current['id']}
        mode = current['mode']
        timeout = int(os.getenv('EQUITY_JOB_TIMEOUT', '14400'))
        if not 120 <= timeout <= 21600:
            raise ValueError('invalid job timeout')
        directory = DATA
        cmd = [sys.executable, str(ROOT/'app.py'), mode]
        if current.get('source') == 'manual':
            directory = DATA / 'manual' / current['revision']
            cmd += ['--holdings', str(directory/'holdings.json')]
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
        # Live (real-account) holdings only when explicitly configured;
        # an unset/empty EQUITY_HOLDINGS_MODE defaults to cached.
        mode = 'cached' if envelope else (os.getenv('EQUITY_HOLDINGS_MODE') or 'cached')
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
            write_private(source_directory(source, envelope)/'holdings.json', envelope)
        elif mode == 'cached':
            try:
                read_snapshot_file(research_file(DATA, os.getenv('EQUITY_RESEARCH_FILE')))
            except HoldingsCacheError:
                fail('cached 모드에서 사용할 고정 보관본 또는 정상 캐시를 준비하세요.', 409)
        job = dict(id=uuid.uuid4().hex, mode=mode, source=source, revision=envelope['checksum'] if envelope else None,
                   status='running', created_at=now(), updated_at=now(), error=None)
        threading.Thread(target=run_job, args=(job,), daemon=True).start()
        return job


@api.get('/{path:path}')
def ui(path:str):
    if path in ('','dashboard','connect','project','portfolio/manual'):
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
