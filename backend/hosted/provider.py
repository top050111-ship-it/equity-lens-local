"""Stage 2 real summary provider: OpenAI Responses API, operator key.

Summary only. Deep analysis stays on the synthetic provider until
stage 3; this adapter refuses every other role before any request.

Safety contract:
- The API key comes from platform secret settings only (Settings),
  is sent only in the Authorization header, and never appears in
  reprs, logs, or error messages.
- Input is counted with the model's tokenizer (o200k_base via
  tiktoken) plus an envelope margin and refused above the policy
  ceiling *before* the queue reserves a call, so a refusal never
  creates an uncertain charge. If the tokenizer cannot load, the
  call fails closed the same way.
- ``max_output_tokens`` caps the response, ``store`` is false, no
  tools, no retry: a paid request is never replayed automatically.
- Actual usage from the response is priced with the pinned rates
  below and returned for ledger settlement even when the output is
  unusable (incomplete, refusal, non-JSON), so the ledger settles
  the real amount instead of going uncertain.
- Anything that makes the charge unknowable (transport failure
  after sending, HTTP error, missing/invalid usage, unexpected
  model or service tier) raises BillingUncertain; the queue then
  keeps the reservation as uncertain for manual reconciliation
  (``hosted.worker reconcile-confirmed-charge``).

Live calls are unverified: development used synthetic transports
only. Pricing checked 2026-12-20 against public pricing mirrors of
the official OpenAI pricing page; re-check before enabling.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
import json
import ssl
import urllib.error
import urllib.request

from .jobs import StopWork
from .settings import POLICIES

MODEL = "gpt-5.4-mini"
# USD per million tokens, Standard tier, short context (2026-12-20).
# Regional data-residency endpoints add a 10% uplift.
INPUT_USD_PER_MILLION = Decimal("0.75")
CACHED_INPUT_USD_PER_MILLION = Decimal("0.075")
OUTPUT_USD_PER_MILLION = Decimal("4.50")
REGIONAL_UPLIFT = Decimal("1.10")
PRICING_CHECKED = "2026-12-20"
# Chat-template / schema-formatting tokens the raw text count misses.
ENVELOPE_MARGIN_TOKENS = 64
MAX_RESPONSE_BYTES = 256 * 1024

INSTRUCTIONS = (
    "You echo portfolio summary metrics exactly. Return only the "
    "metrics given, unchanged: same metric names, values, units, "
    "dates, symbols and source ids. Do not add, drop, round or "
    "recompute any value. Do not write commentary, advice, or any "
    "buy/sell recommendation."
)


class BillingUncertain(Exception):
    """The provider may have charged; keep the manual settlement path."""


@dataclass(frozen=True)
class Reply:
    data: dict
    input_tokens: int
    output_tokens: int
    micro_usd: int


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _micro_usd(amount: Decimal) -> int:
    # Decimal USD -> micro-USD, always rounding up so the ledger
    # never understates the operator's cost.
    return int((amount * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


class OpenAIProvider:
    """One summary call per job; transport and encoder are injectable."""

    summary_only = True

    def __init__(self, settings, transport=None, encoder=None):
        self.settings = settings
        self.model = settings.provider_model or MODEL
        self._transport = transport or self._https_transport
        self._encoder = encoder

    # -- request construction -------------------------------------
    def _payload(self, body, schema, output_limit):
        return {
            "model": self.model,
            "instructions": INSTRUCTIONS,
            "input": json.dumps(body, ensure_ascii=False, allow_nan=False,
                                separators=(",", ":"), sort_keys=True),
            "text": {"format": {"type": "json_schema", "name": "summary",
                                "strict": True, "schema": schema}},
            "max_output_tokens": output_limit,
            "store": False,
            "stream": False,
            "service_tier": "default",
            "reasoning": {"effort": "low"},
        }

    def _encode(self, text):
        if self._encoder is None:
            try:
                import tiktoken
                self._encoder = tiktoken.get_encoding("o200k_base")
            except Exception:
                # No tokenizer, no call: the input ceiling must be
                # enforced on tokenizer counts, not estimates.
                raise StopWork("tokenizer_unavailable") from None
        return len(self._encoder.encode(text))

    def _input_ceiling(self, payload):
        text = (payload["instructions"] + payload["input"]
                + json.dumps(payload["text"]["format"]["schema"],
                             ensure_ascii=False, separators=(",", ":")))
        return self._encode(text) + ENVELOPE_MARGIN_TOKENS

    def _rates(self):
        uplift = (Decimal(1) if self.settings.provider_base_url
                  == "https://api.openai.com" else REGIONAL_UPLIFT)
        return (INPUT_USD_PER_MILLION * uplift,
                CACHED_INPUT_USD_PER_MILLION * uplift,
                OUTPUT_USD_PER_MILLION * uplift)

    def _price(self, input_tokens, cached_tokens, output_tokens):
        rate_in, rate_cached, rate_out = self._rates()
        uncached = input_tokens - cached_tokens
        return _micro_usd((uncached * rate_in + cached_tokens * rate_cached
                           + output_tokens * rate_out) / 1_000_000)

    @staticmethod
    def _check_output_limit(output_limit):
        # The adapter itself enforces the summary policy ceiling
        # (512), not just the queue: a direct caller must not be
        # able to price or send a larger max_output_tokens than
        # the reservation policy was sized for.
        if (type(output_limit) is not int
                or not 1 <= output_limit <= POLICIES["summary"].output_tokens):
            raise StopWork("output_limit")

    def quote(self, role, body, schema, output_limit):
        """(input ceiling, maximum micro-USD) for queue reservation.

        Raises StopWork before any reservation when the role is not
        summary, the output limit exceeds the policy ceiling, or
        the tokenizer count exceeds the policy ceiling.
        """
        if role != "summary":
            raise StopWork("summary_only_provider")
        self._check_output_limit(output_limit)
        payload = self._payload(body, schema, output_limit)
        ceiling = self._input_ceiling(payload)
        if ceiling > POLICIES["summary"].input_tokens:
            raise StopWork("input_limit")
        # Worst case: nothing cached.
        maximum = self._price(ceiling, 0, output_limit)
        return ceiling, maximum

    # -- transport -------------------------------------------------
    def _https_transport(self, url, headers, payload, seconds):
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode(),
            headers={**headers, "Content-Type": "application/json"},
            method="POST")
        try:
            import certifi
            context = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            context = ssl.create_default_context()
        try:
            with urllib.request.urlopen(request, timeout=seconds,
                                        context=context) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                status = response.status
        except urllib.error.HTTPError as error:
            # Rejected by the provider; whether it billed is not
            # provable from here, so stay on the manual path.
            raise BillingUncertain("provider_http_error") from None
        except Exception:
            raise BillingUncertain("provider_transport_error") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise BillingUncertain("provider_response_too_large")
        try:
            return status, json.loads(raw)
        except Exception:
            raise BillingUncertain("provider_response_unreadable") from None

    # -- call ------------------------------------------------------
    def complete(self, role, body, schema, output_limit, seconds):
        # Enforce the output ceiling here as well as in quote(),
        # then re-quote so direct callers cannot bypass the
        # tokenizer ceiling either; quote() itself sends nothing.
        self._check_output_limit(output_limit)
        self.quote(role, body, schema, output_limit)
        if not self.settings.provider_api_key:
            raise StopWork("provider_not_configured")
        payload = self._payload(body, schema, output_limit)
        url = self.settings.provider_base_url + "/v1/responses"
        headers = {"Authorization": "Bearer " + self.settings.provider_api_key}
        status, response = self._transport(url, headers, payload, seconds)
        if status != 200 or not isinstance(response, dict):
            raise BillingUncertain("provider_http_error")
        usage = response.get("usage") or {}
        input_tokens = _count(usage.get("input_tokens"))
        output_tokens = _count(usage.get("output_tokens"))
        details = usage.get("input_tokens_details") or {}
        cached = _count(details.get("cached_tokens", 0))
        cache_write = _count(details.get("cache_write_tokens", 0))
        model = response.get("model")
        tier = response.get("service_tier", "default")
        if (input_tokens is None or output_tokens is None or cached is None
                or cache_write is None or cached + cache_write > input_tokens
                or cache_write > 0
                or not isinstance(model, str)
                or not (model == self.model
                        or model.startswith(self.model + "-"))
                or tier not in ("default", "standard")):
            # Usage, model, tier or cache-write pricing is not what
            # the pinned rates cover: do not guess a settlement.
            raise BillingUncertain("provider_usage_unconfirmed")
        data = {}
        if response.get("status") == "completed":
            for item in response.get("output") or []:
                if not isinstance(item, dict) or item.get("type") != "message":
                    continue
                for part in item.get("content") or []:
                    if (isinstance(part, dict)
                            and part.get("type") == "output_text"
                            and isinstance(part.get("text"), str)):
                        try:
                            parsed = json.loads(part["text"])
                        except Exception:
                            parsed = None
                        if isinstance(parsed, dict):
                            data = parsed
        # Incomplete / refusal / non-JSON still returns the real
        # usage with empty data: the ledger settles, verification
        # fails, nothing is saved.
        return Reply(data, input_tokens, output_tokens,
                     self._price(input_tokens, cached, output_tokens))
