# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
from __future__ import annotations
import argparse
import copy
import json
import os
import sys
import time
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from importlib import import_module
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common import now, write_private, load_env, load_config, output_lock, evidence, decimal
from broker import LiveQuotes, value_snapshot
from codex_provider import check_codex_ready
from holdings_cache import CachedToss, HoldingsCacheError
from collectors import portfolio_bundle, macro_bundle
from agents import (Model, Report, Finding, Conflict, run_agents, validate_references,
                    EvidenceReview, ReviewDecision, EvidenceQuote)
from model_runtime import ModelOutputError, ModelSettingsError

_research_runtime = import_module('research_runtime')
ResearchPortfolio = _research_runtime.ResearchPortfolio
collect_research = _research_runtime.collect_research


def md(value):
    return str(value).replace('<', '&lt;').replace('>', '&gt;').replace('|', '\\|').replace('\n', ' ').replace('[', '\\[').replace(']', '\\]')


def render_snapshot(snapshot, demo=False):
    lines = ['# ' + ('[가상 샘플] ' if demo else '') + '포트폴리오 현황', '',
             '보유 내역 기준: ' + snapshot['as_of'],
             '평가 계산 시각: ' + snapshot['valuation_at'], '', snapshot['scope'], '',
             '주식 평가액 참고치: ' + f"{decimal(snapshot['calculated_equity_value_krw']):,.0f}" + ' KRW',
             '환율: USD/KRW 매매기준율 적용. 수수료·세금·현금 제외.',
             '실시간 연결 상태: ' + snapshot.get('stream_status', 'WebSocket 미사용; REST 조회'), '',
             '| 종목 | 수량 | 가격 | 통화 | 주식 내 비중 | 시세 시각 | 상태 |',
             '|---|---:|---:|---|---:|---|---|']
    for p in snapshot['positions']:
        lines.append('| ' + ' | '.join(map(md, [p['symbol'], p['quantity'], p['price'], p['currency'],
                     f"{p['weight_pct']:.2f}%", p.get('price_at') or '미확인', p['price_quality']])) + ' |')
    lines += ['', *('- ' + md(w) for w in snapshot['warnings'])]
    return '\n'.join(lines) + '\n'


def render_report(result, snapshot, demo=False):
    from research_render import portfolio_scenario_summary, technical_summary
    if result.get('research_v2') and not demo:
        from research_render import render_deep_report
        return render_deep_report(result, snapshot)
    from research_render import partial_summary_lines, usage_summary_lines
    lines = ['# ' + ('[가상 데이터 · AI 미호출] ' if demo else '') + '주식 리서치 보고서', '',
             '작성: ' + result['created_at'],
             '포트폴리오 기준: ' + snapshot['as_of'], '',
             '**실제 투자 판단에 사용하는 보고서가 아닌 기능 시연입니다.**' if demo else
             '**자동 생성 초안입니다. 원문 구절 대조·의미 검토를 거쳤어도 주장의 사실성을 보장하지 않습니다.**', '',
             *partial_summary_lines(result),
             '주식 내 비중 기준이며 현금·채권·옵션을 포함한 전체 자산 배분이 아닙니다.', '',
             *usage_summary_lines(result),
             '| 종목 | 주식 내 비중 | 시세 상태 |', '|---|---:|---|']
    for p in snapshot['positions']:
        lines.append(f"| {md(p['symbol'])} | {p['weight_pct']:.2f}% | {md(p['price_quality'])} |")
    if snapshot.get('holdings_source') in ('cached', 'research'):
        lines += ['', '**저장된 과거 보유 수량으로 분석한 가정 포트폴리오입니다. 현재 토스 잔고가 아닙니다.**',
                  '계좌 확인 시각: ' + md(snapshot.get('account_checked_at') or '계좌 조회 생략 · 저장 자료 연구 모드')]
    if result['warnings']:
        lines += ['', '## 수집 범위와 누락', '', *('- ' + md(w) for w in result['warnings'])]
    labels = {'synthesis': '최종 종합 분석', 'portfolio': '에이전트 1 · 기업/포트폴리오', 'macro': '에이전트 2 · 독립 거시 분석'}
    kinds = {'fact': '자료에 기록된 사실', 'inference': '해석', 'scenario': '조건부 시나리오'}
    for key in ('synthesis', 'portfolio', 'macro'):
        stage = result[key]
        report = stage['report']
        lines += ['', '## ' + labels[key], '', '**상태: ' + stage['status'] + '**', '', md(report['summary'])]
        if key == 'synthesis' and result.get('portfolio_scenarios'):
            lines += ['', *portfolio_scenario_summary(result, heading='###')]
        for f in report['findings']:
            lines += ['', '### ' + md(f['subject']), '',
                      f"{kinds[f['kind']]} · 분석 신뢰도(모델 평가) {f['confidence']} · 출처 {', '.join(f['evidence_ids'])}", '',
                      md(f['claim']), '', '- 반대 설명: ' + md(f['counterpoint']),
                      '- 재검토 조건: ' + md(f['revisit_when'])]
        if report['conflicts']:
            lines += ['', '### 분석 간 충돌', '']
            for c in report['conflicts']:
                lines += ['- **' + md(c['issue']) + '**: ' + md(c['assessment']),
                          '  기업: ' + md(c['portfolio_view']) + ' / 거시: ' + md(c['macro_view']),
                          '  출처: ' + ', '.join(c['evidence_ids'])]
        if report['watchlist']:
            lines += ['', '### 다음 확인 사항', '', *('- ' + md(x) for x in report['watchlist'])]
        if report['limitations']:
            lines += ['', '### 한계', '', *('- ' + md(x) for x in report['limitations'])]
    lines += ['', *technical_summary(result), '## 근거 목록', '']
    for s in result['sources']:
        url = s['url'].replace(' ', '%20').replace('(', '%28').replace(')', '%29')
        lines += [f"- **{s['id']}** [{md(s['title'])}]({url}) — {md(s['provider'])}",
                  '  자료 시각: ' + md(s.get('observed_at') or '미확인') +
                  ' / 수집: ' + md(s['retrieved_at']) + ' / ' + md(s.get('content_scope', s['kind']))]
    return '\n'.join(lines) + '\n'


def save_report(result, snapshot, output, demo=False, *, existing_path=None):
    if existing_path is None:
        stamp_str = datetime.now(ZoneInfo('Asia/Seoul')).strftime('%Y%m%d_%H%M%S_%f')
        filename = ('DEMO_' if demo else '') + stamp_str
    else:
        filename = existing_path.stem
    result['run_id'] = os.getenv('EQUITY_RUN_ID', '')
    result['portfolio_context'] = {
        'holdings_source': snapshot.get('holdings_source', 'demo' if demo else 'live'),
        'holdings_as_of': snapshot['as_of'],
        'account_checked_at': snapshot.get('account_checked_at'),
        'fallback_reason': snapshot.get('fallback_reason')}
    preliminary = bool(result.get('preliminary'))
    state=None
    if result.get('research_v2'):
        from research_render import update_changes
        from portfolio_review import attach_portfolio_review
        attach_portfolio_review(result, snapshot)
        # Compute the change list for rendering, but only a final save
        # advances the comparison baseline. A preliminary (pre-technical)
        # save that crashes must not consume the baseline.
        state=update_changes(result, output, persist=False)
    # Render and serialize before making any report/baseline visible.
    text = render_report(result, snapshot, demo)
    json_text=json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)
    write_private(output / 'reports' / (filename + '.md'), text)
    write_private(output / 'reports' / (filename + '.json'), json_text)
    write_private(output / 'latest_report.md', text)
    if state and not preliminary:write_private(output/'research_previous.json',state)
    # Readers use this pointer to select a matching JSON/Markdown pair.
    # A preliminary save is labelled as such, never as a final result.
    write_private(output / 'analysis_status.json',
                  {'status': 'preliminary' if preliminary else 'ok' if result['complete'] else 'partial',
                   'at': result['created_at'], 'report': filename + '.md'})
    if not preliminary:
        # Disk retention (reports/diagnostics/caches) runs after a
        # final save; a pruning failure must never fail the save.
        try:
            from retention import prune_data_dir
            prune_data_dir(output)
        except Exception as exc:
            print('보존 정책 적용 실패:', type(exc).__name__, flush=True)
    return output / 'reports' / (filename + '.md')


def analyze_cycle(model, snapshot, config, output):
    print('뉴스 수집 · 분석 · 근거 검토를 실행합니다.', flush=True)
    path = None

    def publish_base_report(result):
        nonlocal path
        path = save_report(result, snapshot, output)
        print('중간 보고서 저장(최종본 아님) · 기술적 분석 진행 중', flush=True)

    result = collect_research(model, snapshot, config, on_base_report=publish_base_report)
    path = save_report(result, snapshot, output, existing_path=path)
    print('보고서 저장 완료:', 'complete' if result['complete'] else 'partial', flush=True)
    return path


class DemoModel:
    def analyze(self, role, payload):
        ids = [s['id'] for s in payload['sources']]
        content = {
            'portfolio': ('가상의 사업 호재를 검토하되 주식 내 비중 집중을 우선 확인합니다.',
                          '기업 분석 예시', '가상 미국 종목의 수주 증가 가정이 이익으로 이어지는지 확인해야 합니다.'),
            'macro': ('가상의 금리 상승 환경에서 할인율과 자금 조달 비용의 영향을 검토합니다.',
                      '거시 분석 예시', '금리 상승을 가정하면 장기 성장 기대에 의존하는 기업의 가치평가에 부담이 될 수 있습니다.'),
            'synthesis': ('사업 호재와 금리 부담이 동시에 존재할 수 있습니다. 현금흐름 개선 여부를 먼저 확인합니다.',
                          '종합 판단 예시', '[DEMO-US] 가상 수주 증가 → 가상 금리 상승 → 이익 기대와 할인율 부담의 상충: 단기 가치평가 부담과 중기 현금흐름 개선 가능성을 함께 확인합니다.')}
        summary, subject, claim = content[role]
        report = Report(summary=summary, findings=[Finding(subject=subject, claim=claim,
                        kind='scenario', evidence_ids=ids[:2], confidence='low',
                        counterpoint='가상 조건이므로 실제 기업과 시장에 적용할 수 없습니다.',
                        revisit_when='실제 공시와 금리 관측치를 확보한 뒤 재평가합니다.')],
                        conflicts=[Conflict(issue='기업 호재와 거시 부담', portfolio_view='가상 수주 호재',
                                  macro_view='가상 금리 상승', assessment='미해결; 이익·현금흐름 자료 필요',
                                  evidence_ids=ids[:2])] if role == 'synthesis' else [],
                        watchlist=['실제 데이터와 분석 모델 연결 후 검증'],
                        limitations=['가상 자료와 미리 작성한 출력입니다. AI 분석을 실행하지 않았습니다.'])
        return validate_references(report, payload['sources'])


    def review(self, role, payload):
        # Fixed demonstration fixtures only. This is NOT semantic AI validation.
        if any(s.get('provider') != '가상 자료' for s in payload['sources']):
            raise ValueError('데모 검토기는 가상 자료에만 사용할 수 있습니다.')
        sources = {s['id']: s for s in payload['sources']}
        return EvidenceReview(decisions=[ReviewDecision(
            item_id=item['item_id'], supported=True,
            portfolio_linked=(role == 'synthesis'), duplicate_of='',
            reason='고정 가상 시연 판정이며 실제 의미 검증을 실행하지 않았습니다.',
            quotes=[EvidenceQuote(evidence_id=eid, field='title', quote=sources[eid]['title'])
                    for eid in item['evidence_ids']]) for item in payload['items']])


def demo(output):
    snapshot = value_snapshot({'as_of': now(), 'scope': '가상 샘플: 주식만, 현금 제외',
        'positions': [dict(symbol='DEMO-US', name='가상 미국 기업', market='NASDAQ', currency='USD',
                           quantity='10', average_price='90', price='100', price_at=now(), price_source='가상'),
                      dict(symbol='000000', name='가상 한국 기업', market='KOSPI', currency='KRW',
                           quantity='20', average_price='9000', price='10000', price_at=now(), price_source='가상')],
        'fx': {'midRate': '1400', 'validFrom': now(), 'validUntil': '2099-01-01T00:00:00+00:00'},
        'broker_equity_value_krw': '1600000'})
    a = evidence('가상 자료', '가상 기업 수주 증가 가정', 'https://example.com/demo-company',
                 '실제 뉴스가 아닌 기능 시연용 가정', now())
    b = evidence('가상 자료', '가상 금리 상승 가정', 'https://example.com/demo-macro',
                 '실제 경제지표가 아닌 기능 시연용 가정', now())
    snapshot['holdings_source'] = 'demo'
    result = run_agents(DemoModel(), snapshot, {'sources': [a], 'warnings': []}, {'sources': [b], 'warnings': []})
    write_private(output / 'latest_portfolio.json', snapshot)
    write_private(output / 'latest_portfolio.md', render_snapshot(snapshot, True))
    print(save_report(result, snapshot, output, demo=True))


def live(config, output, watch, stream, *, snapshot_only=False,
         simulate_empty=False, import_holdings=None, source_mode='live',
         holdings=None, skip_price_refresh=False, freeze_holdings=False, replace_frozen=False):
    if watch and not snapshot_only:
        from budget_guard import load_budget_settings, require_watch_caps
        require_watch_caps(os.getenv('LLM_BACKEND', 'ollama'), load_budget_settings(config))
    if not snapshot_only and os.getenv('LLM_BACKEND') == 'codex':
        check_codex_ready()
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    if source_mode == 'cached':
        if stream:
            raise ValueError('cached 모드에는 --stream을 사용하지 않습니다.')
        broker = ResearchPortfolio(output, config, path=holdings, refresh=not skip_price_refresh)
    else:
        broker = CachedToss(output / 'last_nonempty_portfolio.json', simulate_empty=simulate_empty)
        if import_holdings:
            broker.import_snapshot(import_holdings)
    snapshot = broker.snapshot()
    if freeze_holdings:
        if snapshot.get('holdings_source') != 'live':
            raise HoldingsCacheError('고정 보관은 실제 보유 종목 조회 성공 후 실행하세요. 과거 백업은 cached --holdings로 사용할 수 있습니다.')
        freeze = getattr(broker, 'freeze', None)
        if not callable(freeze):
            raise HoldingsCacheError('현재 보유 조회 방식은 고정 보관을 지원하지 않습니다.')
        print('이관 전 고정 보관:', freeze(replace=replace_frozen), flush=True)
    valued = value_snapshot(snapshot)
    write_private(output / 'latest_portfolio.json', valued)
    write_private(output / 'latest_portfolio.md', render_snapshot(valued))
    if snapshot_only:
        positions = snapshot.get('positions')
        position_count = len(positions) if isinstance(positions, list) else 0
        print('보유 내역 확인 완료:', position_count, '종목 · 자료:', snapshot.get('holdings_source'), flush=True)
        print('보유 수량 기준:', snapshot['as_of'], flush=True)
        return
    model = Model()
    model.diagnostic_path=output/'diagnostics'/('model_calls_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'.jsonl')
    quotes = None
    if stream:
        candidate = LiveQuotes(broker)
        try:
            candidate.update_targets(snapshot)
            candidate.start()
            quotes = candidate
        except ImportError:
            warnings = snapshot.get('snapshot_warnings')
            if not isinstance(warnings, list):
                warnings = []
                snapshot['snapshot_warnings'] = warnings
            warnings.append('WebSocket 의존성 없음; REST 갱신으로 계속합니다.')
    next_holdings, next_report = time.monotonic() + config['holdings_refresh_seconds'], 0
    future = None
    try:
        if not watch:
            print('보고서:',analyze_cycle(model,valued,config,output),flush=True)
            return
        with ThreadPoolExecutor(max_workers=1) as pool:
            while True:
                current = time.monotonic()
                if current >= next_holdings:
                    try:
                        snapshot = broker.snapshot()
                        if quotes:
                            quotes.update_targets(snapshot)
                        write_private(output / 'collection_status.json', {
                            'status': 'ok' if snapshot.get('holdings_source') == 'live' else 'historical', 'at': now()})
                    except Exception as exc:
                        snapshot = copy.deepcopy(snapshot)
                        snapshot['refresh_error'] = type(exc).__name__
                        write_private(output / 'collection_status.json', {'status': 'failed', 'at': now(), 'error': type(exc).__name__})
                    next_holdings = time.monotonic() + config['holdings_refresh_seconds']
                valued = value_snapshot(quotes.overlay(snapshot) if quotes else snapshot)
                if snapshot.get('refresh_error'):
                    valued['warnings'].append('조회 갱신 실패; 새 분석 보류. 저장 포트폴리오 연구는 cached 모드로 실행할 수 있습니다.')
                write_private(output / 'latest_portfolio.json', valued)
                write_private(output / 'latest_portfolio.md', render_snapshot(valued))
                if future and future.done():
                    try:
                        print('보고서:', future.result(), flush=True)
                    except Exception as exc:
                        write_private(output / 'analysis_status.json', {'status': 'failed', 'at': now(), 'error': type(exc).__name__})
                    future = None
                    next_report=time.monotonic()+config['report_interval_seconds']
                if current >= next_report and future is None and not snapshot.get('refresh_error'):
                    future = pool.submit(analyze_cycle, model, copy.deepcopy(valued), config, output)
                    next_report = time.monotonic() + config['report_interval_seconds']
                if not watch:
                    if future:
                        print('보고서:', future.result(), flush=True)
                    break
                time.sleep(2 if quotes else min(10, config['holdings_refresh_seconds']))
    finally:
        if quotes:
            quotes.stop.set()


def main():
    parser = argparse.ArgumentParser(description='네 에이전트 투자 리서치: demo 또는 live')
    parser.add_argument('mode', choices=['demo', 'live', 'cached', 'selftest'])
    parser.add_argument('--watch', action='store_true', help='프로세스가 실행되는 동안 반복')
    parser.add_argument('--stream', action='store_true', help='토스 WebSocket 시세 수신')
    parser.add_argument('--snapshot-only', action='store_true', help='실제 계좌 조회와 캐시 저장만 실행; AI 미호출')
    parser.add_argument('--simulate-empty-holdings', action='store_true', help='실제 조회 후 빈 계좌처럼 캐시 분석 경로 테스트')
    parser.add_argument('--import-holdings', default=None, help='명시적으로 선택한 과거 latest_portfolio.json을 현재 계좌 캐시로 등록')
    parser.add_argument('--holdings', help='cached 모드의 원본 포트폴리오 또는 캐시 JSON')
    parser.add_argument('--skip-price-refresh', action='store_true', help='cached 모드의 공개 시세 갱신 생략')
    parser.add_argument('--freeze-holdings', action='store_true', help='이관 전 전체 포트폴리오를 덮어쓰기 없는 별도 파일로 보관')
    parser.add_argument('--replace-frozen', action='store_true', help='고정 보관본을 의도적으로 갱신')
    parser.add_argument('--config', default=str(ROOT / 'config.json'))
    parser.add_argument('--output', default=None)
    args = parser.parse_args()
    os.umask(0o077)
    load_env(ROOT / '.env')
    if args.mode == 'selftest':
        raise SystemExit(subprocess.call([sys.executable, str(ROOT / 'doctor.py'), '--tests'], cwd=ROOT))
    if args.replace_frozen and not args.freeze_holdings:
        parser.error('--replace-frozen에는 --freeze-holdings가 필요합니다.')
    if args.mode != 'live' and (args.import_holdings or args.freeze_holdings or args.simulate_empty_holdings):
        parser.error('계좌 가져오기/고정/빈 계좌 재현 옵션은 live 모드에서 사용하세요.')
    if args.mode != 'cached' and (args.holdings or args.skip_price_refresh):
        parser.error('--holdings와 --skip-price-refresh는 cached 모드에서 사용하세요.')
    output = Path(args.output or (ROOT / 'demo-output' if args.mode == 'demo' else
                  os.getenv('EQUITY_DATA_DIR') or ROOT / 'data')).expanduser().resolve()
    if args.mode == 'demo':
        demo(output)
        return
    config = load_config(args.config)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    
    with output_lock(output):
        live(config, output, args.watch, args.stream, snapshot_only=args.snapshot_only,
             simulate_empty=args.simulate_empty_holdings, import_holdings=args.import_holdings,
             source_mode=args.mode, holdings=args.holdings or os.getenv('EQUITY_RESEARCH_FILE'), skip_price_refresh=args.skip_price_refresh,
             freeze_holdings=args.freeze_holdings, replace_frozen=args.replace_frozen)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('종료했습니다.')
    except Exception as exc:
        if isinstance(exc, (HoldingsCacheError, ModelSettingsError, ModelOutputError)):
            print('실행 실패:', str(exc), file=sys.stderr)
        else:
            print('실행 실패:', type(exc).__name__, '설정·인증서·허용 IP·모델 연결을 확인하세요.', file=sys.stderr)
        sys.exit(1)
