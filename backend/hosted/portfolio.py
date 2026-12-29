"""Validated minimal inputs and an independent, code-only basic report."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
import re
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from broker import value_snapshot
from common import NetworkError
from portfolio_scenarios import ScenarioSettings, calculate_scenarios, scenario_report
from research_render import portfolio_scenario_summary

from .terms import DISCLAIMER

MARKETS = {"KOSPI", "KOSDAQ", "NYSE", "NASDAQ", "AMEX"}
NUMERIC = Annotated[Decimal, Field(gt=0, max_digits=24, decimal_places=10, allow_inf_nan=False)]
PERCENT = Annotated[Decimal, Field(gt=0, le=100, max_digits=14, decimal_places=10, allow_inf_nan=False)]
SCENARIO_SETTINGS = ScenarioSettings(paths=400)
SYNTHETIC_SOURCE = "합성 가격 이력"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Holding(StrictModel):
    symbol: str = Field(min_length=1, max_length=24)
    market: Literal["KOSPI", "KOSDAQ", "NYSE", "NASDAQ", "AMEX"]
    currency: Literal["KRW", "USD"]
    asset_type: Literal["auto", "company", "fund"] = "auto"
    quantity: NUMERIC | None = None
    price: NUMERIC | None = None
    value_krw: NUMERIC | None = None
    weight_pct: PERCENT | None = None

    @model_validator(mode="after")
    def listing(self):
        domestic = self.market in {"KOSPI", "KOSDAQ"}
        pattern = r"[0-9][A-Z0-9]{5}" if domestic else r"[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)*"
        if not re.fullmatch(pattern, self.symbol) or self.currency != ("KRW" if domestic else "USD"):
            raise ValueError("market, symbol and currency must agree")
        return self


class Portfolio(StrictModel):
    basis: Literal["priced", "value", "weight"]
    as_of: date
    fx: NUMERIC | None = None
    positions: list[Holding] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def allocation(self):
        # Valuation dates are Korean calendar dates: judging "future"
        # in UTC rejects a KST-today portfolio every morning.
        if self.as_of > datetime.now(ZoneInfo("Asia/Seoul")).date() or self.as_of < date(1900, 1, 1):
            raise ValueError("invalid valuation date")
        if len({row.symbol for row in self.positions}) != len(self.positions):
            raise ValueError("duplicate symbols")
        required = {"priced": {"quantity", "price"}, "value": {"value_krw"}, "weight": {"weight_pct"}}[self.basis]
        for row in self.positions:
            supplied = {key for key in ("quantity", "price", "value_krw", "weight_pct") if getattr(row, key) is not None}
            if supplied != required:
                raise ValueError("all rows must use the selected basis")
        needs_fx = self.basis == "priced" and any(row.currency == "USD" for row in self.positions)
        if needs_fx != (self.fx is not None):
            raise ValueError("USD/KRW is required only for priced USD holdings")
        if self.basis == "weight" and sum((row.weight_pct for row in self.positions), Decimal()) != 100:
            raise ValueError("the entered weights must total 100%")
        return self

    def freeze(self):
        # The input is a Korean calendar day, also before 09:00 KST.
        at = self.as_of.isoformat() + "T00:00:00+09:00"
        positions = [{"symbol": row.symbol, "name": row.symbol, "market": row.market, "currency": row.currency,
                      "asset_type": row.asset_type, "price_source": "사용자 입력", "price_at": at,
                      "price_quality": "입력 기준일"} for row in self.positions]
        snapshot = {"as_of": at, "valuation_at": at, "holdings_source": "manual", "positions": positions,
                    "scope": "입력한 주식·ETF", "basis": self.basis}
        if self.basis == "priced":
            for item, row in zip(positions, self.positions):
                item.update(quantity=str(row.quantity), price=str(row.price))
            snapshot["fx"] = {"midRate": str(self.fx), "validFrom": at, "source": "사용자 입력"} if self.fx else None
            valued = value_snapshot(snapshot)
            return {**valued, "valuation_at": at}
        total = sum((row.value_krw for row in self.positions), Decimal()) if self.basis == "value" else None
        for item, row in zip(positions, self.positions):
            item["value_krw"] = str(row.value_krw) if row.value_krw is not None else None
            item["weight_pct"] = float(row.value_krw / total * 100 if total is not None else row.weight_pct)
        return {**snapshot, "calculated_equity_value_krw": str(total) if total is not None else None}


def basic_report(snapshot, history_source, at: str):
    positions = snapshot["positions"]
    weights = sorted((row["weight_pct"] for row in positions), reverse=True)
    if snapshot["calculated_equity_value_krw"] is None:
        scenario = scenario_report(snapshot, at, reason="전체 원화 평가금액이 없어 수익률 시나리오를 계산할 수 없습니다.",
                                   settings=SCENARIO_SETTINGS)
    else:
        try:
            histories, fx, source = history_source.scenarios(snapshot, at)
            scenario = calculate_scenarios(snapshot, histories, fx, at, SCENARIO_SETTINGS, trusted_source=source)
        except (NetworkError, TimeoutError, ValueError, OSError, TypeError, KeyError):
            scenario = scenario_report(snapshot, at, reason="시세 또는 환율 이력을 확인할 수 없습니다.",
                                       settings=SCENARIO_SETTINGS)
    return {"as_of": snapshot["as_of"], "report_at": at, "valuation_source": "사용자 입력",
            "total_krw": snapshot["calculated_equity_value_krw"], "position_count": len(positions),
            "top_symbol": max(positions, key=lambda row: row["weight_pct"])["symbol"],
            "top_weight_pct": round(weights[0], 2), "top_three_weight_pct": round(sum(weights[:3]), 2),
            "concentration_hhi": round(sum((weight / 100) ** 2 for weight in weights), 4),
            "scenario": scenario, "synthetic": history_source.synthetic}


def render_report(packet):
    base = packet["basic"]
    total = base["total_krw"] if base["total_krw"] is not None else "—"
    lines = ["# Equity Lens 기본 보고서", "", f"> {DISCLAIMER}", "",
             f"- 평가 기준일 {base['as_of'][:10]}",
             f"- 평가액 {total}원 · {base['valuation_source']}",
             f"- 종목 {base['position_count']}개 · 상위 3종목 {base['top_three_weight_pct']}%",
             f"- 집중도 HHI {base['concentration_hhi']}", ""]
    if base["synthetic"]:
        lines.append("시나리오와 AI 검증에는 합성 자료를 사용했습니다.")
    lines += ["", "| 종목 | 통화 | 평가 원화 | 비중 |", "|---|---|---:|---:|"]
    for row in packet["snapshot"]["positions"]:
        lines.append(f"| {row['symbol']} | {row['currency']} | {row['value_krw'] or '—'} | {row['weight_pct']:.2f}% |")
    lines += ["", *portfolio_scenario_summary({"portfolio_scenarios": base["scenario"]})]
    if packet.get("summary"):
        lines += ["", "## 검증된 요약", "", *["- " + point["text"] for point in packet["summary"]["takeaways"]]]
    if packet.get("deep"):
        lines += ["", "## 심층 분석", "", f"실행 상태 {packet['deep']['status']}", "", packet["deep"]["markdown"]]
    return "\n".join(lines) + "\n"
