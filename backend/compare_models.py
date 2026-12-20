"""Compare the two production paths against a frozen evidence bundle."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
from pathlib import Path

from agents import Model
from broker import analysis_positions, value_snapshot
from common import load_config, load_env, now, output_lock, write_private
from deep_research import run_deep_research
from holdings_cache import research_snapshot
from model_runtime import runtime_info
from model_usage import usage_summary
from research_render import render_deep_report
from research_tools import evaluate_report

ROOT = Path(__file__).resolve().parent
DEFAULT_BUNDLE = ROOT.parent/'examples'/'rklb_pilot.json'
RUBRIC = {
    'facts':'사실의 주체·수치·부호를 원자료와 대조한다. 기업과 ETF를 구분한다.',
    'citations':'각 핵심 주장 전체를 연결한 원문 구절이 뒷받침하는지 확인한다.',
    'periods':'단일분기·누적·연간·시점, 전년·전분기 비교 기준이 맞는지 확인한다.',
    'causality':'관측과 조건부 경로를 구분하고 대안 설명과 재검토 조건을 검증한다.',
    'readability':'표와 해석을 나누고 사업·촉매의 의미를 반복 없이 읽을 수 있는지 확인한다.',
}


def digest(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(',',':'),
                                    allow_nan=False).encode()).hexdigest()


def prepare(holdings, output, config_path):
    from collectors import portfolio_bundle, macro_bundle
    if output.exists():
        raise ValueError('새 번들 파일 이름을 지정하세요. 기존 비교 자료를 보존합니다.')
    snapshot = value_snapshot(research_snapshot(holdings))
    config = load_config(config_path)
    company,macro = portfolio_bundle(snapshot,config),macro_bundle(config)
    # No broker lookup. The saved bundle can be replayed without account amounts.
    snapshot = dict(as_of=snapshot['as_of'],positions=analysis_positions(snapshot),warnings=[])
    bundle = dict(version=1,as_of=now(),snapshot=snapshot,portfolio=company,macro=macro)
    write_private(output,bundle)


def select(bundle, symbols):
    if bundle.get('version')!=1:
        raise ValueError('지원하지 않는 비교 입력 형식입니다.')
    data = copy.deepcopy(bundle)
    snapshot = data['snapshot']
    snapshot['positions'] = [p for p in analysis_positions(snapshot) if p['symbol'] in symbols]
    if len(snapshot['positions'])!=len(symbols):
        raise ValueError('선택한 종목과 고정 자료의 보유 내역이 일치하지 않습니다.')
    company = data['portfolio']
    company['dossiers'] = {s:company['dossiers'][s] for s in symbols}
    ids = {i for d in company['dossiers'].values() for i in d.get('source_ids',[])}
    company['sources'] = [s for s in company['sources'] if s['id'] in ids or set(symbols).intersection(s.get('symbols',[]))]
    # Both models see the same issuer/macro source selection, full-portfolio weights
    # and timestamp. Synthesis consumes each model's own previously accepted findings.
    company['research_settings'] = {**company.get('research_settings',{}),'profile':'shared','analysis_as_of':data['as_of']}
    return data


def quality_measures(result):
    """Observable diagnostics. Only side-by-side source reading can grade meaning."""
    review = evaluate_report(result)
    deep = result['research_v2']
    by_id = {s['id']:s for s in result['sources']}
    audits = list(result['macro'].get('quality_audit',[]))
    paragraphs = []
    for c in deep['companies']:
        audits.extend(c.get('quality_audit',[]))
        audits.extend(c.get('macro_audit',[]))
        paragraphs.extend(i['interpretation'] for i in c['insights'])
        paragraphs.extend(f['claim'].partition('\n전달 경로: ')[-1] for f in c['macro_links'])
    paragraphs.extend(f['claim'].partition('\n조건부 해석: ')[-1] for f in result['macro']['report']['findings'])
    quotes = [q for a in audits if a['accepted'] for q in a.get('quotes',[])]
    rejects = [a.get('reason','') for a in audits if not a['accepted']]
    review['observations'] = dict(
        numeric_or_subject_flags=sum(bool(re.search(r'수치|주체|ETF|계정',r)) for r in rejects),
        matched_quotes=sum(q['quote'] in str(by_id.get(q['evidence_id'],{}).get(q['field'],''))
                           and bool(q['quote']) for q in quotes), checked_quotes=len(quotes),
        period_or_direction_flags=sum(bool(re.search(r'기간|단일분기|누적|증감|방향',r)) for r in rejects),
        causal_flags=sum(bool(re.search(r'인과|전달 경로|반대 설명',r)) for r in rejects),
        paragraphs=len(paragraphs), duplicate_paragraphs=len(paragraphs)-len(set(paragraphs)),
        longest_paragraph_characters=max((len(p) for p in paragraphs),default=None),
        established_business_topics={c['symbol']:[i['topic'] for i in c['insights']
            if i['topic'] in ('business','catalyst','fund_structure')] for c in deep['companies']})
    return review


def trial(data, backend, name, output):
    model = Model(backend=backend,model=name)
    model.comparison_mode = True
    model.diagnostic_path = output/'calls.jsonl'
    write_private(output/'started.json',dict(at=now(),model=name,backend=backend))
    result = run_deep_research(model, data['snapshot'], data['portfolio'], data['macro'])
    result['model'] = dict(backend=backend,model=name)
    result['research_v2']['model_calls'] = model.telemetry
    outcome = dict(model=name,complete=result['complete'],quality=quality_measures(result),
                   usage=usage_summary(model.telemetry,backend),
                   issuer_inputs={c['symbol']:c['analyzed_source_ids'] for c in result['research_v2']['companies']},
                   macro_inputs=result['research_v2']['macro_analyzed_source_ids'])
    write_private(output/'report.json',result)
    write_private(output/'report.md',render_deep_report(result,data['snapshot']))
    write_private(output/'result.json',outcome)
    return outcome


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def score_review(review):
    scores = {}
    for key in ('ollama','openai'):
        entries = review[key]
        if set(entries)!=set(RUBRIC):
            return None
        if any(type(v.get('score')) is not int or v['score'] not in (0,1,2) or
               not str(v.get('evidence_note') or '').strip() for v in entries.values()):
            return None
        scores[key] = {k:v['score'] for k,v in entries.items()}
    return scores


def assesses_improvement(results, review, signature):
    if review.get('signature') != signature or set(results)!= {'ollama','openai'}:
        return False
    a,b = results['ollama'],results['openai']
    if (a.get('interrupted') or b.get('interrupted') or not b.get('complete') or not a.get('usage',{}).get('output_tokens') or
        not b.get('usage',{}).get('output_tokens') or b['usage']['provider_cost_usd'] is None or
        b['quality']['structural_errors'] or a['issuer_inputs']!=b['issuer_inputs'] or a['macro_inputs']!=b['macro_inputs']):
        return False
    scores = score_review(review)
    return bool(scores and all(scores['openai'][k]>=scores['ollama'][k] for k in ('facts','citations','periods','causality'))
                and sum(scores['openai'].values()) > sum(scores['ollama'].values()))


def compare(bundle, symbols, output, providers, api_model):
    data = select(bundle,symbols)
    names = {'ollama':'qwen3:4b','openai':api_model}
    defaults={'OLLAMA_NUM_CTX':'16384','OLLAMA_NUM_PREDICT':'4800','OLLAMA_NUM_BATCH':'128',
              'OLLAMA_TEMPERATURE':'0.7','OLLAMA_TOP_P':'0.8','OPENAI_MAX_OUTPUT_TOKENS':'32768',
              'OPENAI_REASONING_EFFORT':'','OPENAI_PRICE_MODEL':'','OPENAI_STANDARD_PRICES':''}
    settings = {key:os.getenv(key,value) for key,value in defaults.items()}
    signature = digest(dict(input=data,models=names,settings=settings,code=runtime_info()['code_sha256'],rubric=RUBRIC))
    output.mkdir(parents=True,exist_ok=True)
    manifest = output/'manifest.json'
    if manifest.exists() and (read_json(manifest)['signature']!=signature or read_json(manifest)['bundle_sha256']!=digest(bundle)):
        raise ValueError('입력·설정·코드가 달라졌습니다. 새 출력 폴더를 사용하세요.')
    write_private(manifest,dict(signature=signature,bundle_sha256=digest(bundle),selected_sha256=digest(data),
                               symbols=symbols,models=names,settings=settings))
    results = {}
    status = {}
    for provider,name in names.items():
        path = output/provider/'result.json'
        if path.is_file():
            results[provider]=read_json(path)
            status[provider]='complete' if results[provider]['complete'] else 'partial'
        elif (output/provider/'started.json').exists():
            log=output/provider/'calls.jsonl'
            events=[]
            if log.exists():
                for line in log.read_text(encoding='utf-8').splitlines():
                    try: events.append(json.loads(line))
                    except ValueError: pass
            results[provider]=dict(model=name,complete=False,interrupted=True,quality={'structural_errors':['실행 중단']},
                                   issuer_inputs={},macro_inputs=[],usage=usage_summary(events,provider))
            if provider=='openai':
                results[provider]['usage']['provider_cost_usd']=None
            status[provider]='interrupted_check_usage'
        elif provider not in providers:
            status[provider]='not_run'
        elif provider=='openai' and not os.getenv('OPENAI_API_KEY'):
            status[provider]='missing_api_key'
        else:
            results[provider]=trial(data,provider,name,output/provider)
            status[provider]='complete' if results[provider]['complete'] else 'partial'
    review_path=output/'review.json'
    if not review_path.exists():
        blank={k:{'score':None,'evidence_note':''} for k in RUBRIC}
        write_private(review_path,dict(signature=signature,scale='0 오류·누락, 1 일부 충족, 2 충족. 각 항목에 출처 ID와 판정 근거를 적습니다.',
                                       rubric=RUBRIC,ollama=blank,openai=blank))
    review=read_json(review_path)
    approved=assesses_improvement(results,review,signature)
    report=dict(at=now(),signature=signature,status=status,results=results,review_scores=score_review(review),
                approved_for_six=approved)
    write_private(output/'comparison.json',report)
    lines=['# 모델 비교','',', '.join(symbols),'','| 모델 | 실행 | 실제 입력 | 실제 출력 | 출력 중 추론 | 캐시 입력 | API 비용 추정 (USD) |',
           '|---|---|---:|---:|---:|---:|---:|']
    for provider in names:
        usage=results.get(provider,{}).get('usage',{})
        values=[usage.get(k) for k in ('input_tokens','output_tokens','reasoning_tokens','cached_input_tokens','provider_cost_usd')]
        lines.append('| '+' | '.join([names[provider],status[provider],*['미측정' if v is None else str(v) for v in values]])+' |')
    lines+=['','추론 토큰은 전체 출력에 포함됩니다. 로컬 비용은 제공자 호출료 기준입니다. 호출별 사용량과 적용 단가는 각 report.json에 있습니다.',
            '', '| 평가 항목 | Qwen | OpenAI |','|---|---:|---:|']
    for k in RUBRIC:
        lines.append('| '+' | '.join([RUBRIC[k],*[str(review[p][k]['score']) if review[p][k]['score'] is not None else '미평가' for p in names]])+' |')
    lines+=['','| 원문 대조 진단 | Qwen | OpenAI |','|---|---:|---:|']
    for key,label in [('checked_quotes','채택한 원문 구절 수'),('matched_quotes','원문 재대조 일치 구절 수'),
                      ('numeric_or_subject_flags','수치·주체 관련 탈락 경고'),('period_or_direction_flags','기간·방향 관련 탈락 경고'),
                      ('causal_flags','인과·반대 설명 관련 탈락 경고'),('paragraphs','채택 해석 문단 수'),
                      ('duplicate_paragraphs','동일 해석 문단 수'),('longest_paragraph_characters','가장 긴 해석 문단 글자 수')]:
        values=[results.get(p,{}).get('quality',{}).get('observations',{}).get(key) for p in names]
        lines.append('| '+' | '.join([label,*['미측정' if v is None else str(v) for v in values]])+' |')
    lines+=['','경고는 탈락 사유에 나타난 횟수입니다. 정확도와 인과 타당성은 위 평가표에서 원문과 대조합니다.']
    lines+=['','6종목 확대 판정 · '+('개선 확인' if approved else '보류'),
            '', '각 모델의 report.md와 인용 원문을 대조하고 review.json에 점수와 근거를 적은 후 같은 명령을 실행하세요. 저장된 실행에는 다시 과금되지 않습니다.']
    write_private(output/'comparison.md','\n'.join(lines)+'\n')
    return report


def effective_paid_call_cap(paid_call_cap, environ=None):
    """The smaller of --paid-call-cap and the env budget cap wins.

    An operator-set EQUITY_BUDGET_MAX_CALLS used to override the CLI
    cap outright (setdefault), so a large env value silently raised
    the bound the operator had just typed. Neither source may raise
    the other: the effective cap is the minimum of those present.
    """
    environ = os.environ if environ is None else environ
    raw = environ.get('EQUITY_BUDGET_MAX_CALLS')
    if raw is None or raw == '':
        return paid_call_cap
    try:
        env_cap = int(raw)
    except (TypeError, ValueError):
        raise ValueError(
            'EQUITY_BUDGET_MAX_CALLS는 양의 정수여야 합니다.') from None
    if env_cap <= 0:
        raise ValueError('EQUITY_BUDGET_MAX_CALLS는 양의 정수여야 합니다.')
    return min(paid_call_cap, env_cap)


def resolve_providers(only=None, include_openai=False, confirm_paid=False):
    """Which providers a run may execute.

    The paid backend is never in the default set: a bare ``run``
    executes only the local model. Including OpenAI (``--only openai``
    or ``--include-openai``) additionally requires the explicit
    ``--confirm-paid`` acknowledgement, so an accidental invocation
    cannot spend money.
    """
    providers = [only] if only else ['ollama'] + (['openai'] if include_openai else [])
    if 'openai' in providers and not confirm_paid:
        raise ValueError(
            '유료 백엔드(openai)는 기본 실행에서 제외됩니다. 실행하려면 '
            '--include-openai(또는 --only openai)와 --confirm-paid를 함께 지정하세요.')
    return providers


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='command',required=True)
    pre=sub.add_parser('prepare',help='수기·저장 포트폴리오에서 자료를 1회 수집')
    pre.add_argument('--holdings',type=Path,required=True)
    pre.add_argument('--output',type=Path,required=True)
    pre.add_argument('--config',type=Path,default=ROOT/'config.json')
    run=sub.add_parser('run',help='1종목 비교, 판정 후 같은 번들의 6종목 비교')
    run.add_argument('--bundle',type=Path,default=DEFAULT_BUNDLE)
    run.add_argument('--symbol',help='첫 비교 종목. 기본값은 번들의 첫 종목')
    run.add_argument('--six',action='store_true')
    run.add_argument('--only',choices=('ollama','openai'))
    run.add_argument('--include-openai',action='store_true',
                     help='유료 백엔드 포함 (기본 실행은 로컬 ollama만)')
    run.add_argument('--confirm-paid',action='store_true',
                     help='유료 호출 발생을 명시적으로 확인')
    run.add_argument('--paid-call-cap',type=int,default=60,
                     help='유료 실행의 총 모델 호출 상한 (기본 60, 예산 가드 연동)')
    run.add_argument('--api-model')
    run.add_argument('--output',type=Path,default=ROOT/'data'/'comparison')
    args=parser.parse_args()
    load_env(ROOT/'.env')
    if args.command=='prepare':
        prepare(args.holdings,args.output,args.config)
        print(args.output)
        return 0
    bundle=read_json(args.bundle)
    all_symbols=[p['symbol'] for p in bundle['snapshot']['positions']]
    if not all_symbols:
        parser.error('종목을 포함한 비교 번들이 필요합니다.')
    symbol=args.symbol or all_symbols[0]
    if symbol not in all_symbols:
        parser.error('번들에 없는 종목입니다.')
    api_model=args.api_model or os.getenv('COMPARE_OPENAI_MODEL') or (
        os.getenv('LLM_MODEL') if os.getenv('LLM_BACKEND')=='openai' else None) or 'gpt-6.2-astra'
    pilot=args.output/'pilot'
    with output_lock(args.output):
        if args.six:
            if len(all_symbols)!=6 or not (pilot/'comparison.json').is_file():
                parser.error('같은 6종목 번들로 1종목 비교와 평가를 먼저 완료하세요.')
            # Recompute from the underlying results and current review, without invoking models.
            checked=compare(bundle,[symbol],pilot,[],api_model)
            if not checked['approved_for_six']:
                parser.error('1종목 비교에서 개선과 사용량을 먼저 확인하세요.')
        dest = args.output/('six' if args.six else 'pilot')
        try:
            providers = resolve_providers(args.only, args.include_openai,
                                          args.confirm_paid)
        except ValueError as exc:
            parser.error(str(exc))
        if 'openai' in providers:
            if args.paid_call_cap <= 0:
                parser.error('--paid-call-cap은 양수여야 합니다.')
            # Bound the paid trial through the per-run budget guard:
            # the smaller of --paid-call-cap and an operator-set
            # environment cap applies, so neither raises the other.
            try:
                cap = effective_paid_call_cap(args.paid_call_cap)
            except ValueError as exc:
                parser.error(str(exc))
            os.environ['EQUITY_BUDGET_MAX_CALLS'] = str(cap)
            print(f'유료 백엔드 실행 확인됨: {api_model}, 호출 상한 '
                  f"{os.environ['EQUITY_BUDGET_MAX_CALLS']}회", flush=True)
        report=compare(bundle,all_symbols if args.six else [symbol],dest,
                       providers,api_model)
    print(json.dumps(report['status'],ensure_ascii=False),dest/'comparison.md')
    return 0 if all(s=='complete' for s in report['status'].values()) else 2


if __name__=='__main__':
    raise SystemExit(main())
