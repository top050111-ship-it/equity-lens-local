"""A closed market-data interface and labeled, deterministic synthetic observations."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta
from math import sin

from common import evidence
from price_history import YAHOO_SOURCE
from .portfolio import SYNTHETIC_SOURCE

FIXTURES = {"FAMALPHA": ("NASDAQ", "USD"), "FAMBETA": ("NYSE", "USD"), "010009": ("KOSPI", "KRW")}


class MarketData:
    synthetic = False

    def scenarios(self, snapshot, at):
        return {}, None, YAHOO_SOURCE

    def daily(self, symbol, *, yahoo_symbol):
        return {"status": "missing", "reason": "활성화된 가격 이력 공급처 없음"}


class SyntheticMarket(MarketData):
    synthetic = True

    @staticmethod
    def history(dates, key, currency, fx=False):
        values = [round((1400 if fx else 100 + key) * (1 + i / 300) * (1 + 0.04 * sin(i * (key + 1) / 9)), 6)
                  for i in range(len(dates))]
        return {"status": "ok", "dates": dates, "closes": values, "adjusted_closes": values if not fx else None,
                "volumes": [1000 + i for i in range(len(dates))], "source": SYNTHETIC_SOURCE,
                "currency": currency, "instrument_type": "CURRENCY" if fx else "EQUITY",
                "exchange_timezone": "UTC", "data_points": len(dates), "as_of": dates[-1]}

    def scenarios(self, snapshot, at):
        anchor = date.fromisoformat(at[:10])
        end = anchor.year * 12 + anchor.month - 2
        dates = []
        for index in range(end - 179, end + 1):
            year, month = divmod(index, 12)
            dates.append(date(year, month + 1, monthrange(year, month + 1)[1]).isoformat())
        prices = {row["symbol"]: self.history(dates, 1 + list(FIXTURES).index(row["symbol"]), row["currency"])
                  for row in snapshot["positions"]
                  if FIXTURES.get(row["symbol"]) == (row["market"], row["currency"])}
        return prices, self.history(dates, 1, "KRW", fx=True), SYNTHETIC_SOURCE

    def daily(self, symbol, *, yahoo_symbol, at=None):
        if symbol not in FIXTURES or at is None:
            return super().daily(symbol, yahoo_symbol=yahoo_symbol)
        anchor = date.fromisoformat(at[:10])
        dates = [(anchor - timedelta(days=i)).isoformat() for i in range(95, 0, -1)
                 if (anchor - timedelta(days=i)).weekday() < 5]
        return self.history(dates, 2, FIXTURES[symbol][1])

    def research_bundles(self, positions, at):
        rows = [row for row in positions if FIXTURES.get(row["symbol"]) == (row["market"], row["currency"])]
        sources, dossiers = [], {}
        for row in rows:
            symbol = row["symbol"]
            source = evidence("합성 근거", symbol + " 합성 재무자료",
                              "https://example.test/equity/" + symbol,
                              f"{symbol} revenue=100 {row['currency']}. 가상 자료의 매출과 현금 회수를 비교합니다.",
                              at, kind="financial", symbols=[symbol])
            sources.append(source)
            dossiers[symbol] = {"symbol": symbol, "asset_type": row["asset_type"], "sector": "general",
                                "records": [], "metrics": [], "warnings": [], "source_ids": [source["id"]]}
        macro_source = evidence("합성 근거", "합성 거시 관측", "https://example.test/macro",
                                "가상의 금리 관측 자료이며 실제 데이터 아님", at, kind="indicator")
        return {"sources": sources, "warnings": [], "dossiers": dossiers}, {"sources": [macro_source], "warnings": []}
