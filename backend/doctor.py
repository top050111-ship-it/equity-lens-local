# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offline installation checks and regression tests. Never print .env contents."""
import argparse
import ast
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tests', action='store_true')
    parser.add_argument('--model',action='store_true',help='별도로 실제 모델 연결·JSON 형식 확인 (LLM 호출 발생)')
    parser.add_argument('--output',default=str(ROOT/'diagnostics'))
    args = parser.parse_args()
    failures = []
    # Every local runtime module (hosted/ has its own requirements and
    # test suite; it is not part of the local installation check).
    required = ['app.py', 'agents.py', 'broker.py', 'budget_guard.py',
                'codex_provider.py', 'collectors.py', 'common.py',
                'compare_models.py', 'deep_research.py', 'diagnostics.py',
                'evidence_grounding.py', 'financials.py', 'holdings_cache.py',
                'manual_portfolio.py', 'market_sessions.py', 'model_runtime.py',
                'model_usage.py', 'official_sources.py', 'portfolio_scenarios.py',
                'portfolio_review.py',
                'price_history.py', 'price_history_sources.py',
                'remaining_fixes.py', 'repair_saved_links.py', 'research_cross_review.py', 'research_render.py',
                'research_runtime.py', 'research_tools.py', 'retention.py',
                'server.py', 'site_worker.py', 'technical_analysis.py',
                'config.json']
    for name in required:
        path = ROOT / name
        try:
            text = path.read_text(encoding='utf-8')
            if name.endswith('.py'):
                ast.parse(text, filename=name)
            else:
                from common import load_config
                load_config(path)
            print('OK', name)
        except Exception as exc:
            failures.append(name)
            print('FAIL', name, type(exc).__name__)
    # Runtime dependencies only, mirroring requirements.txt. httpx/httpx2
    # are test-only (requirements-dev.txt) and yfinance is not imported
    # anywhere, so neither is required for a local installation.
    dependencies = ('pydantic', 'fastapi', 'websockets', 'certifi',
                    'uvicorn', 'defusedxml', 'tzdata')
    for module in dependencies:
        if importlib.util.find_spec(module) is None:
            print('MISSING', module)
            failures.append(module)
        else:
            print('OK dependency', module)
    if importlib.util.find_spec('pydantic'):
        import pydantic
        version=tuple(int(v) for v in pydantic.__version__.split('.')[:2])
        if not (2,8)<=version<(3,0):
            failures.append('pydantic version');print('FAIL Pydantic v2.8 이상, v3 미만 필요')
    if (ROOT / '.env').exists():
        try:
            from common import load_env
            load_env(ROOT / '.env')
            print('OK .env syntax (values hidden)')
        except Exception as exc:
            failures.append('.env')
            print('FAIL .env syntax', type(exc).__name__)
    else:
        print('INFO .env 없음: offline/selftest 가능; live/cached AI 실행에는 별도 설정 필요')
    print(f'INFO doctor 점검 {len(required)}개 파일, 의존성 {len(dependencies)}개')
    print('INFO 토스/API/AI 연결은 검사하지 않았습니다. 회귀 테스트는 고정 대역을 사용합니다.')
    if failures:
        print('파일명/의존성을 확인하세요. python -m pip install -r requirements.txt -r requirements-dev.txt')
        return 1
    if args.tests:
        sys.stdout.flush()
        code=subprocess.call([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-v'], cwd=ROOT)
        if code:return code
    if args.model:
        from diagnostics import probe_model
        return probe_model(args.output)
    return 0


if __name__ == '__main__':
    sys.exit(main())
