"""Bounded model adapter for the existing research and evidence-review contracts."""
from __future__ import annotations

import contextlib
import json
from math import ceil
import os
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from agents import EvidenceQuote, EvidenceReview, Finding, Report, ReviewDecision
from evidence_grounding import prohibited_expression_issues
from deep_research import Insight, ResearchDraft, run_deep_research, validate_deep_result
from research_render import render_deep_report
from research_runtime import record_section_status, run_technical_agent

from .jobs import StopWork
from .provider import BillingUncertain, Reply
from .market import SyntheticMarket
from .settings import DEEP_SOURCES

MetricName = Literal["position_count", "top_weight_pct", "top_three_weight_pct"]
SOURCE_ID = "entered-portfolio"
# Illustrative synthetic tariffs (micro-USD per token) for the mock.
# The stage 2 real provider prices actual usage in hosted.provider.
TARIFFS = {"summary": (0.20, 0.80), "deep": (1.25, 10.0)}


class ModelContract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Metric(ModelContract):
    metric: MetricName
    value: int | float
    unit: Literal["positions", "percent"]
    as_of: str
    symbol: str | None
    source_id: Literal["entered-portfolio"]


class Summary(ModelContract):
    takeaways: list[Metric] = Field(min_length=1, max_length=3)


class SummaryIncomplete(ValueError):
    """The model returned a proper subset of the expected metrics.

    Carries the missing metric names so execute() can record them
    in the job reason instead of saving a partial summary as
    completed or collapsing the cause into a generic failure.
    """

    def __init__(self, missing):
        self.missing = tuple(missing)
        super().__init__("summary_incomplete:" + ",".join(self.missing))


class ModelProvider(Protocol):
    def complete(self, role: str, body: dict, schema: dict, output_limit: int, seconds: int) -> Reply: ...


def _encoded_size(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())


class SyntheticProvider:
    def __init__(self, mode):
        self.mode = mode

    def complete(self, role, body, schema, output_limit, seconds):
        if role == "summary":
            data = {"takeaways": body["metrics"]}
        elif role == "issuer":
            symbol, currency = body["positions"][0]["symbol"], body["positions"][0]["currency"]
            source = body["sources"][0]["id"]
            insight = Insight(topic="growth", title="가상 매출 논점", kind="inference",
                observation=f"{symbol} 매출 100 {currency}가 기록되었습니다.",
                interpretation="현금 회수 여부를 함께 확인해야 합니다.",
                mechanism="수요가 이어지면 매출과 현금 유입으로 연결될 가능성이 있습니다.",
                horizon="다음 보고기간 이행 여부에 따라 달라집니다.",
                countercase="현금 회수가 지연될 수 있습니다.", monitor="다음 보고서 영업현금흐름 확인",
                impact="uncertain", evidence_ids=[source])
            data = ResearchDraft(insights=[insight]).model_dump()
        elif role.endswith("_review"):
            sources = {source["id"]: source for source in body["sources"]}
            decisions = []
            for item in body["items"]:
                quotes = [EvidenceQuote(evidence_id=key, field="content", quote=sources[key]["content"])
                          for key in item["evidence_ids"] if key in sources]
                decisions.append(ReviewDecision(item_id=item["item_id"], supported=bool(quotes),
                    portfolio_linked=role == "synthesis_review", duplicate_of="",
                    reason="합성 자료의 고정 검토 결과", quotes=quotes))
            data = EvidenceReview(decisions=decisions).model_dump()
        else:
            ids = body.get("source_groups")
            chosen = [ids["portfolio"][0], ids["macro"][0]] if ids else [body["sources"][0]["id"]]
            label = "가상 거시 관측" if role == "macro" else "가상 기업·거시 연결"
            prefix = f"[{body['positions'][0]['symbol']}] " if role == "synthesis" else ""
            data = Report(summary="", findings=[Finding(subject=label,
                claim=prefix + "가상 기업 자료와 가상 거시 지표를 연결한 조건부 해석입니다. 다음 보고기간의 현금흐름을 확인합니다.",
                kind="scenario", evidence_ids=chosen, confidence="medium",
                counterpoint="경로가 실현되지 않을 수 있습니다.", revisit_when="다음 공시를 확인합니다.")],
                conflicts=[], watchlist=[], limitations=[]).model_dump()
        inp, out = ceil((_encoded_size(body) + _encoded_size(schema)) / 4), ceil(_encoded_size(data) / 4)
        if out > output_limit:
            raise StopWork("output_limit")
        proc = TARIFFS[self.mode]
        return Reply(data, inp, out, ceil(inp * proc[0] + out * proc[1]))


class VerifiedCall:
    def __init__(self, queue, job_id, lease, mode, provider):
        self.queue, self.job_id, self.lease = queue, job_id, lease
        self.mode, self.provider = mode, provider

    def call(self, role, body, contract):
        output_limit = 512 if self.mode == "summary" else 1400
        schema = contract.model_json_schema()
        quote = getattr(self.provider, "quote", None)
        if quote is not None:
            # Real provider: tokenizer-counted input ceiling and a
            # priced worst case, enforced before any reservation.
            input_limit, maximum = quote(role, body, schema, output_limit)
        else:
            # UTF-8 bytes plus a request envelope margin bound the mock.
            input_limit = _encoded_size(body) + _encoded_size(schema) + 128
            rates = TARIFFS[self.mode]
            maximum = ceil(input_limit * rates[0] + output_limit * rates[1])
        self.queue.begin_call(self.job_id, self.lease, input_limit, output_limit, maximum)
        reply = self.provider.complete(role, body, schema, output_limit, seconds=20)
        self.queue.record_call(self.job_id, self.lease, reply.input_tokens, reply.output_tokens, reply.micro_usd)
        return contract.model_validate(reply.data, strict=True)


def summary_metrics(base):
    return [
        {"metric": "position_count", "value": base["position_count"], "unit": "positions", "symbol": None},
        {"metric": "top_weight_pct", "value": base["top_weight_pct"], "unit": "percent", "symbol": base["top_symbol"]},
        {"metric": "top_three_weight_pct", "value": base["top_three_weight_pct"], "unit": "percent", "symbol": None},
    ]


def summarize(base, call):
    expected = {row["metric"]: {**row, "as_of": base["as_of"][:10], "source_id": SOURCE_ID}
                for row in summary_metrics(base)}
    result = call("summary", {"metrics": [dict(row) for row in expected.values()]}, Summary)
    # Deterministic banned-phrase filter (수정 PR 2) on the summary
    # path too: every string the model returned is checked before
    # the numeric contract, so a recommendation smuggled into a
    # symbol or date field fails even if the numbers match.
    for part in result.takeaways:
        for value in part.model_dump().values():
            if isinstance(value, str) and prohibited_expression_issues(value, []):
                raise ValueError("prohibited summary expression")
    seen = set()
    verified = []
    for part in result.takeaways:
        canonical = expected[part.metric]
        if part.metric in seen or part.model_dump() != canonical:
            raise ValueError("unverified summary")
        seen.add(part.metric)
        if part.metric == "position_count":
            text = f"입력된 보유 종목은 {part.value}개입니다."
        elif part.metric == "top_weight_pct":
            text = f"가장 큰 비중은 {part.symbol}의 {part.value:.2f}%입니다."
        else:
            text = f"상위 3종목의 합산 비중은 {part.value:.2f}%입니다."
        if prohibited_expression_issues(text, []):
            raise ValueError("prohibited summary expression")
        verified.append({**canonical, "text": text})
    if seen != set(expected):
        # A subset of individually verified metrics is still not
        # the summary that was asked for: fail verification (no
        # summary is saved, so a retry stays possible) and name
        # the missing metrics in the recorded reason.
        raise SummaryIncomplete(
            [name for name in expected if name not in seen])
    return {"takeaways": verified}


def _safe_input(payload):
    data = {"positions": [{key: row[key] for key in ("symbol", "market", "currency") if key in row}
                          for row in payload.get("positions", [])],
            "sources": [{key: source[key] for key in ("id", "content", "observed_at")
                         if key in source} for source in payload.get("sources", [])[:DEEP_SOURCES]]}
    if "source_groups" in payload:
        data["source_groups"] = payload["source_groups"]
    if "items" in payload:
        data["items"] = [{key: row[key] for key in ("item_id", "evidence_ids", "claim", "assessment") if key in row}
                         for row in payload["items"][:14]]
    return data


class HostedResearchModel:
    """The existing orchestration and local evidence gates consume this interface."""
    backend = "fixture"
    model = "hosted-mock"

    def __init__(self, call):
        self.call = call

    def analyze(self, role, payload):
        return self.call(role, _safe_input(payload), Report)

    def research(self, payload):
        return self.call("issuer", _safe_input(payload), ResearchDraft)

    def review(self, role, payload):
        return self.call(role + "_review", _safe_input(payload), EvidenceReview)


def deep_report(snapshot, base, market, call):
    at = base["report_at"]
    portfolio, macro = market.research_bundles(snapshot["positions"], at)
    model = HostedResearchModel(call)
    # The legacy progress output includes tickers. The hosted worker logs only job state.
    with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
        result = run_deep_research(model, snapshot, portfolio, macro)
        result.update(run_technical_agent(snapshot, result["sources"], price_history_fn=lambda symbol, *, yahoo_symbol:
                                         market.daily(symbol, yahoo_symbol=yahoo_symbol, at=at)))
        result["portfolio_scenarios"] = base["scenario"]
        record_section_status(result, portfolio, macro)
    validate_deep_result(result["research_v2"], {source["id"] for source in result["sources"]})
    result["synthetic"] = True
    sections = result["section_status"]
    complete = result["complete"] and sections["technical_analysis"]["status"] == "completed"
    result["complete"] = complete
    has_result = any(stage["status"] in {"completed", "partial"} for name, stage in sections.items()
                     if name in {"companies", "macro", "synthesis", "technical_analysis"})
    status = "completed" if complete else "partial" if has_result else "failed"
    return status, {"report": result, "markdown": render_deep_report(result, snapshot)}


def execute(queue, job_id, lease, provider_factory=SyntheticProvider):
    try:
        mode, snapshot, base = queue.payload(job_id, lease)
        provider = provider_factory(mode)
        if getattr(provider, "summary_only", False) and mode != "summary":
            raise StopWork("summary_only_provider")
        call = VerifiedCall(queue, job_id, lease, mode, provider).call
        if mode == "summary":
            queue.finish(job_id, lease, "completed", summarize(base, call))
        else:
            status, packet = deep_report(snapshot, base, SyntheticMarket(), call)
            queue.finish(job_id, lease, status, packet, "stage_incomplete" if status != "completed" else None)
    except BillingUncertain:
        # in_flight stays set, so finish() marks the ledger
        # uncertain for manual settlement instead of guessing.
        queue.finish(job_id, lease, "failed", reason="billing_unknown")
    except SummaryIncomplete as incomplete:
        # Record which metrics were missing; nothing was saved.
        queue.finish(job_id, lease, "failed", reason=str(incomplete))
    except StopWork as stop:
        # Keep operator-actionable causes distinct in the job
        # detail instead of collapsing them into one label: a
        # tokenizer/input ceiling refusal never reached the
        # provider, and a summary-only refusal means the job kind
        # does not match the configured adapter.
        distinct = {"provider_budget_breach", "input_limit",
                    "tokenizer_unavailable", "summary_only_provider",
                    "output_limit", "billing_unknown"}
        reason = (stop.args[0] if stop.args and stop.args[0] in distinct
                  else "analysis_interrupted")
        queue.finish(job_id, lease, "failed", reason=reason)
    except Exception:
        # Do not print model responses, request bodies or untrusted provider logs.
        queue.finish(job_id, lease, "failed", reason="verification_failed")
