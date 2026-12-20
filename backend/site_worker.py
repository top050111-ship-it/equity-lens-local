# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One broker token owner. Read-only collection and queued research for Equity Lens."""
from __future__ import annotations
import copy
import fcntl
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
from common import load_env, load_config, output_lock, now, request, write_private
from broker import LiveQuotes, value_snapshot
from holdings_cache import CachedToss, HoldingsCacheError
from research_runtime import ResearchPortfolio, collect_research
from agents import Model, run_agents
from collectors import portfolio_bundle, macro_bundle
from app import save_report, render_snapshot

ROOT = Path(__file__).resolve().parent


def collect_analysis(model, snapshot, config, output):
    result = collect_research(model, snapshot, config)
    save_report(result, snapshot, output)
    return result


STATE_NAME = 'site_worker_state.json'


def load_last_report_at(output):
    """Epoch of the last periodic analysis start, or None.

    Persisted across restarts so a worker bounce (deploy, crash,
    reboot) does not immediately re-run a full — potentially paid —
    analysis. A missing/corrupt state file is treated as "never ran",
    which schedules the first periodic run one interval out rather
    than at startup; site-requested jobs still run at once.
    """
    try:
        state = json.loads((Path(output) / STATE_NAME).read_text(encoding='utf-8'))
        value = state.get('last_report_at') if isinstance(state, dict) else None
        return float(value) if isinstance(value, (int, float)) and value > 0 else None
    except (OSError, ValueError, TypeError):
        return None


def record_report_start(output, at_epoch):
    write_private(Path(output) / STATE_NAME, {'last_report_at': float(at_epoch)})


def initial_next_report(output, interval_seconds, *, now_epoch=None, monotonic=None):
    """Monotonic deadline for the first periodic run after startup."""
    now_epoch = time.time() if now_epoch is None else now_epoch
    monotonic = time.monotonic() if monotonic is None else monotonic
    last = load_last_report_at(output)
    if last is None:
        return monotonic + interval_seconds
    remaining = last + interval_seconds - now_epoch
    # A future last_report_at (clock skew, restored state file) must
    # not postpone the periodic run beyond one interval.
    remaining = min(remaining, interval_seconds)
    # Overdue by more than an interval (long downtime): still wait a
    # short grace period instead of firing during startup, then run.
    return monotonic + max(remaining, min(60.0, interval_seconds)) \
        if remaining <= 0 else monotonic + remaining


def site_packet(snapshot):
    # Deliberately omit cost basis, broker metadata, FX raw responses and identifiers.
    return {**{k: snapshot[k] for k in ('as_of', 'valuation_at', 'calculated_equity_value_krw', 'warnings')},
            'scope': snapshot.get('scope', ''),
            'stream_status': snapshot.get('stream_status', 'REST 조회'),
            'positions': [{k: p.get(k) for k in ('symbol', 'name', 'market', 'currency', 'quantity',
                           'price', 'price_at', 'price_quality', 'price_source', 'value_krw')}
                          for p in snapshot['positions']]}


def run(config):
    # The worker loop is unattended repetition: same budget gate as --watch.
    from budget_guard import load_budget_settings, require_watch_caps
    require_watch_caps(os.getenv('LLM_BACKEND', 'ollama'), load_budget_settings(config))
    parsed = urlsplit(os.environ.get('EQUITY_LENS_URL', ''))
    token = os.environ.get('EQUITY_LENS_TOKEN', '')
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
        raise ValueError('EQUITY_LENS_URL에는 HTTPS 사이트 기본 주소가 필요합니다.')
    if not token.startswith('el_') or len(token) != 67:
        raise ValueError('사이트 데이터 연결 화면에서 발급한 토큰이 필요합니다.')
    endpoint = parsed.geturl().rstrip('/') + '/api/ingest'
    output = Path(os.getenv('EQUITY_DATA_DIR') or ROOT / 'data').expanduser().resolve()
    output.mkdir(parents=True, mode=0o700, exist_ok=True)
    # Live (real-account) holdings only when explicitly configured;
    # an unset/empty EQUITY_HOLDINGS_MODE defaults to cached.
    mode = os.getenv('EQUITY_HOLDINGS_MODE') or 'cached'
    if mode == 'cached':
        broker = ResearchPortfolio(output, config, path=os.getenv('EQUITY_RESEARCH_FILE'))
    elif mode == 'live':
        broker = CachedToss(output / 'last_nonempty_portfolio.json')
    else:
        raise ValueError('EQUITY_HOLDINGS_MODE must be live or cached')
    snapshot = broker.snapshot()
    model = Model()
    model.diagnostic_path=output/'diagnostics'/'worker_model_calls.jsonl'
    quotes = None
    if mode == 'live' and os.getenv('EQUITY_STREAM', 'true').lower() == 'true':
        candidate = LiveQuotes(broker)
        try:
            candidate.update_targets(snapshot)
            candidate.start()
            quotes = candidate
        except ImportError:
            snapshot.setdefault('snapshot_warnings', []).append('WebSocket 의존성 없음; REST로 계속합니다.')
    future, job_id = None, None
    next_holdings = time.monotonic() + config['holdings_refresh_seconds']
    # Restart must not immediately re-run a full analysis: the first
    # periodic run is scheduled from the persisted last start.
    next_report = initial_next_report(output, config['report_interval_seconds'])
    pending: dict[str, object] = {}
    failures = 0
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            while True:
                current = time.monotonic()
                if current >= next_holdings:
                    try:
                        snapshot = broker.snapshot()
                        if quotes:
                            quotes.update_targets(snapshot)
                    except Exception as exc:
                        snapshot['refresh_error'] = type(exc).__name__
                        print('보유 수량 갱신 실패:', type(exc).__name__, flush=True)
                    next_holdings = time.monotonic() + config['holdings_refresh_seconds']
                valued = value_snapshot(quotes.overlay(snapshot) if quotes else snapshot)
                if snapshot.get('refresh_error'):
                    valued['warnings'].append('보유 수량 갱신 실패; 이전 기준 자료입니다. 새 분석을 보류합니다.')
                write_private(output / 'latest_portfolio.json', valued)
                write_private(output / 'latest_portfolio.md', render_snapshot(valued))
                if future and future.done():
                    try:
                        report = future.result()
                        pending = {'report': report}
                        if job_id:
                            pending['job_id'] = job_id
                            pending['job_status'] = 'complete' if report['complete'] else 'partial'
                    except Exception as exc:
                        print('분석 실패:', type(exc).__name__, flush=True)
                        pending = {'job_id': job_id, 'job_status': 'failed'} if job_id else {}
                    future, job_id = None, None
                    next_report=time.monotonic()+config['report_interval_seconds']
                state = 'analyzing' if future else 'failed' if snapshot.get('refresh_error') else 'idle'
                # A single request exchanges a fresh snapshot, completion and next job.
                try:
                    response = request(endpoint, timeout=20, headers={'Authorization': 'Bearer ' + token},
                                       body={'snapshot': site_packet(valued), 'worker_status': state, **pending})
                    if not isinstance(response, dict) or not response.get('ok'):
                        raise ValueError('site response')
                    pending = {}
                    failures = 0
                    requested_job = (response.get('job') or {}).get('id')
                    if not future and not snapshot.get('refresh_error') and (requested_job or current >= next_report):
                        job_id = requested_job
                        future = pool.submit(collect_analysis, model, copy.deepcopy(valued), config, output)
                        record_report_start(output, time.time())
                        next_report = time.monotonic() + config['report_interval_seconds']
                        print('분석 시작:', '사이트 요청' if job_id else '정기 분석', flush=True)
                except Exception as exc:
                    failures += 1
                    print('사이트 전송 실패:', type(exc).__name__, '접근 설정과 연결 토큰을 확인하세요.', flush=True)
                time.sleep(min(60, 10 * max(1, min(failures, 6))))
    finally:
        if quotes:
            quotes.stop.set()


def main():
    os.umask(0o077)
    load_env(ROOT / '.env')
    config = load_config(ROOT/'config.json')
    output=Path(os.getenv('EQUITY_DATA_DIR') or ROOT/'data').expanduser().resolve()
    with output_lock(output):
        run(config)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('수집기를 종료했습니다.')
    except Exception as exc:
        print('수집기 시작 실패:', str(exc) if isinstance(exc, HoldingsCacheError) else type(exc).__name__, file=sys.stderr)
        sys.exit(1)
