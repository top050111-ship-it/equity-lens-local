"""Bounded model adapter for the existing research and evidence-review contracts."""
from __future__ import annotations

import contextlib
import json
from math import ceil
import os
import re
import time
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from agents import EvidenceQuote, EvidenceReview, Finding, Report, ReviewDecision
from evidence_grounding import prohibited_expression_issues
from deep_research import Insight, ResearchDraft, coverage, run_deep_research, validate_deep_result
from research_render import render_deep_report
from portfolio_scenarios import rolling_scenario
from research_runtime import record_section_status, run_technical_agent

from .jobs import StopWork
from .provider import ROLE_OUTPUT_LIMITS, BillingUncertain, Reply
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


# Deadline reserves inside the unchanged job lease (deep 180s /
# summary 30s): collection stops 50s before the deep lease, a model
# call starts only if its full 20s timeout plus the finish reserve
# fits, and rendering/saving keeps the last 15s (deep) / 5s
# (summary). No ceiling is raised; slow work ends partial with the
# reason saved instead of being discarded at the lease.
COLLECTION_RESERVE_SECONDS = 50
FINISH_RESERVE_SECONDS = {"deep": 15, "summary": 5}
MODEL_CALL_SECONDS = 20


class VerifiedCall:
    def __init__(self, queue, job_id, lease, mode, provider,
                 deadline=None, now_fn=time.time):
        self.queue, self.job_id, self.lease = queue, job_id, lease
        self.mode, self.provider = mode, provider
        self.deadline = deadline
        self.now_fn = now_fn

    def call(self, role, body, contract):
        if self.deadline is not None:
            reserve = FINISH_RESERVE_SECONDS.get(self.mode, 15)
            if self.now_fn() + MODEL_CALL_SECONDS + reserve \
                    > self.deadline:
                # Refuse before reservation: no paid call starts
                # that cannot finish and be saved inside the lease.
                raise StopWork("deadline_partial")
        # Per-role output ceilings match the real adapter's caps;
        # the queue additionally enforces the whole-job totals.
        output_limit = ROLE_OUTPUT_LIMITS.get(role, 1400)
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
        reply = self.provider.complete(role, body, schema, output_limit, seconds=MODEL_CALL_SECONDS)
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


_SOURCE_FIELDS = ("id", "provider", "title", "url", "kind", "content",
                  "observed_at", "symbols", "primary", "content_scope",
                  "event_key", "period_end", "observation_period")


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}$")
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,19}$")
_MARKETS = frozenset({"KOSPI", "KOSDAQ", "NYSE", "NASDAQ", "AMEX"})
_CURRENCIES = frozenset({"KRW", "USD"})
_SENSITIVE_TEXT = re.compile(
    r"[\w.+-]+@[\w-]+\.[\w.-]+|crtfc_key|api[_-]?key|authorization|"
    r"bearer\s|account_id|quantity|value_krw|weight_pct", re.I)
# Holdings figures in Korean prose ("비중 55.5% 수량 777주 평가액 888원").
# Applied ONLY to derived fields (warnings, questions, observations,
# findings, review items): public filing/source text legitimately
# carries 비중/수량 figures and must not be blocked, but a derived
# field naming the owner's own weight/quantity/value next to a number
# is dropped as defense in depth. A bare keyword with no figure
# ("비중이 큰 종목부터", "수량 기준일") still passes.
_DERIVED_HOLDINGS = re.compile(
    r"(비중|수량|평가액|평가금액|보유량|보유\s*수량|잔고|평단가?|매입금액|"
    r"투자원금)\s*(은|는|이|가|:|=)?\s*[-+]?\d[\d,]*(\.\d+)?"
    r"|\d[\d,]*(\.\d+)?\s*%\s*(의\s*)?비중"
    r"|\d[\d,]*\s*(주|원)\s*(을|를)?\s*보유"
    r"|\b(weight|shares?|balance)\b[^0-9]{0,12}\d", re.I)


def _clean_text(value, limit):
    if not isinstance(value, str):
        return None
    text = "".join(char for char in value
                   if char in "\n\t" or ord(char) >= 32)
    text = text.strip()[:limit]
    if not text or _SENSITIVE_TEXT.search(text):
        return None
    return text


def _clean_derived_text(value, limit):
    """Derived (non-source) text: also drop holdings figures."""
    text = _clean_text(value, limit)
    if text is None or _DERIVED_HOLDINGS.search(text):
        return None
    return text


def _clean_ids(value, allowed, limit=40):
    if not isinstance(value, list):
        return []
    result = []
    for item in value[:limit * 2]:
        if (isinstance(item, str) and _ID_RE.fullmatch(item)
                and item in allowed and item not in result):
            result.append(item)
            if len(result) >= limit:
                break
    return result


def _safe_input(payload):
    """Allowlisted model input: public evidence, never account data.

    Positions carry symbol/market/currency only -- no quantity,
    value, weight, email or account id ever reaches the provider.
    Every forwarded structure is rebuilt field by field with type,
    length and content limits: source_groups may name only the
    portfolio/macro groups and ids present in the forwarded
    sources, warnings/questions/findings are bounded clean text,
    and anything carrying an email or credential/account marker is
    dropped rather than forwarded.
    """
    if not isinstance(payload, dict):
        return {"positions": [], "sources": []}
    positions = []
    for row in payload.get("positions", [])[:8] \
            if isinstance(payload.get("positions"), list) else []:
        if not isinstance(row, dict):
            continue
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not _SYMBOL_RE.fullmatch(symbol):
            continue
        position = {"symbol": symbol}
        if row.get("market") in _MARKETS:
            position["market"] = row["market"]
        if row.get("currency") in _CURRENCIES:
            position["currency"] = row["currency"]
        positions.append(position)
    sources = []
    raw_sources = payload.get("sources") \
        if isinstance(payload.get("sources"), list) else []
    for source in raw_sources[:DEEP_SOURCES]:
        if not isinstance(source, dict):
            continue
        source_id = source.get("id")
        if not isinstance(source_id, str) \
                or not _ID_RE.fullmatch(source_id):
            continue
        clean = {"id": source_id}
        for key in _SOURCE_FIELDS[1:]:
            value = source.get(key)
            if key == "symbols":
                if isinstance(value, list):
                    clean[key] = [item for item in value[:8]
                                  if isinstance(item, str)
                                  and _SYMBOL_RE.fullmatch(item)]
            elif key == "primary":
                if isinstance(value, bool):
                    clean[key] = value
            elif key == "content":
                text = _clean_text(value, 6000)
                if text is not None:
                    clean[key] = text
            else:
                text = _clean_text(value, 500)
                if text is not None:
                    clean[key] = text
        sources.append(clean)
    data = {"positions": positions, "sources": sources}
    allowed_ids = {source["id"] for source in sources}
    for key in ("as_of", "asset_type", "sector", "coverage", "scope"):
        text = _clean_derived_text(payload.get(key), 300)
        if text is not None:
            data[key] = text
    if isinstance(payload.get("sector_questions"), list):
        questions = [_clean_derived_text(question, 300)
                     for question in payload["sector_questions"][:8]]
        data["sector_questions"] = [q for q in questions if q]
    if isinstance(payload.get("observation_choices"), list):
        choices = []
        for row in payload["observation_choices"][:40]:
            if not isinstance(row, dict):
                continue
            choice = {}
            for key in ("observation_id", "evidence_id"):
                if isinstance(row.get(key), str) \
                        and _ID_RE.fullmatch(row[key]):
                    choice[key] = row[key]
            text = _clean_derived_text(row.get("text"), 1000)
            if text is not None:
                choice["text"] = text
            if choice.get("evidence_id") in allowed_ids and text:
                choices.append(choice)
        data["observation_choices"] = choices
    if isinstance(payload.get("warnings"), list):
        warnings = [_clean_derived_text(warning, 300)
                    for warning in payload["warnings"][:10]]
        data["warnings"] = [warning for warning in warnings if warning]
    for key in ("portfolio_agent", "macro_agent"):
        agent = payload.get(key)
        if isinstance(agent, dict) and isinstance(
                agent.get("findings"), list):
            findings = []
            for row in agent["findings"][:4]:
                if not isinstance(row, dict):
                    continue
                finding = {}
                for field in ("subject", "claim", "kind",
                              "counterpoint", "revisit_when"):
                    text = _clean_derived_text(row.get(field), 1000)
                    if text is not None:
                        finding[field] = text
                finding["evidence_ids"] = _clean_ids(
                    row.get("evidence_ids"), allowed_ids, limit=8)
                if finding["evidence_ids"]:
                    findings.append(finding)
            data[key] = {"findings": findings}
    groups = payload.get("source_groups")
    if isinstance(groups, dict):
        data["source_groups"] = {
            key: _clean_ids(groups.get(key), allowed_ids)
            for key in ("portfolio", "macro") if key in groups}
    if isinstance(payload.get("items"), list):
        items = []
        for row in payload["items"][:14]:
            if not isinstance(row, dict):
                continue
            item = {}
            if isinstance(row.get("item_id"), str) \
                    and _ID_RE.fullmatch(row["item_id"]):
                item["item_id"] = row["item_id"]
            item["evidence_ids"] = _clean_ids(
                row.get("evidence_ids"), allowed_ids, limit=8)
            for field in ("claim", "assessment"):
                text = _clean_derived_text(row.get(field), 1000)
                if text is not None:
                    item[field] = text
            if item.get("item_id") and item["evidence_ids"]:
                items.append(item)
        data["items"] = items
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


DEADLINE_REASON = ("작업 마감(180초 임대) 안에 수집·분석을 마치지 못해 "
                   "확보된 출처만으로 부분 완료했습니다 [deadline_partial].")


# Human-readable partial reasons for every StopWork refusal a model
# stage can absorb. A refusal between the model-call reserve
# (lease-35s) and the price deadline (lease-15s) used to surface only
# as "[StopWork]": the stage kept the packet but the deadline/quota
# cause never reached partial_reasons or the markdown. Stage handlers
# now preserve the machine code as failure_code (agents.error_code),
# and _merge_stop_work_reasons folds the named cause into the packet
# regardless of where the clock stands when the packet is finished.
STOP_WORK_REASONS = {
    "deadline_partial": DEADLINE_REASON,
    "call_limit": ("모델 호출 상한·사용량 쿼터·임대 조건으로 추가 모델 "
                   "호출이 거부되어 부분 완료했습니다 [call_limit]."),
    "output_limit": ("모델 출력 상한으로 호출이 거부되어 부분 "
                     "완료했습니다 [output_limit]."),
    "input_limit": ("모델 입력 상한으로 호출이 거부되어 부분 "
                    "완료했습니다 [input_limit]."),
    "tokenizer_unavailable": ("토크나이저를 사용할 수 없어 모델 호출이 "
                              "거부되어 부분 완료했습니다 "
                              "[tokenizer_unavailable]."),
    "data_unavailable": ("저장 데이터를 복호화할 수 없어 호출이 "
                         "시작되지 않았습니다 [data_unavailable]."),
    "byok_key_required": ("등록된 개인 API 키가 없어 호출이 "
                          "시작되지 않았습니다 [byok_key_required]."),
    "provider_not_configured": ("모델 제공자가 설정되지 않아 호출이 "
                                "거부되어 부분 완료했습니다 "
                                "[provider_not_configured]."),
    "unsupported_role": ("지원하지 않는 분석 역할이라 모델 호출이 "
                         "거부되어 부분 완료했습니다 [unsupported_role]."),
    "summary_only_provider": ("요약 전용 제공자라 심층 호출이 거부되어 "
                              "부분 완료했습니다 [summary_only_provider]."),
    "billing_unknown": ("정산이 확정되지 않은 호출이 있어 추가 모델 "
                        "호출이 거부되어 부분 완료했습니다 "
                        "[billing_unknown]."),
    "usage_unconfirmed": ("모델 사용량이 확정되지 않아 추가 호출이 "
                          "거부되어 부분 완료했습니다 "
                          "[usage_unconfirmed]."),
    "provider_budget_breach": ("제공자 예산 상한을 넘어 모델 호출이 "
                               "중단되어 부분 완료했습니다 "
                               "[provider_budget_breach]."),
    "analysis_unavailable": ("분석을 실행할 수 없는 상태라 모델 호출이 "
                             "거부되어 부분 완료했습니다 "
                             "[analysis_unavailable]."),
    "lease_lost": ("작업 임대를 잃어 모델 호출이 중단되어 부분 "
                   "완료했습니다 [lease_lost]."),
}


def _merge_stop_work_reasons(result):
    """Name absorbed StopWork refusals in partial_reasons/markdown.

    Scans stage and per-company failure codes (the aggregate
    portfolio/synthesis stages drop theirs, so companies and the
    macro stage are the carriers). Idempotent: a reason already
    present is not duplicated.
    """
    codes = []
    for key in ("portfolio", "macro", "synthesis"):
        stage = result.get(key)
        if isinstance(stage, dict) and stage.get("failure_code"):
            codes.append(stage["failure_code"])
    deep = result.get("research_v2")
    if isinstance(deep, dict):
        for company in deep.get("companies", []):
            if not isinstance(company, dict):
                continue
            for key in ("failure_code", "macro_failure_code"):
                if company.get(key):
                    codes.append(company[key])
    for code in dict.fromkeys(codes):
        reason = STOP_WORK_REASONS.get(code)
        if reason is None:
            continue
        result.setdefault("partial_reasons", [])
        result.setdefault("missing_items", [])
        if reason not in result["partial_reasons"]:
            result["partial_reasons"].append(reason)
            result["missing_items"].append(
                {"section": "deadline" if code == "deadline_partial"
                 else "model_call", "reason": reason})
        result["warnings"] = list(dict.fromkeys(
            result.get("warnings", []) + [reason]))
        result["complete"] = False
        result["report_status"] = "partial"
    return result


def _deadline_partial_result(snapshot, portfolio, macro, reason):
    """Partial packet from whatever was collected before the deadline.

    No model stage is invented: companies keep their records,
    metrics, warnings and source ids with failed status, and the
    deadline reason is a first-class partial reason on screen.
    """
    from agents import checked_sources, failure
    from common import now as _now
    try:
        sources = checked_sources(
            portfolio.get("sources", []) + macro.get("sources", []))
    except Exception:
        sources = []
    source_ids = {source["id"] for source in sources}
    dossiers = portfolio.get("dossiers", {})
    companies = []
    for row in snapshot["positions"]:
        symbol = row["symbol"]
        dossier = dossiers.get(symbol, {})
        records = [record for record in dossier.get("records", [])
                   if record.get("evidence_id") in source_ids]
        metrics = [metric for metric in dossier.get("metrics", [])
                   if metric.get("evidence_id") in source_ids]
        company = {
            "symbol": symbol,
            "asset_type": dossier.get("asset_type", "company"),
            "sector": dossier.get("sector", "general"),
            "status": "failed", "macro_status": "failed",
            "insights": [], "macro_links": [], "macro_audit": [],
            "macro_warnings": [reason],
            "quality_audit": [],
            "records": records, "metrics": metrics,
            "warnings": list(dossier.get("warnings", [])) + [reason],
            "source_ids": [item for item in dossier.get("source_ids", [])
                           if item in source_ids],
            "source_budget": {"selected": 0,
                              "available": len(sources),
                              "omitted": len(sources)},
        }
        company["coverage"] = coverage(
            {**dossier, "records": records}, [])
        companies.append(company)
    stage = failure(reason, code="deadline_partial")
    warnings = list(dict.fromkeys(
        portfolio.get("warnings", []) + macro.get("warnings", [])
        + [reason]))
    result = {
        "portfolio": stage, "macro": failure(reason,
                                            code="deadline_partial"),
        "synthesis": failure(reason, code="deadline_partial"),
        "sources": sources, "warnings": warnings,
        "created_at": _now(), "complete": False,
        "technical_analysis": {
            row["symbol"]: {"status": "missing", "reason": reason}
            for row in snapshot["positions"]},
        "price_history_status": {
            row["symbol"]: {"status": "missing",
                            "symbol": row["symbol"],
                            "yahoo_symbol": row["symbol"],
                            "data_points": 0, "as_of": None,
                            "cached": False, "attempts": 0,
                            "reason": reason}
            for row in snapshot["positions"]},
        "research_v2": {
            "version": "2.0-research", "companies": companies,
            "macro_source_budget": {"available": len(macro.get(
                "sources", [])), "selected": 0,
                "omitted": len(macro.get("sources", []))},
            "source_groups": {
                "portfolio": [source["id"] for source in
                              portfolio.get("sources", [])
                              if source["id"] in source_ids],
                "macro": [source["id"] for source in
                          macro.get("sources", [])
                          if source["id"] in source_ids]},
            "observation_contract": "code-selected-v2-compact",
            "macro_observations": [], "macro_analyzed_source_ids": [],
            "quality": {"companies": len(companies),
                        "verified_companies": 0,
                        "linked_companies": 0,
                        "accepted_insights": 0,
                        "reviewed_insights": 0},
            "limits": ["작업 마감으로 모델 분석을 완료하지 못했습니다.",
                       "확보된 공개 출처와 부분 완료 사유만 보존합니다."],
        },
    }
    record_section_status(result, portfolio, macro)
    if reason not in result["partial_reasons"]:
        result["partial_reasons"].append(reason)
        result["missing_items"].append(
            {"section": "deadline", "reason": reason})
    result["complete"] = False
    result["report_status"] = "partial"
    return result


def _supported_kwargs(func, kwargs):
    """Only the kwargs ``func`` declares (all of them on **kwargs).

    Signature inspection, never a blanket TypeError retry: a
    TypeError raised *inside* collection must surface as itself,
    not trigger a second collection that silently drops
    ``data_keys`` and re-collects on the operator path.
    """
    from inspect import Parameter, signature
    try:
        parameters = signature(func).parameters
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(parameter.kind is Parameter.VAR_KEYWORD
           for parameter in parameters.values()):
        return dict(kwargs)
    return {name: value for name, value in kwargs.items()
            if name in parameters}


def deep_report(snapshot, base, market, call, deadline=None,
                now_fn=time.time, data_keys=None,
                data_key_failures=()):
    at = base["report_at"]
    collection_deadline = (None if deadline is None else
                           deadline - COLLECTION_RESERVE_SECONDS)
    # A market double without the newer parameters simply does
    # not receive them; the real markets declare all three, so
    # data_keys always reach collection exactly once.
    portfolio, macro = market.research_bundles(
        snapshot["positions"], at,
        **_supported_kwargs(market.research_bundles, {
            "deadline": collection_deadline,
            "data_keys": data_keys,
            "data_key_failures": data_key_failures}))
    model = HostedResearchModel(call)
    positions = {row["symbol"]: row for row in snapshot["positions"]}
    price_deadline = (None if deadline is None else
                      deadline - FINISH_RESERVE_SECONDS["deep"])

    def daily(symbol, *, yahoo_symbol):
        row = positions.get(symbol, {})
        return market.daily(
            symbol, yahoo_symbol=yahoo_symbol, at=at,
            **_supported_kwargs(market.daily, {
                "market": row.get("market"),
                "asset_type": row.get("asset_type"),
                "deadline": price_deadline}))

    # The legacy progress output includes tickers. The hosted worker logs only job state.
    try:
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
            if deadline is not None and now_fn() >= price_deadline:
                result = _deadline_partial_result(
                    snapshot, portfolio, macro, DEADLINE_REASON)
            else:
                result = run_deep_research(
                    model, snapshot, portfolio, macro)
                if deadline is not None and now_fn() >= price_deadline:
                    # Model stages already refused new calls past
                    # the reserve; keep their packet, name the
                    # deadline, and skip price collection.
                    partial = _deadline_partial_result(
                        snapshot, portfolio, macro, DEADLINE_REASON)
                    for key in ("technical_analysis",
                                "price_history_status"):
                        result[key] = partial[key]
                    result["warnings"] = list(dict.fromkeys(
                        result.get("warnings", []) + [DEADLINE_REASON]))
                    record_section_status(result, portfolio, macro)
                    if DEADLINE_REASON not in result["partial_reasons"]:
                        result["partial_reasons"].append(DEADLINE_REASON)
                        result["missing_items"].append(
                            {"section": "deadline",
                             "reason": DEADLINE_REASON})
                    result["complete"] = False
                    result["report_status"] = "partial"
                    _merge_stop_work_reasons(result)
                else:
                    result.update(run_technical_agent(
                        snapshot, result["sources"],
                        price_history_fn=daily))
                    record_section_status(result, portfolio, macro)
                    # A refusal absorbed by a stage (deadline reserve,
                    # call/quota ceiling, ...) names itself here even
                    # when the price deadline has not been reached.
                    _merge_stop_work_reasons(result)
    except StopWork as stop:
        if not stop.args or stop.args[0] != "deadline_partial":
            raise
        result = _deadline_partial_result(
            snapshot, portfolio, macro, DEADLINE_REASON)
    if (scenario := rolling_scenario(base.get("scenario"))) is not None:
        result["portfolio_scenarios"] = scenario
    validate_deep_result(result["research_v2"], {source["id"] for source in result["sources"]})
    # Honest provenance: synthetic only when the market actually
    # served fixtures; real-source reports must not claim either
    # direction falsely.
    result["synthetic"] = bool(getattr(market, "synthetic", False))
    sections = result["section_status"]
    complete = result["complete"] and sections["technical_analysis"]["status"] == "completed"
    if deadline is not None and now_fn() >= deadline:
        complete = False
    result["complete"] = complete
    has_result = any(stage["status"] in {"completed", "partial"} for name, stage in sections.items()
                     if name in {"companies", "macro", "synthesis", "technical_analysis"})
    # Even when no stage verified, collected sources and the
    # partial reasons are a result the owner must see (which source
    # failed and why), so save it as partial instead of discarding
    # the packet behind a bare stage_incomplete label.
    if not has_result and (result["sources"]
                           or result.get("partial_reasons")):
        has_result = True
    status = "completed" if complete else "partial" if has_result else "failed"
    from portfolio_review import attach_portfolio_review
    attach_portfolio_review(result, snapshot)
    return status, {"report": result, "markdown": render_deep_report(result, snapshot)}


def execute(queue, job_id, lease, provider_factory=SyntheticProvider,
            market=None, now_fn=time.time):
    try:
        mode, snapshot, base = queue.payload(job_id, lease)
        lease_until = getattr(queue, "lease_until", None)
        deadline = lease_until(job_id, lease) if lease_until else None
        funding_key = getattr(queue, "funding_key", None)
        funding, byok_key = funding_key(job_id, lease) \
            if funding_key else ("operator", None)
        # Factories that understand funding opt in explicitly via
        # ``accepts_funding`` (worker: BYOK key selection); legacy
        # one-argument factories and the synthetic provider keep
        # working unchanged. Arity sniffing would misread test
        # factories with defaulted parameters as funding-aware.
        provider = provider_factory(mode, funding, byok_key) \
            if getattr(provider_factory, "accepts_funding", False) \
            else provider_factory(mode)
        if getattr(provider, "summary_only", False) and mode != "summary":
            raise StopWork("summary_only_provider")
        call = VerifiedCall(queue, job_id, lease, mode, provider,
                            deadline=deadline, now_fn=now_fn).call
        if mode == "summary":
            queue.finish(job_id, lease, "completed", summarize(base, call))
        else:
            effective_market = market or SyntheticMarket()
            # Data BYOK keys are decrypted only for deep
            # collection, only for this job's owner (jobs.data_keys
            # enforces the lease and the feature gate) -- and
            # never for the synthetic market, which cannot use
            # them: local mode must not decrypt a live credential
            # just to discard it.
            data_keys_fn = getattr(queue, "data_keys", None)
            if data_keys_fn and not getattr(
                    effective_market, "synthetic", False):
                data_keys, data_key_failures = data_keys_fn(
                    job_id, lease)
            else:
                data_keys, data_key_failures = None, ()
            # Each job collects and analyses independently: the
            # shared cache holds public originals only, and a deep
            # result is never reused across accounts.
            status, packet = deep_report(
                snapshot, base, effective_market, call,
                deadline=deadline, now_fn=now_fn,
                data_keys=data_keys,
                data_key_failures=data_key_failures)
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
        # does not match the configured adapter. Every code with a
        # human partial reason stays distinct -- including
        # lease_lost, usage_unconfirmed and analysis_unavailable --
        # so this set cannot drift from STOP_WORK_REASONS again.
        distinct = STOP_WORK_REASONS.keys()
        reason = (stop.args[0] if stop.args and stop.args[0] in distinct
                  else "analysis_interrupted")
        queue.finish(job_id, lease, "failed", reason=reason)
    except Exception:
        # Do not print model responses, request bodies or untrusted provider logs.
        queue.finish(job_id, lease, "failed", reason="verification_failed")
