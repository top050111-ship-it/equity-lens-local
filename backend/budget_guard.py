# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Local per-run budget guard for model calls (calls / cost / deadline).

Caps come from the environment, falling back to ``config.json``'s optional
``budget`` section::

    EQUITY_BUDGET_MAX_CALLS=60
    EQUITY_BUDGET_MAX_COST_USD=5
    EQUITY_BUDGET_MAX_SECONDS=3600

Enforcement is deliberately honest about what can be measured: call count
and elapsed time are always enforceable; cost is enforced on calls whose
price is known (``model_usage.RATES`` or a custom price). Calls with an
unpriced model are counted and reported as unmeasured, never as zero, and
the call/time caps still bound them.

Unattended repetition (``--watch`` and the site worker loop) with a paid
backend refuses to start until all three caps are configured. A single
interactive run without caps proceeds, but the preflight estimate and the
absence of caps are printed and recorded in the report diagnostics.
"""
from __future__ import annotations

import os
import threading
import time
from decimal import Decimal, InvalidOperation

from model_usage import RATES

PAID_BACKENDS = ('openai', 'codex')
ENV_NAMES = {
    'max_calls': 'EQUITY_BUDGET_MAX_CALLS',
    'max_cost_usd': 'EQUITY_BUDGET_MAX_COST_USD',
    'max_seconds': 'EQUITY_BUDGET_MAX_SECONDS',
}
# Rough per-call token assumptions for the preflight cost estimate only.
EST_INPUT_TOKENS = 20000
EST_OUTPUT_TOKENS = 4000


class BudgetExceededError(RuntimeError):
    """A configured per-run cap would be exceeded; code BUDGET_EXCEEDED."""

    code = 'BUDGET_EXCEEDED'


class BudgetSettingsError(ValueError):
    pass


def _parse_cap(name, raw, *, integer):
    if raw is None or raw == '':
        return None
    try:
        value = int(raw) if integer else Decimal(str(raw))
    except (TypeError, ValueError, InvalidOperation):
        raise BudgetSettingsError(f'{name} must be a positive number') from None
    if value <= 0 or (not integer and not value.is_finite()):
        raise BudgetSettingsError(f'{name} must be a positive number')
    return value


def load_budget_settings(config=None, environ=None):
    """Caps from env first, then config['budget']; None means unset."""
    environ = os.environ if environ is None else environ
    section = (config or {}).get('budget') if isinstance(config, dict) else None
    section = section if isinstance(section, dict) else {}
    settings = {}
    for key, env_name in ENV_NAMES.items():
        raw = environ.get(env_name)
        if raw is None or raw == '':
            raw = section.get(key)
        settings[key] = _parse_cap(env_name, raw, integer=key != 'max_cost_usd')
    return settings


def missing_caps(settings):
    return [ENV_NAMES[key] for key, value in settings.items() if value is None]


def require_watch_caps(backend, settings):
    """Unattended paid runs need every cap configured before they start."""
    if backend not in PAID_BACKENDS:
        return
    missing = missing_caps(settings)
    if missing:
        raise BudgetSettingsError(
            '무인 반복(--watch/워커)에서는 유료 백엔드(' + backend + ')를 예산 상한 없이 '
            '시작할 수 없습니다. 다음을 설정하세요: ' + ', '.join(missing) +
            ' (또는 config.json의 budget 섹션)')


def estimate_calls(position_count):
    """Expected calls: macro draft+review, then per company research,
    review, synthesis link and its review. Repairs add more and are
    bounded by the runtime cap, not this estimate."""
    return 2 + 4 * max(0, int(position_count))


def estimate_cost_usd(model_name, calls):
    """Preflight cost estimate, or None when the model has no price."""
    rates = RATES.get(str(model_name or ''))
    if rates is None:
        return None
    per_call = (Decimal(EST_INPUT_TOKENS) * Decimal(rates[0]) +
                Decimal(EST_OUTPUT_TOKENS) * Decimal(rates[2])) / Decimal(1000000)
    return per_call * calls


class BudgetGuard:
    """Thread-safe per-run counter checked before every model call."""

    def __init__(self, settings, backend, model_name=''):
        self.settings = dict(settings)
        self.backend = backend
        self.model_name = model_name
        self._lock = threading.Lock()
        self.begin_run()

    @classmethod
    def from_env(cls, backend, model_name='', config=None):
        return cls(load_budget_settings(config), backend, model_name)

    def begin_run(self):
        with self._lock:
            self.calls = 0
            self.accounted_cost_usd = Decimal(0)
            self.unpriced_calls = 0
            self.started = time.monotonic()
            self.exceeded = None

    def preflight(self, position_count):
        """Estimate this run and refuse to start when it exceeds a cap.

        Returns a status dict for diagnostics. An unpriced model yields
        ``estimated_cost_usd=None`` plus a warning instead of a fake zero.
        """
        calls = estimate_calls(position_count)
        cost = estimate_cost_usd(self.model_name, calls) if self.backend in PAID_BACKENDS else Decimal(0)
        status = {
            'backend': self.backend,
            'model': self.model_name,
            'caps': {key: (str(value) if isinstance(value, Decimal) else value)
                     for key, value in self.settings.items()},
            'estimated_calls': calls,
            'estimated_cost_usd': None if cost is None else str(cost),
            'warnings': [],
        }
        if self.backend in PAID_BACKENDS and missing_caps(self.settings):
            status['warnings'].append(
                '예산 상한이 모두 설정되지 않았습니다: ' + ', '.join(missing_caps(self.settings)))
        if cost is None and self.backend in PAID_BACKENDS:
            status['warnings'].append(
                '모델 단가가 없어 예상 비용을 측정할 수 없습니다(미측정). '
                '호출 수·시간 상한으로만 제한됩니다.')
        max_calls = self.settings.get('max_calls')
        if max_calls is not None and calls > max_calls:
            raise BudgetExceededError(
                f'예상 호출 {calls}건이 상한 {max_calls}건을 초과해 시작 전에 중단합니다. '
                'EQUITY_BUDGET_MAX_CALLS를 조정하세요.')
        max_cost = self.settings.get('max_cost_usd')
        if max_cost is not None and cost is not None and cost > max_cost:
            raise BudgetExceededError(
                f'예상 비용 ${cost}가 상한 ${max_cost}를 초과해 시작 전에 중단합니다. '
                'EQUITY_BUDGET_MAX_COST_USD를 조정하세요.')
        return status

    def can_add_calls(self, count, reserve):
        with self._lock:
            cap = self.settings.get('max_calls')
            return cap is None or self.calls + count + reserve <= cap

    def before_call(self):
        with self._lock:
            max_calls = self.settings.get('max_calls')
            if max_calls is not None and self.calls >= max_calls:
                self.exceeded = f'호출 수 상한 {max_calls}건 도달'
                raise BudgetExceededError(self.exceeded + '; 추가 모델 호출을 중단합니다.')
            max_seconds = self.settings.get('max_seconds')
            if max_seconds is not None and time.monotonic() - self.started > max_seconds:
                self.exceeded = f'마감 시간 상한 {max_seconds}초 초과'
                raise BudgetExceededError(self.exceeded + '; 추가 모델 호출을 중단합니다.')
            max_cost = self.settings.get('max_cost_usd')
            if max_cost is not None and self.accounted_cost_usd >= max_cost:
                self.exceeded = f'비용 상한 ${max_cost} 도달(가격 확인 호출 기준)'
                raise BudgetExceededError(self.exceeded + '; 추가 모델 호출을 중단합니다.')
            self.calls += 1

    def after_call(self, event):
        """Fold one telemetry event's measured cost into the run total."""
        with self._lock:
            cost = (event or {}).get('cost_usd')
            if cost is None:
                if self.backend in PAID_BACKENDS:
                    self.unpriced_calls += 1
            else:
                try:
                    self.accounted_cost_usd += Decimal(str(cost))
                except InvalidOperation:
                    self.unpriced_calls += 1

    def status(self):
        with self._lock:
            return {
                'backend': self.backend,
                'model': self.model_name,
                'caps': {key: (str(value) if isinstance(value, Decimal) else value)
                         for key, value in self.settings.items()},
                'calls': self.calls,
                'accounted_cost_usd': str(self.accounted_cost_usd),
                'unpriced_calls': self.unpriced_calls,
                'elapsed_seconds': round(time.monotonic() - self.started, 3),
                'exceeded': self.exceeded,
            }
