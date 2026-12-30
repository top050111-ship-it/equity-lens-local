"""Completed-session policy: a partial intraday bar is never a close.

Synthetic payloads only, with an injected clock. 2026-12-18 is a
Friday, 2026-12-21 the next Monday, in both exchange timezones.
"""
import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from common import NetworkError
from market_sessions import LONDON_FX, NEW_YORK, SEOUL, current_session, last_completed_session, session_close_epoch
from price_history import FX_SYMBOL, FX_CACHE_VERSION, PriceHistoryUnavailable, get_price_history, parse_yahoo_chart
from portfolio_scenarios import _month_end_levels
from price_history_sources import (fetch_nasdaq, fetch_naver, fetch_naver_us,
                                   read_import, reset_channel_circuits)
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


def yahoo_chart_meta(days, closes, volumes, meta_zone, *,
                     timestamp_zone=NEW_YORK, currency="USD"):
    """Yahoo payload whose meta zone may lie about the listing.

    Timestamps stay at the real exchange open (``timestamp_zone``);
    only ``exchangeTimezoneName`` claims ``meta_zone``.
    """
    return {"chart": {"result": [{
        "meta": {"exchangeTimezoneName": meta_zone, "currency": currency,
                 "instrumentType": "EQUITY"},
        "timestamp": [epoch(day, 9, 30, timestamp_zone) for day in days],
        "indicators": {"quote": [{"close": closes, "volume": volumes}]},
    }]}}


def yahoo_fx_chart(days, closes):
    """Yahoo FX daily candles are numbered by London calendar day."""
    return {"chart": {"result": [{
        "meta": {"exchangeTimezoneName": LONDON_FX, "currency": "KRW",
                 "instrumentType": "CURRENCY", "symbol": FX_SYMBOL},
        "timestamp": [epoch(day, 0, 0, LONDON_FX) for day in days],
        "indicators": {"quote": [{"close": closes}]},
    }]}}


class FXDailySessionTests(TestCase):
    def test_month_end_fx_does_not_take_next_months_candle(self):
        # The Jan 1 candle is complete by Jan 2; it still must NOT
        # be relabelled Dec 31 or contaminate the previous month.
        days = [date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 2)]
        with TemporaryDirectory() as directory:
            result = get_price_history(
                FX_SYMBOL, cache_dir=directory,
                fetch=Mock(return_value=yahoo_fx_chart(days, [1300, 1500, 1600])),
                now=epoch(days[-1], 12, 0, LONDON_FX))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["exchange_timezone"], LONDON_FX)
        self.assertEqual(result["dates"], ["2025-12-31", "2026-01-01"])
        self.assertEqual(result["partial_session_excluded"], "2026-01-02")
        levels = _month_end_levels(result, "closes", date(2026, 1, 1))
        self.assertEqual(list(levels.values()), [("2025-12-31", 1300.0)])

    def test_midnight_grace_refetches_fx_final_close_with_dst(self):
        friday, monday, tuesday = (date(2025, 6, 27), date(2025, 6, 30), date(2025, 7, 1))
        intraday = yahoo_fx_chart([friday, monday], [1000, 1700])
        final = yahoo_fx_chart([friday, monday, tuesday], [1000, 1300, 1600])
        fetch = Mock(side_effect=[intraday, final])
        before = epoch(monday, 23, 50, LONDON_FX)
        grace = epoch(tuesday, 0, 1, LONDON_FX)
        after = epoch(tuesday, 0, 2, LONDON_FX)
        # British summer midnight is 23 UTC on the previous day.
        self.assertEqual(datetime.fromtimestamp(after, timezone.utc),
                         datetime(2025, 6, 30, 23, 2, tzinfo=timezone.utc))
        self.assertEqual(session_close_epoch(LONDON_FX, monday), after)
        self.assertEqual(last_completed_session(LONDON_FX, grace), friday)
        self.assertEqual(last_completed_session(LONDON_FX, after), monday)
        with TemporaryDirectory() as directory:
            first = get_price_history(FX_SYMBOL, cache_dir=directory, fetch=fetch, now=before)
            self.assertEqual(first["as_of"], friday.isoformat())
            self.assertEqual(first["partial_session_excluded"], monday.isoformat())
            still = get_price_history(FX_SYMBOL, cache_dir=directory, fetch=fetch, now=grace)
            self.assertTrue(still["cached"])
            self.assertEqual(still["as_of"], friday.isoformat())
            later = get_price_history(FX_SYMBOL, cache_dir=directory, fetch=fetch, now=after)
            self.assertFalse(later["cached"])
            self.assertEqual(later["as_of"], monday.isoformat())
            self.assertEqual(later["closes"][-1], 1300)
            self.assertEqual(later["partial_session_excluded"], tuesday.isoformat())
            cached = get_price_history(FX_SYMBOL, cache_dir=directory, fetch=fetch, now=after+60)
            self.assertTrue(cached["cached"])
        self.assertEqual(fetch.call_count, 2)

    def test_friday_fx_waits_until_saturday_grace_then_skips_weekend(self):
        friday, saturday = date(2026, 12, 18), date(2026, 12, 19)
        self.assertEqual(last_completed_session(LONDON_FX, epoch(saturday, 0, 1, LONDON_FX)), date(2026, 12, 17))
        self.assertEqual(last_completed_session(LONDON_FX, epoch(saturday, 0, 2, LONDON_FX)), friday)
        self.assertEqual(last_completed_session(LONDON_FX, epoch(date(2026, 12, 20), 23, 59, LONDON_FX)), friday)
        with TemporaryDirectory() as directory:
            result = get_price_history(
                FX_SYMBOL, cache_dir=directory,
                fetch=Mock(return_value=yahoo_fx_chart([date(2026, 12, 17), friday], [1000, 1200])),
                now=epoch(saturday, 0, 1, LONDON_FX))
        self.assertEqual(result["as_of"], "2026-12-17")
        self.assertEqual(result["partial_session_excluded"], friday.isoformat())

    def test_fx_provider_metadata_must_confirm_date_convention(self):
        days = [date(2025, 12, 31), date(2026, 1, 1)]
        for key, bad in (("exchangeTimezoneName", "America/New_York"),
                         ("exchangeTimezoneName", None), ("symbol", None),
                         ("instrumentType", "EQUITY"), ("currency", "USD")):
            with self.subTest(key=key, bad=bad), TemporaryDirectory() as directory:
                chart = yahoo_fx_chart(days, [1300, 1500])
                chart["chart"]["result"][0]["meta"][key] = bad
                result = get_price_history(
                    FX_SYMBOL, cache_dir=directory, import_dir=directory,
                    fetch=Mock(return_value=chart),
                    now=epoch(date(2026, 1, 2), 12, 0, LONDON_FX))
                self.assertEqual(result["status"], "missing")
                self.assertIn("런던 관측일", result["reason"])
                self.assertNotIn("dates", result)

    def test_old_fx_cache_rejected_even_on_expired_fallback(self):
        days = [date(2025, 12, 31), date(2026, 1, 1)]
        pinned = epoch(date(2026, 1, 2), 12, 0, LONDON_FX)
        fresh = Mock(return_value=yahoo_fx_chart(days, [1300, 1500]))
        with TemporaryDirectory() as directory:
            get_price_history(FX_SYMBOL, cache_dir=directory, fetch=fresh, now=pinned)
            path = next(Path(directory).glob("*.json"))
            record = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(record["version"], FX_CACHE_VERSION)
            record.update(version=5, exchange_timezone=NEW_YORK,
                          dates=["2025-12-30", "2025-12-31"], complete_through="2025-12-31")
            path.write_text(json.dumps(record), encoding="utf-8")
            denied = Mock(side_effect=PriceHistoryUnavailable("HTTP 429"))
            failed = get_price_history(
                FX_SYMBOL, cache_dir=directory, import_dir=directory,
                fetch=denied, now=pinned+60)
            self.assertEqual(failed["status"], "missing")
            self.assertNotIn("dates", failed)
            repaired = get_price_history(FX_SYMBOL, cache_dir=directory, fetch=fresh, now=pinned+61)
            self.assertFalse(repaired["cached"])
            self.assertEqual(repaired["dates"], ["2025-12-31", "2026-01-01"])
        self.assertEqual(fresh.call_count, 2)


class SessionBoundTests(TestCase):
    def test_seoul_bound_uses_1530_close(self):
        self.assertEqual(last_completed_session(SEOUL, epoch(MONDAY, 10, 0, SEOUL)), FRIDAY)
        self.assertEqual(current_session(SEOUL, epoch(MONDAY, 10, 0, SEOUL)), MONDAY)
        self.assertEqual(last_completed_session(SEOUL, epoch(MONDAY, 15, 29, SEOUL)), FRIDAY)
        # At the closing instant itself the session is not yet
        # completed (publication grace); see LaggingSeriesTests.
        self.assertEqual(last_completed_session(SEOUL, epoch(MONDAY, 15, 30, SEOUL)), FRIDAY)
        self.assertEqual(current_session(SEOUL, epoch(MONDAY, 15, 30, SEOUL)), MONDAY)
        self.assertEqual(last_completed_session(SEOUL, epoch(MONDAY, 15, 32, SEOUL)), MONDAY)
        self.assertIsNone(current_session(SEOUL, epoch(MONDAY, 15, 32, SEOUL)))

    def test_new_york_bound_uses_1600_close_and_skips_weekend(self):
        self.assertEqual(last_completed_session(NEW_YORK, epoch(MONDAY, 15, 59, NEW_YORK)), FRIDAY)
        self.assertEqual(last_completed_session(NEW_YORK, epoch(MONDAY, 16, 0, NEW_YORK)), FRIDAY)
        self.assertEqual(last_completed_session(NEW_YORK, epoch(MONDAY, 16, 2, NEW_YORK)), MONDAY)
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

    def setUp(self):
        # The alternate-channel circuit breaker is process-wide: a 409 or
        # timeout recorded by an earlier test (mocked or, before the
        # offline-fixture fixes, a real egress refusal on CI) must not
        # fail these request-level mocks fast for ten minutes.
        reset_channel_circuits()
        self.addCleanup(reset_channel_circuits)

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


THURSDAY = date(2026, 12, 17)


class LocalTimezoneBindingTests(TestCase):
    """The local collector binds the bound to the listing, like hosted.

    Friday 2026-12-18: 15:00 UTC is 10:00 in New York (still
    intraday) but already Saturday in Seoul/Kiritimati; 17:00 UTC is
    12:00 in New York but past a 16:00 UTC bound. A Yahoo meta zone
    of Asia/Seoul or UTC on a US symbol must not adopt Friday's
    partial bar, in the result or in the cache record.
    """

    def setUp(self):
        self.days = weekdays_ending(THURSDAY, 30)
        self.closes = [100.0 + i * 0.1 for i in range(30)]
        self.volumes = [1000.0] * 30

    def _friday_partial(self, meta_zone):
        return yahoo_chart_meta(self.days + [FRIDAY],
                                self.closes + [200.0],
                                self.volumes + [100000.0], meta_zone)

    def test_live_mismatched_meta_zone_cannot_adopt_or_cache_partial(self):
        for meta_zone, hour in ((SEOUL, 15), ("UTC", 17)):
            with self.subTest(meta_zone=meta_zone):
                now = datetime(2026, 12, 18, hour, 0,
                               tzinfo=timezone.utc).timestamp()
                with TemporaryDirectory() as directory:
                    result = get_price_history(
                        "ACME", market="NASDAQ", cache_dir=directory,
                        fetch=Mock(return_value=self._friday_partial(meta_zone)),
                        now=now)
                    record = json.loads(
                        next(Path(directory).glob("*.json"))
                        .read_text(encoding="utf-8"))
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["dates"][-1], THURSDAY.isoformat())
                self.assertEqual(result["complete_through"],
                                 THURSDAY.isoformat())
                self.assertEqual(result["partial_session_excluded"],
                                 FRIDAY.isoformat())
                self.assertEqual(result["exchange_timezone"], NEW_YORK)
                # The cache record itself holds Thursday, never the
                # partial Friday bar or the lying zone.
                self.assertEqual(record["dates"][-1], THURSDAY.isoformat())
                self.assertEqual(record["complete_through"],
                                 THURSDAY.isoformat())
                self.assertEqual(record["exchange_timezone"], NEW_YORK)

    def test_live_korean_seoul_zone_still_adopts_close(self):
        # Friday 15:00 UTC is Saturday 00:00 in Seoul: Friday's
        # Seoul session is complete and its close is adopted.
        days = weekdays_ending(FRIDAY, 30)
        chart = yahoo_chart_meta(days, self.closes, self.volumes, SEOUL,
                                 timestamp_zone=SEOUL, currency="KRW")
        now = datetime(2026, 12, 18, 15, 0,
                       tzinfo=timezone.utc).timestamp()
        with TemporaryDirectory() as directory:
            result = get_price_history(
                "005930", yahoo_symbol="005930.KS", market="KOSPI",
                cache_dir=directory, fetch=Mock(return_value=chart),
                now=now)
            record = json.loads(next(Path(directory).glob("*.json"))
                                .read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["dates"][-1], FRIDAY.isoformat())
        self.assertEqual(result["complete_through"], FRIDAY.isoformat())
        self.assertEqual(result["exchange_timezone"], SEOUL)
        self.assertEqual(record["dates"][-1], FRIDAY.isoformat())
        self.assertEqual(record["exchange_timezone"], SEOUL)

    def test_live_us_close_adopted_after_new_york_close(self):
        chart = self._friday_partial(NEW_YORK)
        with TemporaryDirectory() as directory:
            result = get_price_history(
                "ACME", market="NASDAQ", cache_dir=directory,
                fetch=Mock(return_value=chart),
                now=epoch(FRIDAY, 16, 30, NEW_YORK))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["dates"][-1], FRIDAY.isoformat())
        self.assertEqual(result["complete_through"], FRIDAY.isoformat())
        self.assertNotIn("partial_session_excluded", result)
        self.assertEqual(result["exchange_timezone"], NEW_YORK)

    def _poisoned_cache(self, directory, zone, now):
        """Seed a valid cache, then claim Friday complete under ``zone``."""
        seed = yahoo_chart(self.days, self.closes, self.volumes)
        get_price_history("ACME", market="NASDAQ", cache_dir=directory,
                          fetch=Mock(return_value=seed),
                          now=epoch(THURSDAY, 16, 30, NEW_YORK))
        path = next(Path(directory).glob("*.json"))
        record = json.loads(path.read_text(encoding="utf-8"))
        record["dates"] = record["dates"] + [FRIDAY.isoformat()]
        record["closes"] = record["closes"] + [200.0]
        record["volumes"] = record["volumes"] + [100000.0]
        if record.get("adjusted_closes"):
            record["adjusted_closes"] = record["adjusted_closes"] + [200.0]
        record["complete_through"] = FRIDAY.isoformat()
        record["exchange_timezone"] = zone
        record["fetched_at"] = now - 60
        path.write_text(json.dumps(record), encoding="utf-8")

    def test_poisoned_cache_rejected_and_refetched_for_every_zone(self):
        # Including America/New_York itself: there only
        # complete_through/dates are manipulated, and Friday has
        # not completed in New York yet, so the record is a miss.
        for zone, hour in (("Pacific/Kiritimati", 15), (SEOUL, 15),
                           ("UTC", 17), (NEW_YORK, 15)):
            with self.subTest(zone=zone):
                now = datetime(2026, 12, 18, hour, 0,
                               tzinfo=timezone.utc).timestamp()
                fetch = Mock(return_value=self._friday_partial(NEW_YORK))
                with TemporaryDirectory() as directory:
                    self._poisoned_cache(directory, zone, now)
                    result = get_price_history(
                        "ACME", market="NASDAQ", cache_dir=directory,
                        fetch=fetch, now=now)
                self.assertEqual(result["status"], "ok")
                self.assertFalse(result["cached"])
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(result["dates"][-1],
                                 THURSDAY.isoformat())
                self.assertEqual(result["complete_through"],
                                 THURSDAY.isoformat())
                self.assertEqual(result["exchange_timezone"], NEW_YORK)

    def test_poisoned_cache_not_served_as_stale_fallback(self):
        # require_current=False relaxes freshness, never
        # completeness: with the live fetch failing, the poisoned
        # record must not come back as the stale fallback either.
        for zone, hour in ((SEOUL, 15), (NEW_YORK, 15)):
            with self.subTest(zone=zone):
                now = datetime(2026, 12, 18, hour, 0,
                               tzinfo=timezone.utc).timestamp()
                with TemporaryDirectory() as directory:
                    self._poisoned_cache(directory, zone, now)
                    with patch("price_history.fetch_alternate",
                               side_effect=NetworkError(403)):
                        result = get_price_history(
                            "ACME", market="NASDAQ", cache_dir=directory,
                            import_dir=directory,
                            fetch=Mock(side_effect=PriceHistoryUnavailable(
                                "HTTP 429")),
                            now=now)
                self.assertEqual(result["status"], "missing")
                self.assertNotIn("dates", result)

    def test_parse_dates_pinned_to_expected_zone_not_reported_zone(self):
        # Friday 09:30 New York is already Saturday in Kiritimati
        # (UTC+14): converting in the reported zone would misdate
        # the bar +1 day. The expected zone pins the conversion.
        chart = self._friday_partial("Pacific/Kiritimati")
        parsed = parse_yahoo_chart(chart, expected_zone=NEW_YORK)
        self.assertEqual(parsed["dates"][-1], FRIDAY.isoformat())
        self.assertEqual(parsed["dates"][-2], THURSDAY.isoformat())
        self.assertEqual(parsed["exchange_timezone"], NEW_YORK)


class LaggingSeriesTests(TestCase):
    """Final bar not yet published after the close (inspection B P2-1).

    Monday 2026-12-21 after the New York close, the provider still
    returns only Friday's bar. The series must not claim
    complete_through=Monday nor sit in cache for the full TTL: it is
    served briefly as a negative cache, then refetched so the final
    close replaces it. The same bound keeps holiday refetches to one
    per lagging TTL instead of one per request.
    """

    def setUp(self):
        self.days = weekdays_ending(FRIDAY, 30)
        self.closes = [100.0 + i * 0.1 for i in range(30)]
        self.volumes = [1000.0] * 30

    def test_close_instant_itself_is_not_yet_completed(self):
        # Grace period: at exactly 16:00 the final bar may not be
        # published/settled; two minutes later it counts.
        self.assertEqual(
            last_completed_session(NEW_YORK, epoch(MONDAY, 16, 0, NEW_YORK)),
            FRIDAY)
        self.assertEqual(
            current_session(NEW_YORK, epoch(MONDAY, 16, 1, NEW_YORK)),
            MONDAY)
        self.assertEqual(
            last_completed_session(NEW_YORK, epoch(MONDAY, 16, 2, NEW_YORK)),
            MONDAY)
        self.assertEqual(
            last_completed_session(SEOUL, epoch(MONDAY, 15, 30, SEOUL)),
            FRIDAY)
        self.assertEqual(
            last_completed_session(SEOUL, epoch(MONDAY, 15, 32, SEOUL)),
            MONDAY)

    def test_lagging_series_refetched_after_short_ttl(self):
        lagging = yahoo_chart(self.days, self.closes, self.volumes)
        final = yahoo_chart(self.days + [MONDAY], self.closes + [110.0],
                            self.volumes + [1200.0])
        fetch = Mock(side_effect=[lagging, final])
        with TemporaryDirectory() as directory:
            first = get_price_history(
                "ACME", cache_dir=directory, fetch=fetch,
                now=epoch(MONDAY, 16, 5, NEW_YORK))
            self.assertEqual(first["dates"][-1], FRIDAY.isoformat())
            # Honest completeness: not complete through Monday.
            self.assertEqual(first["complete_through"], FRIDAY.isoformat())
            record = json.loads(
                next(Path(directory).glob("*.json")).read_text(
                    encoding="utf-8"))
            self.assertEqual(record["complete_through"], FRIDAY.isoformat())
            # Inside the lagging TTL the negative cache serves (this
            # is also the holiday case: no refetch per request).
            again = get_price_history(
                "ACME", cache_dir=directory, fetch=fetch,
                now=epoch(MONDAY, 16, 10, NEW_YORK))
            self.assertTrue(again["cached"])
            self.assertEqual(fetch.call_count, 1)
            # After it, the final close is refetched and adopted --
            # never hidden until the 24h TTL.
            later = get_price_history(
                "ACME", cache_dir=directory, fetch=fetch,
                now=epoch(MONDAY, 16, 21, NEW_YORK))
            self.assertFalse(later["cached"])
            self.assertEqual(later["dates"][-1], MONDAY.isoformat())
            self.assertEqual(later["complete_through"], MONDAY.isoformat())
        self.assertEqual(fetch.call_count, 2)

    def test_pre_fix_record_claiming_bound_without_bar_refetches(self):
        # A record written before the fix claims complete_through=
        # Monday while its last bar is Friday, fetched after the
        # close. It must not serve for the full TTL either.
        lagging = yahoo_chart(self.days, self.closes, self.volumes)
        final = yahoo_chart(self.days + [MONDAY], self.closes + [110.0],
                            self.volumes + [1200.0])
        fetch = Mock(side_effect=[lagging, final])
        with TemporaryDirectory() as directory:
            get_price_history("ACME", cache_dir=directory, fetch=fetch,
                              now=epoch(MONDAY, 16, 5, NEW_YORK))
            path = next(Path(directory).glob("*.json"))
            record = json.loads(path.read_text(encoding="utf-8"))
            record["complete_through"] = MONDAY.isoformat()  # pre-fix claim
            path.write_text(json.dumps(record), encoding="utf-8")
            result = get_price_history(
                "ACME", cache_dir=directory, fetch=fetch,
                now=epoch(MONDAY, 17, 0, NEW_YORK))
            self.assertFalse(result["cached"])
            self.assertEqual(result["dates"][-1], MONDAY.isoformat())
        self.assertEqual(fetch.call_count, 2)
