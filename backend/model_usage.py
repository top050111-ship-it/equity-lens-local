"""Responses API standard-tier token accounting. Reasoning is a subset of output."""
from decimal import Decimal, InvalidOperation
import os
import re

# USD per million text tokens, Standard, verified 2026-12-07. Short context.
# https://developers.openai.com/api/docs/pricing
RATES = {
    'gpt-6.2-astra': ('8', '0.40', '40', '10', '20'),
    'gpt-5.4': ('2.50', '0.25', '15', '0', '0'),
    # Stage 2 hosted summary model; checked 2026-12-20.
    'gpt-5.4-mini': ('0.75', '0.075', '4.50', '0', '0'),
}


def count(value):
    return value if type(value) is int and value >= 0 else None


def record_openai_usage(event, response):
    usage = response.get('usage') or {}
    inp = usage.get('input_tokens_details') or {}
    out = usage.get('output_tokens_details') or {}
    event.update(response_model=response.get('model') or event['model'],
                 service_tier=response.get('service_tier') or 'default',
                 input_tokens=count(usage.get('input_tokens')), output_tokens=count(usage.get('output_tokens')),
                 cached_input_tokens=count(inp.get('cached_tokens')), reasoning_tokens=count(out.get('reasoning_tokens')),
                 cache_write_tokens=count(inp.get('cache_write_tokens')), cost_usd=None)
    event['pricing_source'] = 'https://developers.openai.com/api/docs/pricing'
    event['pricing_date'] = '2026-12-07'
    model = re.sub(r'-\d{4}-\d{2}-\d{2}$', '', event['response_model'])
    rates = RATES.get(model)
    override = os.getenv('OPENAI_PRICE_MODEL','')
    custom = override and override in (model,event['response_model'])
    if custom:
        try:
            rates = tuple(Decimal(x.strip()) for x in os.environ['OPENAI_STANDARD_PRICES'].split(','))
            if len(rates)!=5 or any(not v.is_finite() or v<0 for v in rates):
                raise ValueError
        except (KeyError,ValueError,InvalidOperation):
            event['cost_status']='invalid_custom_rates'
            return
        event.update(pricing_source='backend/.env',pricing_date=None)
    if rates is None or event['service_tier'] not in ('default','standard'):
        event['cost_status'] = 'unknown_model_or_tier'
        return
    i, c, o = (event[k] for k in ('input_tokens','cached_input_tokens','output_tokens'))
    if None in (i,c,o):
        event['cost_status'] = 'usage_not_reported'
        return
    rate, cached, generated, short_write, long_write = map(Decimal,rates)
    w = event['cache_write_tokens'] if short_write else 0
    if w is None or c+w > i:
        event['cost_status'] = 'cache_details_unavailable'
        return
    # Requests here use the API default 30-minute write lifetime.
    details = inp.get('cache_write_tokens_details') or {}
    long = count(details.get('ttl_12h_tokens',0))
    if long is None or long > w:
        event['cost_status'] = 'cache_details_unavailable'
        return
    if i > 272_000:
        if custom:
            event['cost_status'] = 'custom_long_context_rates_required'
            return
        rate *= 2; cached *= 2; short_write *= 2; long_write *= 2; generated *= Decimal('1.5')
    cost = ((i-c-w)*rate + c*cached + (w-long)*short_write + long*long_write + o*generated)/1_000_000
    event.update(cost_status='estimated_from_usage',cost_usd=str(cost),
                 rates_per_million_usd=dict(input=str(rate),cached_input=str(cached),output=str(generated),
                                            write_30m=str(short_write),write_12h=str(long_write)))


def usage_summary(events, backend):
    def total(key):
        values = [count(e.get(key)) for e in events]
        return sum(values) if values and None not in values else None
    charges = [e.get('cost_usd') for e in events if e.get('cost_usd') is not None]
    measured = sum(map(Decimal,charges),Decimal(0))
    local = backend == 'ollama'
    # Record which model actually answered when the provider reports it.
    # A requested name like LLM_MODEL=default is kept separately and never
    # presented as the confirmed response model.
    requested = list(dict.fromkeys(str(e['model']) for e in events if e.get('model')))
    responded = list(dict.fromkeys(str(e['response_model']) for e in events if e.get('response_model')))
    cost_statuses = {}
    for event in events:
        status = event.get('cost_status')
        if status:
            cost_statuses[status] = cost_statuses.get(status, 0) + 1
    return dict(backend=backend, requested_models=requested, response_models=responded,
                model_name_confirmed=bool(responded), cost_statuses=cost_statuses,
                calls=len(events), failed_calls=sum(e.get('status')!='validated' for e in events),
                input_tokens=total('input_tokens'),output_tokens=total('output_tokens'),
                cached_input_tokens=total('cached_input_tokens'),reasoning_tokens=total('reasoning_tokens'),
                cache_write_tokens=total('cache_write_tokens'),
                provider_cost_usd='0' if local else str(measured) if events and len(charges)==len(events) else None,
                accounted_cost_usd=str(measured) if charges else None,
                unpriced_calls=0 if local else len(events)-len(charges),
                reported_input_tokens=sum(count(e.get('input_tokens')) or 0 for e in events),
                reported_output_tokens=sum(count(e.get('output_tokens')) or 0 for e in events),
                calls_with_token_counts=sum(count(e.get('input_tokens')) is not None and
                                           count(e.get('output_tokens')) is not None for e in events),
                cost_basis='local_provider_fee_only' if local else 'standard_rates_times_reported_usage')


def _measured(value, suffix=''):
    return '미측정' if value is None else f'{value:,}{suffix}' if isinstance(value, int) else str(value) + suffix


def usage_lines(summary, model_info=None):
    """Human-readable usage lines; unmeasured is never rendered as zero."""
    if not isinstance(summary, dict) or not summary.get('calls'):
        return ['모델 호출 기록이 없어 사용량을 측정할 수 없습니다 (미측정).']
    model_info = model_info if isinstance(model_info, dict) else {}
    backend = summary.get('backend') or model_info.get('backend') or '미확인'
    requested = summary.get('requested_models') or (
        [model_info['model']] if model_info.get('model') else [])
    responded = summary.get('response_models') or model_info.get('response_models') or []
    if responded:
        model_text = ', '.join(responded) + ' (응답 기준 실제 모델)'
        if requested and set(requested) != set(responded):
            model_text += '; 요청 모델 ' + ', '.join(requested)
    elif requested:
        model_text = ', '.join(requested) + ' (요청 모델명; 실제 응답 모델명 미확인)'
    else:
        model_text = '미확인'
    lines = [f'백엔드 {backend} · 모델 {model_text}',
             f"호출 {summary['calls']}건 (실패 {summary.get('failed_calls', 0)}건) · "
             f"입력 토큰 {_measured(summary.get('input_tokens'))} · "
             f"출력 토큰 {_measured(summary.get('output_tokens'))}"]
    if summary.get('input_tokens') is None and summary.get('calls_with_token_counts'):
        lines.append(f"토큰 수가 보고된 호출 {summary['calls_with_token_counts']}/{summary['calls']}건"
                     f" (보고분 입력 {summary.get('reported_input_tokens', 0):,} · "
                     f"출력 {summary.get('reported_output_tokens', 0):,}); 나머지는 미측정")
    unpriced = summary.get('unpriced_calls') or 0
    cost = summary.get('provider_cost_usd')
    if cost is not None:
        lines.append(f'제공자 비용 ${cost}' + (' (로컬 실행, 제공자 요금 없음)' if backend == 'ollama' else ' (표준 단가×보고 사용량 추정)'))
    elif summary.get('accounted_cost_usd') is not None:
        lines.append(f"비용 미측정: 가격 확인된 호출 합계 ${summary['accounted_cost_usd']}, "
                     f'미가격 호출 {unpriced}건은 비용에 포함되지 않음')
    else:
        lines.append(f'비용 미측정 (미가격 호출 {unpriced}건; 0으로 간주하지 않음)')
    return lines
