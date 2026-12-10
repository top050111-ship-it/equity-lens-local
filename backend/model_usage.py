"""Responses API standard-tier token accounting. Reasoning is a subset of output."""
from decimal import Decimal, InvalidOperation
import os
import re

# USD per million text tokens, Standard, verified 2026-12-07. Short context.
# https://developers.openai.com/api/docs/pricing
RATES = {
    'gpt-6.2-astra': ('8', '0.40', '40', '10', '20'),
    'gpt-5.4': ('2.50', '0.25', '15', '0', '0'),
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
    return dict(calls=len(events), failed_calls=sum(e.get('status')!='validated' for e in events),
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
