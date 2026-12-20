"""Completed-session policy: a partial intraday bar is never a close.

Synthetic payloads only, with an injected clock. 2026-12-18 is a
Friday, 2026-12-21 the next Monday, in both exchange timezones.
"""
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from common import NetworkError
from market_sessions import NEW_YORK, SEOUL, current_session, last_completed_session
from price_history import PriceHistoryUnavailable, get_price_history
from price_history_sources import fetch_nasdaq, fetch_naver, fetch_naver_us, read_import
from technical_analysis import analyze_technical

FRIDAY = date(2026, 12, 18)
MONDAY = date(2026, 12, 21)


def epoch(day, hour, minute, zone_name):
    return datetime.combine(day, time(hour, minute), ZoneInfo(zone_name)).timestamp()


def weekdays_ending(end, count):
    days = []
    day = end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return list(reversed(days))


def yahoo_chart(days, closes, volumes, zone_name=NEW_YORK):
    return {"chart": {"result": [{
        "meta": {"exchangeTimezoneName": zone_name, "currency": "USD", "instrumentType": "EQUITY"},
        "timestamp": [epoch(day, 9, 30, zone_name) for day in days],
        "indicators": {"quote": [{"close": closes, "volume": volumes}]},
    }]}}


class SessionBoundTests(TestCase):
    def test_seoul_bound_uses_1530_close(self):
        self.assertEqual(last_completed_session(SEOUL, epoch(MONDAY, 10, 0, SEOUL)), FRIDAY)
        self.assertEqual(current_session(SEOUL, epoch(MONDAY, 10, 0, SEOUL)), MONDAY)
        self.assertEqual(last_completed_session(SEOUL, epoch(MONDAY, 15, 29, SEOUL)), FRIDAY)
        self.assertEqual(last_completed_session(SEOUL, epoch(MONDAY, 15, 30, SEOUL)), MONDAY)
        self.assertIsNone(current_session(SEOUL, epoch(MONDAY, 15, 30, SEOUL)))

    def test_new_york_bound_uses_1600_close_and_skips_weekend(self):
        self.assertEqual(last_completed_session(NEW_YORK, epoch(MONDAY, 15, 59, NEW_YORK)), FRIDAY)
        self.assertEqual(last_completed_session(NEW_YORK, epoch(MONDAY, 16, 0, NEW_YORK)), MONDAY)
        saturday = date(2026, 12, 19)
        self.assertEqual(last_completed_session(NEW_YORK, epoch(saturday, 23, 0, NEW_YORK)), FRIDAY)
        self.assertIsNone(current_session(NEW_YORK, epoch(saturday, 12, 0, NEW_YORK)))
        # Pre-open Monday still belongs to Friday's completed session.
        self.assertEqual(last_completed_session(NEW_YORK, epoch(MONDAY, 4, 0, NEW_YORK)), FRIDAY)


class YahooPartialBarTests(TestCase):
    def setUp(self):
        self.days = weekdays_ending(FRIDAY, 30)
        self.closes = [100.0 + i * 0.1 for i in range(30)]
        self.volumes = [1000.0] * 30

    def test_intraday_partial_bar_excluded_from_series_and_indicators(self):
        # The partial Monday bar has an extreme price and volume; if it
        # were adopted, the volume ratio would signal a surge.
        chart = yahoo_chart(self.days + [MONDAY], self.closes + [200.0],
                            self.volumes + [100000.0])
        with TemporaryDirectory() as directory:
            result = get_price_history("ACME", cache_dir=directory,
                                       fetch=Mock(return_value=chart),
                                       now=epoch(MONDAY, 11, 0, NEW_YORK))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["dates"][-1], FRIDAY.isoformat())
        self.assertEqual(result["as_of"], FRIDAY.isoformat())
        self.assertEqual(result["partial_session_excluded"], MONDAY.isoformat())
        self.assertEqual(result["complete_through"], FRIDAY.isoformat())
        technical = analyze_technical("ACME", result["closes"], result["volumes"], result["dates"])
        self.assertEqual(technical["indicators"]["volume"]["volume_ratio"], 1.0)
        self.assertFalse(any(signal["indicator"] == "volume" for signal in technical["signals"]))

    def test_cache_does_not_freeze_partial_and_final_close_replaces_it(self):
        intraday = yahoo_chart(self.days + [MONDAY], self.closes + [200.0],
                               self.volumes + [100000.0])
        final = yahoo_chart(self.days + [MONDAY], self.closes + [110.0],
                            self.volumes + [1200.0])
        fetch = Mock(side_effect=[intraday, final])
        with TemporaryDirectory() as directory:
            first = get_price_history("ACME", cache_dir=directory, fetch=fetch,
                                      now=epoch(MONDAY, 11, 0, NEW_YORK))
            # The cache record itself must not contain the partial bar.
            record = json.loads(next(Path(directory).glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(record["dates"][-1], FRIDAY.isoformat())
            self.assertEqual(record["complete_through"], FRIDAY.isoformat())
            # Still intraday: the cache may serve the completed series.
            again = get_price_history("ACME", cache_dir=directory, fetch=fetch,
                                      now=epoch(MONDAY, 12, 0, NEW_YORK))
            self.assertTrue(again["cached"])
            self.assertEqual(again["partial_session_excluded"], MONDAY.isoformat())
            # After the close the same cache must not hide the final
            # close until the 24h TTL expires: it refetches and the
            # completed Monday bar replaces the excluded partial.
            after_close = get_price_history("ACME", cache_dir=directory, fetch=fetch,
                                            now=epoch(MONDAY, 16, 30, NEW_YORK))
            self.assertFalse(after_close["cached"])
            self.assertEqual(after_close["dates"][-1], MONDAY.isoformat())
            self.assertEqual(after_close["closes"][-1], 110.0)
            self.assertNotIn("partial_session_excluded", after_close)
            # Next morning pre-open the final close is served from cache.
            next_day = get_price_history("ACME", cache_dir=directory, fetch=fetch,
                                         now=epoch(date(2026, 12, 22), 8, 0, NEW_YORK))
            self.assertTrue(next_day["cached"])
            self.assertEqual(next_day["closes"][-1], 110.0)
        self.assertEqual(fetch.call_count, 2)

    def test_legacy_cache_record_is_not_read(self):
        chart = yahoo_chart(self.days, self.closes, self.volumes)
        fetch = Mock(return_value=chart)
        with TemporaryDirectory() as directory:
            get_price_history("ACME", cache_dir=directory, fetch=fetch,
                              now=epoch(MONDAY, 11, 0, NEW_YORK))
            path = next(Path(directory).glob("*.json"))
            record = json.loads(path.read_text(encoding="utf-8"))
            record["version"] = 3  # pre-policy records may freeze a partial bar
            path.write_text(json.dumps(record), encoding="utf-8")
            result = get_price_history("ACME", cache_dir=directory, fetch=fetch,
                                       now=epoch(MONDAY, 12, 0, NEW_YORK))
            self.assertFalse(result["cached"])
        self.assertEqual(fetch.call_count, 2)


class ProviderConsistencyTests(TestCase):
    """Every provider excludes the same still-open session, explicitly."""

    def test_naver_kr_excludes_partial_until_1530_seoul(self):
        xml = ('<?xml version="1.0" encoding="euc-kr"?><protocol>'
               '<chartdata symbol="005930" name="fixture">'
               '<item data="20261218|70000|72000|69000|71000|1000"/>'
               '<item data="20261221|99000|99000|99000|99000|10"/>'
               '</chartdata></protocol>').encode("cp949")
        with patch("price_history_sources.request", return_value=xml):
            intraday = fetch_naver("005930.KS", 5, now=epoch(MONDAY, 10, 0, SEOUL))
            after_close = fetch_naver("005930.KS", 5, now=epoch(MONDAY, 16, 0, SEOUL))
        self.assertEqual(intraday["dates"], [FRIDAY.isoformat()])
        self.assertEqual(intraday["partial_session_excluded"], MONDAY.isoformat())
        self.assertEqual(after_close["dates"], [FRIDAY.isoformat(), MONDAY.isoformat()])
        self.assertIsNone(after_close["partial_session_excluded"])

    def test_nasdaq_excludes_partial_until_1600_new_york(self):
        payload = {"data": {"symbol": "ACME", "tradesTable": {"rows": [
            {"date": "12/21/2026", "close": "$200.00", "volume": "10"},
            {"date": "12/18/2026", "close": "$100.00", "volume": "1,000"},
        ]}}}
        with patch("price_history_sources.request", return_value=payload):
            intraday = fetch_nasdaq("ACME", "company", 5, now=epoch(MONDAY, 11, 0, NEW_YORK))
            after_close = fetch_nasdaq("ACME", "company", 5, now=epoch(MONDAY, 16, 30, NEW_YORK))
        self.assertEqual(intraday["dates"], [FRIDAY.isoformat()])
        self.assertEqual(intraday["partial_session_excluded"], MONDAY.isoformat())
        self.assertEqual(after_close["dates"], [FRIDAY.isoformat(), MONDAY.isoformat()])

    def test_naver_us_excludes_partial_until_1600_new_york(self):
        rows = [
            {"localDate": "20261218", "closePrice": 100, "accumulatedTradingVolume": 1000},
            {"localDate": "20261221", "closePrice": 200, "accumulatedTradingVolume": 10},
        ]
        with patch("price_history_sources.request", return_value=rows):
            intraday = fetch_naver_us("ACME", "NASDAQ", 5, now=epoch(MONDAY, 11, 0, NEW_YORK))
            after_close = fetch_naver_us("ACME", "NASDAQ", 5, now=epoch(MONDAY, 16, 30, NEW_YORK))
        self.assertEqual(intraday["dates"], [FRIDAY.isoformat()])
        self.assertEqual(intraday["partial_session_excluded"], MONDAY.isoformat())
        self.assertEqual(after_close["dates"], [FRIDAY.isoformat(), MONDAY.isoformat()])

    def test_csv_import_excludes_same_day_intraday_row(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "005930.csv"
            path.write_text("date,close,volume\n2026-12-18,71000,1000\n2026-12-21,99000,10\n",
                            encoding="utf-8")
            series = read_import(path, FRIDAY, MONDAY)
        self.assertEqual(series["dates"], [FRIDAY.isoformat()])
        self.assertEqual(series["partial_session_excluded"], MONDAY.isoformat())

    def test_csv_fallback_path_applies_the_same_policy(self):
        with TemporaryDirectory() as directory:
            imports = Path(directory) / "imports"
            imports.mkdir()
            (imports / "005930.csv").write_text(
                "date,close,volume\n2026-12-18,71000,1000\n2026-12-21,99000,10\n",
                encoding="utf-8")
            with patch("price_history.fetch_alternate", side_effect=NetworkError(403)):
                result = get_price_history(
                    "005930", yahoo_symbol="005930.KS", market="KOSPI",
                    cache_dir=directory, import_dir=imports,
                    fetch=Mock(side_effect=PriceHistoryUnavailable("HTTP 429")),
                    now=epoch(MONDAY, 10, 0, SEOUL))
        self.assertEqual(result["source"], "사용자 CSV")
        self.assertEqual(result["dates"], [FRIDAY.isoformat()])
        self.assertEqual(result["partial_session_excluded"], MONDAY.isoformat())


class PartialBarIndicatorTests(TestCase):
    def test_volume_signal_suppressed_when_last_bar_is_partial(self):
        days = weekdays_ending(MONDAY, 30)
        closes = [100.0] * 30
        volumes = [1000.0] * 29 + [10.0]  # partial day: structurally tiny volume
        dates = [day.isoformat() for day in days]
        flagged = analyze_technical("ACME", closes, volumes, dates, last_bar_partial=True)
        self.assertIsNone(flagged["indicators"]["volume"]["volume_ratio"])
        self.assertFalse(any(signal["indicator"] == "volume" for signal in flagged["signals"]))
        self.assertTrue(any("부분봉" in warning for warning in flagged["warnings"]))
        # Without the flag the same data would emit a subdued-volume
        # observation, which is exactly the distortion being suppressed.
        unflagged = analyze_technical("ACME", closes, volumes, dates)
        self.assertTrue(any(signal["indicator"] == "volume" for signal in unflagged["signals"]))
