"""Stage 3 deep analysis + real-data collection, synthetic transports only.

No live SEC/DART/price/model call and no real key anywhere in this
file: every transport is a fake dispatching on URL/role, keys are
synthetic strings, and the clock is pinned where session policy
matters. Live behaviour stays unverified.
"""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
import unittest
from zipfile import ZipFile

from sqlalchemy import delete, insert, select, update

from common import NetworkError
from hosted.analysis import _safe_input, deep_report, execute
from hosted.app import create_app
from hosted.jobs import JOBS, USAGE, Queue, StopWork
from hosted.market import RealMarket, SyntheticMarket
from hosted.provider import OpenAIProvider
from hosted.public_data import (FeedUnavailable, OfficialCacheAdapter,
                                SharedPublicCache, _cache_key, _sanitized)
from hosted.settings import POLICIES, Settings
from hosted.store import (PUBLIC_CACHE, PUBLIC_RATE, PUBLIC_USAGE,
                          CONTROL, REPORTS, Store, epoch)
from hosted.terms import TERMS_VERSION, consent_version, terms_payload
from market_sessions import LONDON_FX, last_completed_session
from portfolio_scenarios import _month_end_levels, scenario_report
from price_history import FX_SYMBOL, TOTAL_RETURN_CHART_RANGE, YAHOO_SOURCE
from tests.test_partial_session import epoch as market_epoch, yahoo_fx_chart
from official_sources import OfficialError

from .test_hosted import ISSUER, KEY, Visitor
from .test_provider import FAKE_KEY, WordEncoder, settings as provider_settings

CONTACT = "service@example.test"
DART_KEY = "synthetic-dart-operator-key"


def make_settings(url, **overrides):
    values = dict(provider="openai", provider_model="gpt-5.4-mini",
                  provider_api_key=FAKE_KEY, deep_provider_enabled=True,
                  sec_enabled=True, sec_contact=CONTACT,
                  dart_enabled=True, dart_api_key=DART_KEY,
                  price_enabled=True,
                  price_providers=frozenset({"yahoo", "naver", "nasdaq"}))
    values.update(overrides)
    return Settings("local", url, ISSUER, KEY,
                    frozenset({"owner@example.test"}), **values)


class Stage3Case(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.url = "sqlite+pysqlite:///" + str(
            Path(temp.name) / "hosted.sqlite")
        self.settings = make_settings(self.url)
        self.store = Store(self.settings)
        self.addCleanup(self.store.engine.dispose)
        self.store.initialize()
        self.sleeps = []
        self.live_calls = []

    def cache(self, transport):
        return SharedPublicCache(
            self.store, transport=transport,
            sleep=lambda seconds: self.sleeps.append(seconds))

    def market(self, transport, settings=None, now_fn=None):
        kwargs = {"now_fn": now_fn} if now_fn else {}
        return RealMarket(settings or self.settings,
                          self.cache(transport), **kwargs)


def zipped(name, text):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(name, text)
    return buffer.getvalue()


def sec_transport(calls, *, fail=None):
    """Synthetic SEC: ticker map, companyfacts, submissions, filing."""
    today = date.today()
    filed = (today - timedelta(days=30)).isoformat()
    period_end = (today - timedelta(days=60)).isoformat()
    period_start = (today - timedelta(days=150)).isoformat()

    def transport(url, headers=None, attempts=1, timeout=20, raw=False,
                  max_bytes=0):
        calls.append(url)
        if fail is not None:
            raise fail
        assert headers["User-Agent"] == "Equity Lens research " + CONTACT
        if url.endswith("company_tickers.json"):
            return {"0": {"ticker": "ACME", "cik_str": 123,
                          "title": "Acme Synthetic"}}
        if "/companyfacts/" in url:
            row = {"val": 100, "start": period_start, "end": period_end,
                   "filed": filed, "form": "10-Q",
                   "accn": "0000000123-26-000001"}
            return {"cik": 123, "facts": {"us-gaap": {
                "Revenues": {"units": {"USD": [row]}},
                "NetCashProvidedByUsedInOperatingActivities":
                    {"units": {"USD": [{**row, "val": 40}]}},
            }}}
        if "/submissions/" in url:
            return {"cik": "0000000123", "filings": {"recent": {
                "form": ["10-Q"], "filingDate": [filed],
                "accessionNumber": ["0000000123-26-000001"],
                "primaryDocument": ["acme10q.htm"]}}}
        if "/Archives/edgar/" in url:
            return ("<p>Revenue and cash flow liquidity demand risk "
                    "capital allocation outlook. " * 20 + "</p>").encode()
        raise AssertionError("unexpected SEC url " + url)

    return transport


def dart_transport(calls, *, list_status="000"):
    def transport(url, headers=None, attempts=1, timeout=20, raw=False,
                  max_bytes=0):
        calls.append(url)
        assert "crtfc_key=" + DART_KEY in url
        if "corpCode.xml" in url:
            return zipped(
                "CORPCODE.xml",
                "<result><list><corp_code>00000001</corp_code>"
                "<stock_code>005930</stock_code></list></result>")
        if "list.json" in url:
            if list_status != "000":
                return {"status": list_status, "message": "synthetic"}
            return {"status": "000", "total_page": 1, "list": [{
                "rcept_no": "20261116000001",
                "report_nm": "분기보고서 (2026.09)",
                "rcept_dt": "20261116"}]}
        if "fnlttSinglAcntAll.json" in url:
            row = {"account_nm": "매출액", "sj_div": "IS",
                   "thstrm_amount": "200", "thstrm_add_amount": "500",
                   "frmtrm_amount": "900", "frmtrm_q_amount": "150",
                   "frmtrm_add_amount": "400", "currency": "KRW",
                   "rcept_no": "20261116000001",
                   "corp_code": "00000001"}
            return {"status": "000", "list": [
                row, {**row, "account_nm": "영업활동현금흐름",
                      "sj_div": "CF", "thstrm_amount": "80"}]}
        if "document.xml" in url:
            return zipped(
                "main.xml",
                "<DOCUMENT><P>" + "매출 현금흐름 위험 자금조달 전망 " * 30
                + "</P></DOCUMENT>")
        raise AssertionError("unexpected DART url " + url)

    return transport


def yahoo_payload(symbol="ACME", *, end=None, partial=None, days=80):
    end = end or last_completed_session("America/New_York")
    dates = []
    day = end
    while len(dates) < days:
        if day.weekday() < 5:
            dates.append(day)
        day -= timedelta(days=1)
    dates.reverse()
    if partial is not None:
        dates.append(partial)
    stamps = [int(datetime(d.year, d.month, d.day, 14, 30,
                           tzinfo=timezone.utc).timestamp())
              for d in dates]
    closes = [100.0 + i for i in range(len(dates))]
    return {"chart": {"error": None, "result": [{
        "meta": {"symbol": symbol, "currency": "USD",
                 "instrumentType": "EQUITY",
                 "exchangeTimezoneName": "America/New_York"},
        "timestamp": stamps,
        "indicators": {
            "quote": [{"close": closes,
                       "volume": [1000 + i for i in range(len(dates))]}],
            "adjclose": [{"adjclose": closes}],
        }}]}}


class SettingsGateTests(unittest.TestCase):
    BASE_ENV = {
        "EQUITY_HOSTED_ENV": "production",
        "EQUITY_HOSTED_DATABASE_URL":
            "postgresql+psycopg://localhost/equity?sslmode=verify-full",
        "EQUITY_SITES_BRIDGE_SECRET": KEY,
        "EQUITY_SITES_ISSUER": "https://synthetic.example.test",
        "EQUITY_HOSTED_PROVIDER": "disabled",
    }

    def from_env(self, extra):
        env = {**self.BASE_ENV, **extra}
        with patch.dict(os.environ, env, clear=False):
            for name in list(os.environ):
                if name.startswith("EQUITY_HOSTED_") and name not in env:
                    os.environ.pop(name, None)
            return Settings.from_env()

    def test_all_stage3_gates_default_closed_and_stray_keys_dropped(self):
        configured = self.from_env({
            "EQUITY_HOSTED_SEC_CONTACT": CONTACT,
            "EQUITY_HOSTED_DART_API_KEY": DART_KEY,
            "EQUITY_HOSTED_PRICE_PROVIDERS": "yahoo",
        })
        self.assertFalse(configured.deep_provider_enabled)
        self.assertFalse(configured.sec_configured)
        self.assertFalse(configured.dart_configured)
        self.assertFalse(configured.price_configured)
        # Stray credentials are dropped, not stored.
        self.assertEqual(configured.sec_contact, "")
        self.assertEqual(configured.dart_api_key, "")
        self.assertEqual(configured.price_providers, frozenset())
        self.assertNotIn(DART_KEY, repr(configured))

    def test_explicit_gates_configure(self):
        configured = self.from_env({
            "EQUITY_HOSTED_PROVIDER": "openai",
            "EQUITY_HOSTED_PROVIDER_MODEL": "gpt-5.4-mini",
            "EQUITY_HOSTED_PROVIDER_API_KEY": FAKE_KEY,
            "EQUITY_HOSTED_DEEP_PROVIDER_ENABLED": "1",
            "EQUITY_HOSTED_SEC_ENABLED": "true",
            "EQUITY_HOSTED_SEC_CONTACT": CONTACT,
            "EQUITY_HOSTED_DART_ENABLED": "yes",
            "EQUITY_HOSTED_DART_API_KEY": DART_KEY,
            "EQUITY_HOSTED_PRICE_ENABLED": "1",
            "EQUITY_HOSTED_PRICE_PROVIDERS": "yahoo,naver",
        })
        self.assertTrue(configured.deep_provider_enabled)
        self.assertTrue(configured.sec_configured)
        self.assertTrue(configured.dart_configured)
        self.assertEqual(configured.price_providers,
                         frozenset({"yahoo", "naver"}))

    def test_invalid_gate_combinations_refused(self):
        cases = [
            # Deep gate without the real provider.
            {"EQUITY_HOSTED_DEEP_PROVIDER_ENABLED": "1"},
            # SEC without a contact email (fair access identity).
            {"EQUITY_HOSTED_SEC_ENABLED": "1"},
            {"EQUITY_HOSTED_SEC_ENABLED": "1",
             "EQUITY_HOSTED_SEC_CONTACT": "not-an-email"},
            # DART without the operator key.
            {"EQUITY_HOSTED_DART_ENABLED": "1"},
            # Price without / with unknown providers.
            {"EQUITY_HOSTED_PRICE_ENABLED": "1"},
            {"EQUITY_HOSTED_PRICE_ENABLED": "1",
             "EQUITY_HOSTED_PRICE_PROVIDERS": "bloomberg"},
            # Local synthetic mode may not reach real sources.
            {"EQUITY_HOSTED_ENV": "local",
             "EQUITY_SITES_ISSUER": ISSUER,
             "EQUITY_HOSTED_SEC_ENABLED": "1",
             "EQUITY_HOSTED_SEC_CONTACT": CONTACT},
        ]
        for extra in cases:
            with self.assertRaises(ValueError, msg=str(extra)):
                self.from_env(extra)

    def test_deep_caps_kept_conservative_without_measurements(self):
        # No owner measurement data exists, so stage 3 must not
        # raise the pre-existing ceilings on a guess.
        deep = POLICIES["deep"]
        self.assertEqual(
            (deep.calls, deep.input_tokens, deep.output_tokens,
             deep.maximum_micro_usd, deep.seconds),
            (36, 160_000, 18_000, 150_000, 180))


class SharedCacheTests(Stage3Case):
    def test_cache_stores_public_original_only(self):
        calls = []
        cache = self.cache(sec_transport(calls))
        adapter = OfficialCacheAdapter(cache, self.settings)
        url = "https://data.sec.gov/submissions/CIK0000000123.json"
        first = adapter.get(url, provider="SEC", headers={
            "User-Agent": "Equity Lens research " + CONTACT})
        second = adapter.get(url, provider="SEC", headers={
            "User-Agent": "Equity Lens research " + CONTACT})
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)  # second read is a cache hit
        # No owner/account column exists to leak through.
        columns = set(PUBLIC_CACHE.c.keys())
        self.assertEqual(columns, {"cache_key", "provider", "source",
                                   "fetched_at", "expires_at", "payload"})
        with self.store.transaction(read_only=True) as db:
            row = db.execute(select(PUBLIC_CACHE)).mappings().one()
        self.assertEqual(row["source"], url)
        self.assertLessEqual(row["fetched_at"], epoch())
        self.assertGreater(row["expires_at"], row["fetched_at"])

    def test_expired_cache_never_substituted_on_failure(self):
        calls = []
        cache = self.cache(sec_transport(calls))
        url = "https://data.sec.gov/submissions/CIK0000000123.json"
        cache.get("SEC", url, ttl=3600, headers={
            "User-Agent": "Equity Lens research " + CONTACT})
        with self.store.transaction() as db:
            db.execute(update(PUBLIC_CACHE).values(
                expires_at=epoch() - 1))
        failing = self.cache(sec_transport(
            [], fail=NetworkError(403)))
        with self.assertRaises(FeedUnavailable) as refused:
            failing.get("SEC", url, ttl=3600, headers={
                "User-Agent": "Equity Lens research " + CONTACT})
        self.assertEqual(refused.exception.code, "sec_http_403")

    def test_saturated_queue_fails_without_consuming_budget(self):
        with self.store.transaction() as db:
            db.execute(insert(PUBLIC_RATE).values(
                provider="DART", next_ms=(epoch() + 3600) * 1000))
        calls = []
        cache = self.cache(dart_transport(calls))
        with self.assertRaises(FeedUnavailable) as refused:
            cache.get("DART", "https://opendart.fss.or.kr/api/list.json",
                      params={"crtfc_key": DART_KEY}, daily_limit=5)
        self.assertEqual(refused.exception.code, "dart_rate_limit")
        self.assertEqual(calls, [])
        with self.store.transaction(read_only=True) as db:
            self.assertIsNone(db.scalar(select(PUBLIC_USAGE.c.requests)))

    def test_dart_daily_limit_and_status_020_partial(self):
        calls = []
        cache = self.cache(dart_transport(calls))
        adapter = OfficialCacheAdapter(cache, replace(
            self.settings, dart_daily_limit=2))
        url = "https://opendart.fss.or.kr/api/list.json"
        params = {"crtfc_key": DART_KEY, "corp_code": "00000001"}
        adapter.get(url, provider="DART", params=params)
        adapter.get(url, provider="DART", params=params)  # cache hit
        self.assertEqual(len(calls), 1)
        # A different request consumes the second slot; the third
        # distinct request hits the local daily budget first.
        adapter.get(url, provider="DART",
                    params={**params, "page_no": 2})
        with self.assertRaises(OfficialError) as refused:
            adapter.get(url, provider="DART",
                        params={**params, "page_no": 3})
        self.assertEqual(refused.exception.code, "dart_daily_limit")
        self.assertEqual(len(calls), 2)
        # The operator key never reaches the stored source/payload.
        with self.store.transaction(read_only=True) as db:
            rows = db.execute(select(PUBLIC_CACHE)).mappings().all()
        for row in rows:
            self.assertNotIn(DART_KEY, row["source"])
            self.assertNotIn(DART_KEY.encode(), bytes(row["payload"]))
        # Provider-side 020 maps to the same code and is not cached.
        calls_020 = []
        cache_020 = self.cache(dart_transport(
            calls_020, list_status="020"))
        adapter_020 = OfficialCacheAdapter(cache_020, self.settings)
        for _ in range(2):
            with self.assertRaises(OfficialError) as refused:
                adapter_020.get(
                    url, provider="DART",
                    params={"crtfc_key": DART_KEY, "corp_code": "00000002"})
            self.assertEqual(refused.exception.code, "dart_daily_limit")
        self.assertEqual(len(calls_020), 2)

    def test_fetch_live_hands_deadline_to_transport_gate(self):
        seen = {}

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0, deadline=None):
            seen.update(timeout=timeout, deadline=deadline)
            return {"ok": True}

        cache = self.cache(transport)
        deadline = epoch() + 60
        self.assertEqual(
            cache.fetch_live("yahoo", "https://query1.finance.yahoo.com/x",
                             timeout=8, deadline=deadline),
            {"ok": True})
        self.assertEqual(seen["deadline"], deadline)
        self.assertLessEqual(seen["timeout"], 8)

    def test_route_allowlists(self):
        adapter = OfficialCacheAdapter(
            self.cache(sec_transport([])), self.settings)
        for url, provider in (
                ("https://www.sec.gov/files/company_tickers.json", "SEC"),
                ("https://evil.example/api/list.json", "DART")):
            if provider == "SEC":
                self.assertIn("0", adapter.get(
                    url, provider="SEC", headers={
                        "User-Agent": "Equity Lens research " + CONTACT}))
            else:
                with self.assertRaises(OfficialError):
                    adapter.get(url, provider="DART",
                                params={"crtfc_key": DART_KEY})
        with self.assertRaises(OfficialError) as refused:
            adapter.get("https://example.test/doc", provider="IR",
                        raw=True)
        self.assertEqual(refused.exception.code, "source_not_connected")


class PriceTests(Stage3Case):
    def test_valuation_uses_ordinary_close_from_verified_cache_only(self):
        day = date(2026, 12, 18)
        at = datetime(2026, 12, 18, 22, tzinfo=timezone.utc)
        payload = yahoo_payload(end=day, days=3)
        bar = payload['chart']['result'][0]['indicators']
        bar['adjclose'] = [{'adjclose': [70, 71, 72]}]
        calls = []

        def transport(url, **kwargs):
            calls.append(url)
            return payload

        market = self.market(transport, now_fn=at.timestamp)
        position = {'symbol': 'ACME', 'market': 'NASDAQ', 'currency': 'USD'}
        with patch('hosted.public_data.epoch', lambda: int(at.timestamp())):
            self.assertIsNone(market._cached_valuation_quote(position, at.isoformat()))
            history = market.daily('ACME', yahoo_symbol='ACME', market='NASDAQ')
            self.assertEqual(history['status'], 'ok')
            quote = market._cached_valuation_quote(position, at.isoformat())
            self.assertEqual(json.loads(quote['content'])['regularMarketPrice'], 102)
            self.assertEqual(quote['session_date'], day.isoformat())
            self.assertIsNone(market._cached_valuation_quote(position, (at - timedelta(hours=2)).isoformat()))
        self.assertEqual(len(calls), 1)

    def test_partial_bar_excluded_and_final_close_refetched(self):
        # Friday 2026-12-18 10:00 New York: Thursday is the last
        # completed session, Friday's bar is still partial.
        friday = date(2026, 12, 18)
        thursday = date(2026, 12, 17)
        pinned = [datetime(2026, 12, 18, 15, 0,
                           tzinfo=timezone.utc).timestamp()]
        calls = []

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            calls.append(url)
            return yahoo_payload(end=thursday, partial=friday)

        market = self.market(transport, now_fn=lambda: pinned[0])
        with patch("hosted.public_data.epoch",
                   lambda: int(pinned[0])):
            history = market.daily("ACME", yahoo_symbol="ACME",
                                   market="NASDAQ")
            self.assertEqual(history["status"], "ok")
            self.assertEqual(history["as_of"], thursday.isoformat())
            self.assertEqual(history["partial_session_excluded"],
                             friday.isoformat())
            # After the close the cached completed-only series is
            # stale by construction and the final close is fetched.
            pinned[0] = datetime(2026, 12, 18, 22, 0,
                                 tzinfo=timezone.utc).timestamp()
            history = market.daily("ACME", yahoo_symbol="ACME",
                                   market="NASDAQ")
            self.assertEqual(history["as_of"], friday.isoformat())
            self.assertNotIn("partial_session_excluded", history)
            # Third read inside the TTL is a shared-cache hit.
            history = market.daily("ACME", yahoo_symbol="ACME",
                                   market="NASDAQ")
            self.assertTrue(history["cached"])
        self.assertEqual(len(calls), 2)

    def test_fx_month_end_dates_and_summer_midnight_refetch(self):
        june27, june30, july1, july2 = (date(2025, 6, 27), date(2025, 6, 30),
                                       date(2025, 7, 1), date(2025, 7, 2))
        pinned = [market_epoch(june30, 23, 50, LONDON_FX)]
        calls = []

        def transport(url, **kwargs):
            calls.append(url)
            return yahoo_fx_chart([june27, june30, july1, july2], [1000, 1300, 1500, 1600])

        market = self.market(transport, now_fn=lambda: pinned[0])
        def daily():
            return market.daily(FX_SYMBOL, yahoo_symbol=FX_SYMBOL, chart_range=TOTAL_RETURN_CHART_RANGE)
        with patch("hosted.public_data.epoch", lambda: int(pinned[0])):
            first = daily()
            self.assertEqual(first["status"], "ok")
            self.assertEqual(first["as_of"], june27.isoformat())
            self.assertEqual(first["partial_session_excluded"], june30.isoformat())
            pinned[0] = market_epoch(july1, 0, 1, LONDON_FX)
            self.assertTrue(daily()["cached"])
            pinned[0] = market_epoch(july1, 0, 2, LONDON_FX)
            final = daily()
            self.assertFalse(final["cached"])
            self.assertEqual(final["as_of"], june30.isoformat())
            self.assertEqual(final["partial_session_excluded"], july1.isoformat())
            pinned[0] = market_epoch(july2, 0, 3, LONDON_FX)
            next_day = daily()
            self.assertEqual(next_day["dates"], ["2025-06-27", "2025-06-30", "2025-07-01"])
            self.assertEqual(next_day["exchange_timezone"], LONDON_FX)
            self.assertEqual(list(_month_end_levels(next_day, "closes", july1).values()),
                             [("2025-06-30", 1300)])
            self.assertTrue(daily()["cached"])
        self.assertEqual(len(calls), 3)

    def test_fx_response_without_london_metadata_is_not_cached(self):
        pinned = market_epoch(date(2026, 1, 2), 12, 0, LONDON_FX)
        calls = []
        def transport(url, **kwargs):
            calls.append(url)
            chart = yahoo_fx_chart([date(2025, 12, 31), date(2026, 1, 1)], [1300, 1500])
            chart["chart"]["result"][0]["meta"].pop("exchangeTimezoneName")
            return chart
        market = self.market(transport, now_fn=lambda: pinned)
        with patch("hosted.public_data.epoch", lambda: int(pinned)):
            for _ in range(2):
                result = market.daily(FX_SYMBOL, yahoo_symbol=FX_SYMBOL, chart_range=TOTAL_RETURN_CHART_RANGE)
                self.assertEqual(result["status"], "missing")
                self.assertIn("런던 관측일", result["reason"])
        self.assertEqual(len(calls), 2)

    def test_legacy_fx_shared_cache_key_not_reused(self):
        pinned = market_epoch(date(2026, 1, 2), 12, 0, LONDON_FX)
        calls = []
        def blocked(url, **kwargs):
            calls.append(url)
            raise NetworkError(403)
        market = self.market(blocked, now_fn=lambda: pinned)
        old_identity = json.dumps(["price-v2", YAHOO_SOURCE, FX_SYMBOL,
                                   FX_SYMBOL, TOTAL_RETURN_CHART_RANGE], sort_keys=True)
        old_key = hashlib.sha256(old_identity.encode()).hexdigest()
        self.assertNotEqual(market._price_key(YAHOO_SOURCE, FX_SYMBOL, FX_SYMBOL,
                                               TOTAL_RETURN_CHART_RANGE), old_key)
        # This pre-fix record has plausible dates under its old policy.
        # Neither relabelling its stored zone nor treating it as fallback
        # is permitted when the live source is blocked.
        old = {"dates": ["2025-12-30", "2025-12-31"], "closes": [1300, 1500],
               "volumes": None, "adjusted_closes": None, "meta_symbol": FX_SYMBOL,
               "currency": "KRW", "instrument_type": "CURRENCY",
               "exchange_timezone": "America/New_York", "complete_through": "2025-12-31"}
        with patch("hosted.public_data.epoch", lambda: int(pinned)):
            market.cache.write(old_key, YAHOO_SOURCE,
                               "https://query1.finance.yahoo.com/v8/finance/chart/KRW%3DX",
                               json.dumps(old).encode(), 86400)
            self.assertIsNotNone(market.cache.read(old_key))
            result = market.daily(FX_SYMBOL, yahoo_symbol=FX_SYMBOL, chart_range=TOTAL_RETURN_CHART_RANGE)
            self.assertEqual(result["status"], "missing")
            self.assertNotIn("dates", result)
        self.assertEqual(len(calls), 1)

    def test_cloud_block_403_partial_reason_and_fallback(self):
        calls = []

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            calls.append(url)
            if urlsplit(url).hostname == "query1.finance.yahoo.com":
                raise NetworkError(403)
            if urlsplit(url).hostname in (
                    "fchart.stock.naver.com",
                    "api.stock.naver.com"):
                rows = []
                day = last_completed_session("America/New_York")
                while len(rows) < 80:
                    if day.weekday() < 5:
                        rows.append({
                            "localDate": day.strftime("%Y%m%d"),
                            "closePrice": 100 + len(rows),
                            "accumulatedTradingVolume": 1000,
                            "reutersCode": "ACME.O"})
                    day -= timedelta(days=1)
                return rows
            raise AssertionError(url)

        market = self.market(transport)
        history = market.daily("ACME", yahoo_symbol="ACME",
                               market="NASDAQ")
        self.assertEqual(history["status"], "ok")
        self.assertEqual(history["source"], "네이버페이 증권(미국)")
        self.assertIn("HTTP 403", history["reason"])
        # Yahoo-only configuration: the block is the partial reason.
        yahoo_only = replace(
            self.settings, price_providers=frozenset({"yahoo"}))
        blocked = self.market(transport, settings=yahoo_only).daily(
            "BETA", yahoo_symbol="BETA", market="NYSE")
        self.assertEqual(blocked["status"], "missing")
        self.assertIn("HTTP 403", blocked["reason"])

    def test_price_disabled_is_honest_missing(self):
        market = self.market(
            sec_transport([]),
            settings=replace(self.settings, price_enabled=False,
                             price_providers=frozenset()))
        history = market.daily("ACME", yahoo_symbol="ACME",
                               market="NASDAQ")
        self.assertEqual(history["status"], "missing")
        self.assertIn("활성화되지 않았습니다", history["reason"])
        histories, fx, _ = market.scenarios(
            {"positions": [{"symbol": "ACME", "market": "NASDAQ",
                            "currency": "USD"}]}, "2026-12-20T00:00:00Z")
        self.assertEqual(histories["ACME"]["status"], "missing")
        self.assertIn("활성화되지 않아", histories["ACME"]["reason"])


    def test_alternate_cache_hit_keeps_primary_failure_reason(self):
        calls = []

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            calls.append(url)
            if urlsplit(url).hostname == "query1.finance.yahoo.com":
                raise NetworkError(403)
            rows = []
            day = last_completed_session("America/New_York")
            while len(rows) < 80:
                if day.weekday() < 5:
                    rows.append({
                        "localDate": day.strftime("%Y%m%d"),
                        "closePrice": 100 + len(rows),
                        "accumulatedTradingVolume": 1000,
                        "reutersCode": "ACME.O"})
                day -= timedelta(days=1)
            return rows

        market = self.market(transport)
        first = market.daily("ACME", yahoo_symbol="ACME",
                             market="NASDAQ")
        self.assertIn("HTTP 403", first["reason"])
        second = market.daily("ACME", yahoo_symbol="ACME",
                              market="NASDAQ")
        self.assertTrue(second["cached"])
        self.assertIn("HTTP 403", second["reason"])
        self.assertIn("대체 출처 캐시", second["reason"])

    def test_corrupt_cached_series_is_a_miss_not_a_crash(self):
        bound = last_completed_session("America/New_York").isoformat()
        cases = [
            {"dates": [], "closes": [], "volumes": [],
             "complete_through": bound},
            {"dates": [bound, bound], "closes": [1, 2],
             "volumes": [1, 1], "complete_through": bound},
            {"dates": [bound], "closes": [-1], "volumes": [1],
             "complete_through": bound},
            {"dates": ["2999-01-01"], "closes": [1], "volumes": [1],
             "complete_through": bound},
            {"dates": [bound], "closes": [1, 2], "volumes": [1],
             "complete_through": bound},
        ]
        for index, corrupt in enumerate(cases):
            symbol = "BAD" + str(index)
            calls = []

            def transport(url, headers=None, attempts=1, timeout=20,
                          raw=False, max_bytes=0, symbol=symbol):
                calls.append(url)
                return yahoo_payload(symbol)

            market = self.market(transport)
            market._store_series(
                "Yahoo Finance chart", symbol, symbol, "1y",
                "https://example.test/chart",
                {**corrupt, "adjusted_closes": None,
                 "currency": "USD", "instrument_type": "EQUITY",
                 "exchange_timezone": "America/New_York",
                 "partial_session_excluded": None,
                 "meta_symbol": symbol})
            history = market.daily(symbol, yahoo_symbol=symbol,
                                   market="NASDAQ")
            self.assertEqual(history["status"], "ok", corrupt)
            self.assertEqual(len(calls), 1, corrupt)

    def test_poisoned_cache_timezone_cannot_advance_session_bound(self):
        # Friday 2026-12-18, New York still intraday: Thursday is
        # the last completed US session. A cache row claiming a
        # zone already past its Friday close -- Pacific/Kiritimati
        # (UTC+14, already Saturday), Asia/Seoul (Saturday 00:00
        # KST at 15:00 UTC) or UTC (past the 16:00 bound at 17:00
        # UTC) -- with Friday as complete_through must not adopt
        # Friday's partial bar. The bound stays America/New_York
        # (the listing's zone), the row fails validation against
        # it, and a live fetch replaces it. The row's fetched_at /
        # expires_at are pinned around the test clock so the row
        # really reaches the timezone check instead of being
        # rejected as not-yet-fetched.
        dates = []
        day = date(2026, 12, 18)
        while len(dates) < 80:
            if day.weekday() < 5:
                dates.append(day)
            day -= timedelta(days=1)
        dates.reverse()
        for zone, hour in (("Pacific/Kiritimati", 15),
                           ("Asia/Seoul", 15), ("UTC", 17)):
            with self.subTest(zone=zone):
                pinned = datetime(2026, 12, 18, hour, 0,
                                  tzinfo=timezone.utc).timestamp()
                calls = []

                def transport(url, headers=None, attempts=1,
                              timeout=20, raw=False, max_bytes=0):
                    calls.append(url)
                    return yahoo_payload("ACME",
                                         end=date(2026, 12, 17))

                market = self.market(transport,
                                     now_fn=lambda: pinned)
                market._store_series(
                    "Yahoo Finance chart", "ACME", "ACME", "1y",
                    "https://example.test/chart",
                    {"dates": [d.isoformat() for d in dates],
                     "closes": [100.0] * len(dates),
                     "volumes": [1000] * len(dates),
                     "adjusted_closes": None, "currency": "USD",
                     "instrument_type": "EQUITY",
                     "exchange_timezone": zone,
                     "complete_through": "2026-12-18",
                     "partial_session_excluded": None,
                     "meta_symbol": "ACME"})
                with self.store.transaction() as db:
                    db.execute(update(PUBLIC_CACHE).values(
                        fetched_at=int(pinned) - 60,
                        expires_at=int(pinned) + 3600))
                history = market.daily("ACME", yahoo_symbol="ACME",
                                       market="NASDAQ")
                self.assertEqual(history["status"], "ok")
                self.assertFalse(history["cached"])
                self.assertEqual(len(calls), 1)
                self.assertEqual(history["dates"][-1], "2026-12-17")
                self.assertEqual(history["exchange_timezone"],
                                 "America/New_York")

    def test_live_yahoo_mismatched_timezone_cannot_adopt_partial(self):
        # Same bound on the live path: Yahoo meta claiming
        # Asia/Seoul (15:00 UTC) or UTC (17:00 UTC) for a US symbol
        # must not keep Friday's still-open New York bar.
        for zone, hour in (("Asia/Seoul", 15), ("UTC", 17)):
            with self.subTest(zone=zone):
                with self.store.transaction() as db:
                    db.execute(delete(PUBLIC_CACHE))
                pinned = datetime(2026, 12, 18, hour, 0,
                                  tzinfo=timezone.utc).timestamp()
                payload = yahoo_payload(
                    "ACME", end=date(2026, 12, 17),
                    partial=date(2026, 12, 18))
                payload["chart"]["result"][0]["meta"][
                    "exchangeTimezoneName"] = zone

                def transport(url, headers=None, attempts=1,
                              timeout=20, raw=False, max_bytes=0,
                              payload=payload):
                    return payload

                market = self.market(transport,
                                     now_fn=lambda: pinned)
                history = market.daily("ACME", yahoo_symbol="ACME",
                                       market="NASDAQ")
                self.assertEqual(history["status"], "ok")
                self.assertEqual(history["dates"][-1], "2026-12-17")
                self.assertEqual(history["complete_through"],
                                 "2026-12-17")
                self.assertEqual(history["partial_session_excluded"],
                                 "2026-12-18")
                self.assertEqual(history["exchange_timezone"],
                                 "America/New_York")

    def test_live_yahoo_korean_seoul_zone_still_adopts_close(self):
        # The binding must not break a normal Korean listing:
        # Friday 15:00 UTC is Saturday 00:00 in Seoul, so Friday's
        # Seoul session is complete and its close is adopted.
        pinned = datetime(2026, 12, 18, 15, 0,
                          tzinfo=timezone.utc).timestamp()
        payload = yahoo_payload("005930.KS", end=date(2026, 12, 18))
        meta = payload["chart"]["result"][0]["meta"]
        meta["exchangeTimezoneName"] = "Asia/Seoul"
        meta["currency"] = "KRW"

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            return payload

        market = self.market(transport, now_fn=lambda: pinned)
        history = market.daily("005930", yahoo_symbol="005930.KS",
                               market="KOSPI")
        self.assertEqual(history["status"], "ok")
        self.assertEqual(history["dates"][-1], "2026-12-18")
        self.assertEqual(history["complete_through"], "2026-12-18")
        self.assertEqual(history["exchange_timezone"], "Asia/Seoul")


class OfficialBundleTests(Stage3Case):
    def test_sec_bundle_sources_and_dossier(self):
        calls = []
        market = self.market(sec_transport(calls))
        portfolio, macro = market.research_bundles(
            [{"symbol": "ACME", "market": "NASDAQ", "currency": "USD",
              "asset_type": "auto"}], "2026-12-20T00:00:00Z")
        dossier = portfolio["dossiers"]["ACME"]
        self.assertTrue(dossier["records"])
        self.assertTrue(any(
            source["provider"] == "SEC"
            for source in portfolio["sources"]))
        self.assertTrue(any(
            source["kind"] == "filing_excerpt"
            for source in portfolio["sources"]))
        # No FRED key (operator or user) and no news connection:
        # macro stays an explicit partial gap, never faked.
        self.assertEqual(macro["sources"], [])
        self.assertIn("fred_disabled", macro["warnings"][0])
        self.assertIn("뉴스 출처가 호스팅에 연결되지 않아",
                      " ".join(macro["warnings"]))

    def test_dart_bundle_and_daily_limit_partial(self):
        calls = []
        market = self.market(dart_transport(calls))
        portfolio, _ = market.research_bundles(
            [{"symbol": "005930", "market": "KOSPI", "currency": "KRW",
              "asset_type": "auto"}], "2026-12-20T00:00:00Z")
        dossier = portfolio["dossiers"]["005930"]
        self.assertTrue(dossier["records"])
        self.assertTrue(any(
            source["provider"] == "DART"
            for source in portfolio["sources"]))
        # Exhausted daily budget: partial with the reason named.
        # Clear the shared cache first so the budget is really hit.
        from sqlalchemy import delete
        with self.store.transaction() as db:
            db.execute(delete(PUBLIC_CACHE))
            db.execute(delete(PUBLIC_USAGE))
        limited = self.market(
            dart_transport([]),
            settings=replace(self.settings, dart_daily_limit=1))
        portfolio, _ = limited.research_bundles(
            [{"symbol": "005930", "market": "KOSPI", "currency": "KRW",
              "asset_type": "auto"}], "2026-12-20T00:00:00Z")
        joined = " ".join(portfolio["warnings"])
        self.assertIn("일일 요청 한도 소진", joined)

    def test_disabled_sources_and_fund_gap_are_explicit(self):
        settings = replace(
            self.settings, sec_enabled=False, sec_contact="",
            dart_enabled=False, dart_api_key="")
        market = self.market(sec_transport([]), settings=settings)
        portfolio, _ = market.research_bundles([
            {"symbol": "ACME", "market": "NASDAQ", "currency": "USD",
             "asset_type": "auto"},
            {"symbol": "005930", "market": "KOSPI", "currency": "KRW",
             "asset_type": "auto"},
            {"symbol": "SCHD", "market": "NYSE", "currency": "USD",
             "asset_type": "auto"},
        ], "2026-12-20T00:00:00Z")
        joined = " ".join(portfolio["warnings"])
        self.assertIn("SEC 수집이 활성화되지 않아", joined)
        self.assertIn("DART 운영자 키가 활성화되지 않아", joined)
        self.assertIn("공식 상품문서 수집이 호스팅에 연결되지 않아",
                      joined)
        self.assertEqual(portfolio["sources"], [])


def deep_model_transport(calls):
    """Role-aware fake model: grounded insight, supporting reviews."""
    def transport(url, headers, payload, seconds):
        calls.append(payload)
        role = payload["text"]["format"]["name"]
        body = json.loads(payload["input"])
        # Minimum transmission: no quantity/value/weight/account.
        for private in ("quantity", "value_krw", "weight_pct",
                        "example.test", "account_id"):
            assert private not in payload["input"], (role, private)
        if role == "issuer":
            source = next(
                row for row in body["sources"]
                if row["kind"] in ("financial", "financial_summary",
                                   "filing_excerpt"))
            data = {"insights": [{
                "topic": "growth", "title": "매출 논점",
                "kind": "inference",
                "observation": "공시 자료에서 매출 항목이 확인되었습니다.",
                "interpretation": "현금 회수 여부를 함께 확인해야 합니다.",
                "mechanism": "수요가 이어지면 매출과 현금 유입으로 "
                             "연결될 가능성이 있습니다.",
                "horizon": "다음 보고기간 이행 여부에 따라 달라집니다.",
                "countercase": "현금 회수가 지연될 수 있습니다.",
                "monitor": "다음 보고서의 영업현금흐름을 확인합니다.",
                "impact": "uncertain",
                "evidence_ids": [source["id"]]}]}
        elif role.endswith("_review"):
            sources = {row["id"]: row for row in body["sources"]}
            data = {"decisions": [{
                "item_id": item["item_id"], "supported": True,
                "portfolio_linked": role == "synthesis_review",
                "duplicate_of": "", "reason": "합성 검토 결과",
                "quotes": [{"evidence_id": key, "field": "content",
                            "quote": sources[key]["content"]}
                           for key in item["evidence_ids"]
                           if key in sources],
            } for item in body["items"]]}
        else:  # macro / synthesis: no macro sources are connected
            data = {"summary": "", "findings": [], "conflicts": [],
                    "watchlist": [], "limitations": ["자료 부족"]}
        return 200, {
            "status": "completed", "model": "gpt-5.4-mini",
            "service_tier": "default",
            "usage": {"input_tokens": 1000, "output_tokens": 200,
                      "input_tokens_details": {"cached_tokens": 0}},
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(data)}]}],
        }

    return transport


class DeepIntegrationTests(Stage3Case):
    PORTFOLIO = {"as_of": "2026-12-01", "basis": "priced", "fx": "1400",
                 "positions": [{"symbol": "ACME", "market": "NASDAQ",
                                "currency": "USD", "quantity": "2",
                                "price": "10"}]}

    def setUp(self):
        super().setUp()
        self.queue = Queue(self.store)
        self.app = create_app(self.settings, self.store)
        self.admin = Visitor(self.app, "owner")
        self.assertEqual(self.admin.post(
            "/session", {"consent_version": consent_version("off")}).status_code,
            204)
        self.assertEqual(self.admin.request(
            "PUT", "/admin/ai", {"enabled": True}).status_code, 204)

    def member(self, name, *, deep=True):
        invite = self.admin.post(
            "/admin/invites", {"email": name + "@example.test"}).json()
        member = Visitor(self.app, name)
        self.assertEqual(member.post("/session", {
            "code": invite["code"],
            "consent_version": consent_version("off")}).status_code, 204)
        if deep:
            account_id = member.get("/session").json()["account_id"]
            self.assertEqual(self.admin.request(
                "PUT", f"/admin/members/{account_id}/deep",
                {"enabled": True}).status_code, 204)
        saved = member.request(
            "PUT", "/portfolio",
            {"expected_revision": None, "data": self.PORTFOLIO})
        report = member.post(
            "/reports", {"revision": saved.json()["revision"]})
        self.assertEqual(report.status_code, 201, report.text)
        return member, report.json()

    def data_transport(self, calls):
        sec = sec_transport(calls)

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            if urlsplit(url).hostname == "query1.finance.yahoo.com":
                calls.append(url)
                return yahoo_payload()
            return sec(url, headers=headers, attempts=attempts,
                       timeout=timeout, raw=raw, max_bytes=max_bytes)

        return transport

    def test_deep_real_sources_partial_and_no_cross_user_reuse(self):
        alice, report_a = self.member("alice")
        bob, report_b = self.member("bob")
        data_calls, model_calls = [], []
        market = self.market(self.data_transport(data_calls))

        def run(member, report):
            queued = member.post("/jobs", {
                "kind": "deep", "report_id": report["id"],
                "intent": str(uuid4())})
            self.assertEqual(queued.status_code, 202, queued.text)
            claimed = self.queue.claim()
            self.assertIsNotNone(claimed)
            before_model = len(model_calls)
            before_data = len(data_calls)
            execute(
                self.queue, *claimed[:2],
                provider_factory=lambda mode: OpenAIProvider(
                    self.settings,
                    transport=deep_model_transport(model_calls),
                    encoder=WordEncoder()),
                market=market)
            detail = member.get(f"/jobs/{queued.json()['id']}").json()
            return detail, len(model_calls) - before_model, \
                len(data_calls) - before_data

        detail_a, model_a, data_a = run(alice, report_a)
        self.assertEqual(detail_a["status"], "partial", detail_a)
        self.assertGreater(model_a, 0)
        self.assertGreater(data_a, 0)
        deep_a = alice.get(f"/reports/{report_a['id']}").json()["deep"]
        self.assertEqual(deep_a["status"], "partial")
        report = deep_a["report"]
        self.assertFalse(report["synthetic"])
        self.assertTrue(any(source["provider"] == "SEC"
                            for source in report["sources"]))
        self.assertTrue(any("fred_disabled" in reason
                            or "뉴스 출처" in reason
                            for reason in report["partial_reasons"]))
        self.assertEqual(
            report["section_status"]["technical_analysis"]["status"],
            "completed")
        # Second account, same symbol: the public payloads come
        # from the shared cache, but the analysis is generated
        # again -- deep results are never reused across users.
        detail_b, model_b, data_b = run(bob, report_b)
        self.assertEqual(detail_b["status"], "partial", detail_b)
        self.assertGreater(model_b, 0)
        self.assertEqual(data_b, 0)
        deep_b = bob.get(f"/reports/{report_b['id']}").json()["deep"]
        self.assertFalse(deep_b["report"]["synthetic"])
        # Shared cache carries no account identity.
        with self.store.transaction(read_only=True) as db:
            rows = db.execute(select(PUBLIC_CACHE)).mappings().all()
            usage = db.execute(select(USAGE)).mappings().all()
        self.assertTrue(rows)
        for row in rows:
            for private in ("alice", "bob", "example.test"):
                self.assertNotIn(private, row["source"])
                self.assertNotIn(private.encode(),
                                 bytes(row["payload"]))
        # Ledger settled actual usage for both jobs, nothing held.
        self.assertEqual(len(usage), 2)
        for row in usage:
            self.assertGreater(row["spent"], 0)
            self.assertEqual((row["held"], row["uncertain"]), (0, False))


    def test_finish_grace_saves_partial_not_completed(self):
        alice, report = self.member("alice")
        queued = alice.post("/jobs", {
            "kind": "deep", "report_id": report["id"],
            "intent": str(uuid4())})
        job_id, lease, _ = self.queue.claim()
        with self.store.transaction() as db:
            db.execute(update(JOBS).where(
                JOBS.c.id == job_id).values(lease_until=epoch() - 10))
        # The reaper must not requeue/terminalize a deep job
        # inside its partial-save grace.
        self.assertIsNone(self.queue.claim())
        self.queue.finish(
            job_id, lease, "partial",
            {"report": {"partial_reasons": ["deadline"]},
             "markdown": "partial"}, "stage_incomplete")
        detail = alice.get(f"/jobs/{queued.json()['id']}").json()
        self.assertEqual(detail["status"], "partial")
        self.assertEqual(
            alice.get(f"/reports/{report['id']}").json()
            ["deep"]["status"], "partial")
        bob, report_b = self.member("bob")
        queued_b = bob.post("/jobs", {
            "kind": "deep", "report_id": report_b["id"],
            "intent": str(uuid4())})
        job_id, lease, _ = self.queue.claim()
        with self.store.transaction() as db:
            db.execute(update(JOBS).where(
                JOBS.c.id == job_id).values(lease_until=epoch() - 10))
        self.queue.finish(
            job_id, lease, "completed",
            {"report": {}, "markdown": "late"})
        detail = bob.get(f"/jobs/{queued_b.json()['id']}").json()
        self.assertEqual(
            (detail["status"], detail["reason"]),
            ("failed", "deadline"))

    def test_selective_opening_permission_and_gate(self):
        # No per-account permission: refused even with gates on.
        carol, report = self.member("carol", deep=False)
        refused = carol.post("/jobs", {
            "kind": "deep", "report_id": report["id"],
            "intent": str(uuid4())})
        self.assertEqual(refused.status_code, 403)
        # Permission granted but operator deep gate off: refused.
        dave, report_d = self.member("dave")
        # Operator deep gate closed on redeploy: a fresh app (and
        # store) over the same database/accounts must refuse the
        # deep job. create_app refuses a settings/store mismatch,
        # so the gated settings get their own Store.
        gated_settings = replace(self.settings,
                                 deep_provider_enabled=False)
        gated_store = Store(gated_settings)
        self.addCleanup(gated_store.engine.dispose)
        gated = create_app(gated_settings, gated_store)
        dave = Visitor(gated, "dave")
        self.assertEqual(dave.post(
            "/session", {"consent_version": consent_version("off")}).status_code,
            204)
        refused = dave.post("/jobs", {
            "kind": "deep", "report_id": report_d["id"],
            "intent": str(uuid4())})
        self.assertEqual(refused.status_code, 403)
        profile = dave.get("/session").json()
        self.assertTrue(profile["deep_allowed"])
        self.assertFalse(profile["deep_enabled"])


class Stage3FixTests(Stage3Case):
    def test_dart_raw_error_not_cached_and_poisoned_row_evicted(self):
        calls = []

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            calls.append(url)
            return (b"<result><status>020</status>"
                    b"<message>daily limit</message></result>")

        adapter = OfficialCacheAdapter(
            self.cache(transport), self.settings)
        url = "https://opendart.fss.or.kr/api/corpCode.xml"
        params = {"crtfc_key": DART_KEY}
        # Simulate a row poisoned before raw validation existed.
        cache = adapter.cache
        key = _cache_key("DART", _sanitized(url, params), True)
        cache.write(key, "DART", _sanitized(url, params),
                    b"<result><status>020</status></result>", 86400)
        for _ in range(2):
            with self.assertRaises(OfficialError) as refused:
                adapter.get(url, provider="DART", params=params,
                            raw=True, ttl=86400)
            self.assertEqual(refused.exception.code, "dart_daily_limit")
        # Poisoned row evicted, then each call retries live: the
        # error is never replayed from cache for 24h.
        self.assertEqual(len(calls), 2)
        with self.store.transaction(read_only=True) as db:
            self.assertEqual(
                db.execute(select(PUBLIC_CACHE)).mappings().all(), [])
        # document.xml key error maps to its status, not ZIP_EXPECTED.
        def bad_key(url, headers=None, attempts=1, timeout=20,
                    raw=False, max_bytes=0):
            return b'{"status":"010","message":"bad key"}'

        adapter = OfficialCacheAdapter(
            self.cache(bad_key), self.settings)
        with self.assertRaises(OfficialError) as refused:
            adapter.get(
                "https://opendart.fss.or.kr/api/document.xml",
                provider="DART", raw=True, ttl=86400,
                params={"crtfc_key": DART_KEY,
                        "rcept_no": "20261116000001"})
        self.assertEqual(refused.exception.code, "dart_status_010")

    def test_route_hardening_and_forced_sec_user_agent(self):
        seen = []

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            seen.append((url, headers))
            return {"0": {"ticker": "ACME", "cik_str": 123}}

        adapter = OfficialCacheAdapter(
            self.cache(transport), self.settings)
        adapter.get(
            "https://www.sec.gov/files/company_tickers.json",
            provider="SEC",
            headers={"User-Agent": "Mozilla/5.0 evil"})
        self.assertEqual(
            seen[0][1]["User-Agent"],
            "Equity Lens research " + CONTACT)
        bad = [
            ("https://www.sec.gov/Archives/edgar/data/../secret",
             "SEC", None),
            ("https://www.sec.gov/Archives/edgar/%2e%2e%2fsecret",
             "SEC", None),
            ("https://data.sec.gov/submissions/CIK0000000123.json",
             "SEC", {"evil": "1"}),
            ("https://data.sec.gov/api/xbrl/frames/us-gaap.json",
             "SEC", None),
            ("https://opendart.fss.or.kr/api/list.json", "DART",
             {"crtfc_key": DART_KEY, "corp_code": "00000001",
              "evil": "1"}),
            ("https://opendart.fss.or.kr/api/list.json", "DART",
             {"crtfc_key": "wrong", "corp_code": "00000001"}),
            ("https://opendart.fss.or.kr/api/../api/list.json",
             "DART", {"crtfc_key": DART_KEY}),
        ]
        for url, provider, params in bad:
            with self.assertRaises(OfficialError, msg=url):
                adapter.get(url, provider=provider, params=params)
        self.assertEqual(len(seen), 1)

    def test_response_too_large_is_named(self):
        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            raise ValueError("response too large")

        cache = self.cache(transport)
        with self.assertRaises(FeedUnavailable) as refused:
            cache.fetch_live(
                "SEC",
                "https://data.sec.gov/api/xbrl/companyfacts/"
                "CIK0000000123.json")
        self.assertEqual(refused.exception.code,
                         "sec_response_too_large")

    def test_concurrent_same_key_single_live_fetch(self):
        import threading
        calls = []
        entered = threading.Event()
        release = threading.Event()

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            calls.append(url)
            entered.set()
            release.wait(5)
            return {"ok": True}

        cache = self.cache(transport)
        url = "https://data.sec.gov/submissions/CIK0000000123.json"
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(cache.get("SEC", url)))
            for _ in range(2)]
        threads[0].start()
        self.assertTrue(entered.wait(5))
        threads[1].start()
        release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(results, [{"ok": True}, {"ok": True}])
        self.assertEqual(len(calls), 1)

    def test_safe_input_structure_limits(self):
        payload = {
            "positions": [{"symbol": "ACME", "market": "NASDAQ",
                           "currency": "USD", "quantity": "9",
                           "weight_pct": 50}],
            "sources": [{"id": "Eabc123", "provider": "SEC",
                         "title": "t" * 900, "kind": "financial",
                         "content": "revenue 100",
                         "symbols": ["ACME", "bad symbol!"],
                         "primary": True}],
            "source_groups": {"portfolio": ["Eabc123", "Evil"],
                              "macro": "Eabc123",
                              "evil": ["Eabc123"]},
            "warnings": ["ok warning", "mail me a@b.example",
                         {"nested": "x"}, "w" * 900],
            "items": [{"item_id": "I1", "evidence_ids": ["Eabc123"],
                       "claim": "c" * 2000}],
        }
        clean = _safe_input(payload)
        self.assertEqual(clean["positions"], [{
            "symbol": "ACME", "market": "NASDAQ", "currency": "USD"}])
        self.assertEqual(clean["source_groups"],
                         {"portfolio": ["Eabc123"], "macro": []})
        self.assertEqual(clean["warnings"][0], "ok warning")
        self.assertEqual(len(clean["warnings"]), 2)
        self.assertLessEqual(len(clean["warnings"][1]), 300)
        self.assertLessEqual(len(clean["sources"][0]["title"]), 500)
        self.assertEqual(clean["sources"][0]["symbols"], ["ACME"])
        self.assertLessEqual(len(clean["items"][0]["claim"]), 1000)

    def test_slow_collection_ends_partial_with_deadline_reason(self):
        fake = [float(epoch())]
        calls = []

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            calls.append(url)
            fake[0] += 45  # slow sequential collection
            if "corpCode.xml" in url:
                return zipped(
                    "CORPCODE.xml",
                    "<result><list><corp_code>00000001</corp_code>"
                    "<stock_code>005930</stock_code></list></result>")
            if urlsplit(url).hostname in (
                    "query1.finance.yahoo.com",
                    "fchart.stock.naver.com",
                    "api.stock.naver.com"):
                raise NetworkError(403)
            raise NetworkError(0, category="timeout")

        cache = SharedPublicCache(
            self.store, transport=transport,
            sleep=lambda seconds: fake.__setitem__(
                0, fake[0] + seconds),
            now_fn=lambda: fake[0])
        market = RealMarket(self.settings, cache,
                            now_fn=lambda: fake[0])
        snapshot = {"as_of": "2026-12-01", "positions": [{
            "symbol": "005930", "name": "합성전자", "market": "KOSPI",
            "currency": "KRW", "price_quality": "synthetic",
            "weight_pct": 100.0, "quantity": "1", "price": "10",
            "value_krw": "10"}]}
        base = {"report_at": "2026-12-20T00:00:00Z",
                "scenario": scenario_report(
                    snapshot, "2026-12-20T00:00:00Z",
                    reason="synthetic")}

        def call(role, body, contract):
            raise StopWork("deadline_partial")

        status, packet = deep_report(
            snapshot, base, market, call,
            deadline=fake[0] + 180, now_fn=lambda: fake[0])
        self.assertEqual(status, "partial")
        joined = " ".join(packet["report"]["partial_reasons"])
        self.assertIn("마감", joined)
        self.assertIn("마감", packet["markdown"])
        self.assertFalse(packet["report"]["complete"])

    def test_absorbed_stop_work_reason_survives_before_price_deadline(self):
        # Repro window: sources are in hand and the price deadline
        # (lease-15s) has not passed, but the model stage refuses a
        # new call. The refusal code and its human cause must reach
        # partial_reasons and the markdown, not collapse to
        # "[StopWork]" -- for the deadline and for quota/call caps.
        for code, marker in (("deadline_partial", "마감"),
                             ("call_limit", "호출 상한"),
                             ("output_limit", "출력 상한")):
            with self.subTest(code=code):
                now = float(epoch())
                snapshot = {"as_of": "2026-12-01", "positions": [{
                    "symbol": "FAMALPHA", "name": "합성전자",
                    "market": "NASDAQ", "currency": "USD",
                    "price_quality": "synthetic",
                    "asset_type": "company", "weight_pct": 100.0,
                    "quantity": "1", "price": "10", "value_krw": "10"}]}
                base = {"report_at": "2026-12-20T00:00:00Z",
                        "scenario": scenario_report(
                            snapshot, "2026-12-20T00:00:00Z",
                            reason="synthetic")}

                def call(role, body, contract, code=code):
                    raise StopWork(code)

                status, packet = deep_report(
                    snapshot, base, SyntheticMarket(), call,
                    deadline=now + 30, now_fn=lambda: now)
                self.assertEqual(status, "partial")
                joined = " ".join(packet["report"]["partial_reasons"])
                self.assertIn(code, joined)
                self.assertIn(marker, joined)
                self.assertIn(code, packet["markdown"])
                self.assertIn(marker, packet["markdown"])
                # No internal type name anywhere user-facing, in
                # any bracket/parenthesis form.
                self.assertNotIn("StopWork", joined)
                self.assertNotIn("StopWork", packet["markdown"])

    def test_error_code_stop_work_allowlist_and_fake_class(self):
        from agents import _STOP_WORK_CODES, error_code
        from hosted.analysis import STOP_WORK_REASONS
        # The allowlist, the human reasons and the codes the
        # queue/provider/analysis can raise are one set of 13.
        self.assertEqual(len(_STOP_WORK_CODES), 15)
        self.assertEqual(set(STOP_WORK_REASONS), set(_STOP_WORK_CODES))
        for code in sorted(_STOP_WORK_CODES):
            self.assertEqual(error_code(StopWork(code)), code)
        # An unknown snake_case code from a genuine StopWork
        # collapses instead of reaching the user verbatim.
        self.assertEqual(error_code(StopWork("invented_reason")),
                         "analysis_interrupted")
        # A look-alike class named StopWork is not trusted even
        # with an allowlisted code.
        def fake_init(self, code):
            Exception.__init__(self, code)
            self.code = code

        fake = type("StopWork", (Exception,), {"__init__": fake_init})
        self.assertEqual(error_code(fake("call_limit")),
                         "analysis_interrupted")

    def test_execute_keeps_every_stop_work_reason_distinct(self):
        # lease_lost / usage_unconfirmed / analysis_unavailable
        # used to collapse to analysis_interrupted in the job
        # detail; every explained refusal now stays distinct,
        # and only an unknown code collapses.
        for code in ("lease_lost", "usage_unconfirmed",
                     "analysis_unavailable", "invented_reason"):
            with self.subTest(code=code):
                finished = []

                class FakeQueue:
                    def payload(self, job_id, lease):
                        raise StopWork(code)

                    def finish(self, job_id, lease, status,
                               payload=None, reason=None):
                        finished.append((status, reason))

                execute(FakeQueue(), "job", "lease")
                expected = (code if code != "invented_reason"
                            else "analysis_interrupted")
                self.assertEqual(finished, [("failed", expected)])

    def test_safe_input_drops_korean_holdings_from_derived_only(self):
        payload = {
            "positions": [{"symbol": "ACME", "market": "NASDAQ",
                           "currency": "USD"}],
            "sources": [{"id": "Eabc123", "provider": "SEC",
                         "title": "공시", "kind": "filing_excerpt",
                         # Public filing text keeps its figures.
                         "content": "지분 비중 55.5% 수량 777주 "
                                    "평가액 888원이 공시됐다."}],
            "warnings": [
                "비중 55.5% 수량 777주 평가액 888원",
                "출처 예산으로 3개 자료를 AI 입력에서 제외했습니다.",
                "비중이 큰 종목부터 분석했습니다.",
                "보유 수량 기준일로 되돌린 백테스트가 아닙니다.",
                "거시 출처가 연결되지 않아 부분 완료입니다."],
            "sector_questions": ["시장 점유율 비중은 어떻게 변했는가?",
                                 "내 비중 55.5%를 줄여야 하는가?"],
            "items": [{"item_id": "I1", "evidence_ids": ["Eabc123"],
                       "claim": "평가액 888원 규모로 보유 중",
                       "assessment": "공시 수치와 일치합니다."}],
            "portfolio_agent": {"findings": [{
                "subject": "논점", "claim": "수량 777주를 보유했다.",
                "counterpoint": "경로가 실현되지 않을 수 있습니다.",
                "evidence_ids": ["Eabc123"]}]},
        }
        clean = _safe_input(payload)
        self.assertIn("비중 55.5%", clean["sources"][0]["content"])
        self.assertEqual(clean["warnings"], payload["warnings"][1:])
        self.assertEqual(clean["sector_questions"],
                         [payload["sector_questions"][0]])
        self.assertNotIn("claim", clean["items"][0])
        self.assertEqual(clean["items"][0]["assessment"],
                         "공시 수치와 일치합니다.")
        finding = clean["portfolio_agent"]["findings"][0]
        self.assertNotIn("claim", finding)
        self.assertIn("counterpoint", finding)



class TermsTests(unittest.TestCase):
    def test_terms_disclose_deep_transmission_and_shared_cache(self):
        payload = terms_payload()
        joined = " ".join(
            section["body"] for section in payload["sections"])
        self.assertIn("심층", joined)
        self.assertNotIn("심층 분석은 현재 실모델로 전송되지", joined)
        self.assertIn("공유 캐시", joined)
        self.assertEqual(TERMS_VERSION, "2026-12-20-draft-9")
        self.assertIn("파생된 관찰·논점·경고 문구", joined)
        self.assertIn("요약은 위 비중 %만 전송하고, 심층은 비중도 "
                      "전송하지 않습니다", joined)
        self.assertNotIn("평가액·비중 같은 절대 금액", joined)


if __name__ == "__main__":
    unittest.main()


class LaggingHostedSeriesTests(Stage3Case):
    """Inspection B P2-1, hosted side: unpublished final bar."""

    def test_lagging_series_short_ttl_then_final_close(self):
        # Monday 2026-12-21 16:05 New York (21:05 UTC): session
        # completed, provider still returns only Friday's bar.
        clock = [datetime(2026, 12, 21, 21, 5,
                          tzinfo=timezone.utc).timestamp()]
        payloads = [yahoo_payload("ACME", end=date(2026, 12, 18)),
                    yahoo_payload("ACME", end=date(2026, 12, 21))]
        calls = []

        def transport(url, headers=None, attempts=1, timeout=20,
                      raw=False, max_bytes=0):
            calls.append(url)
            return payloads[min(len(calls) - 1, 1)]

        market = self.market(transport, now_fn=lambda: clock[0])
        first = market.daily("ACME", yahoo_symbol="ACME",
                             market="NASDAQ")
        self.assertEqual(first["dates"][-1], "2026-12-18")
        self.assertEqual(first["complete_through"], "2026-12-18")
        # Pin the shared-cache row to the test clock (write uses the
        # real clock): fetched at the pinned instant, short expiry.
        with self.store.transaction() as db:
            db.execute(update(PUBLIC_CACHE).values(
                fetched_at=int(clock[0]),
                expires_at=int(clock[0]) + 900))
        clock[0] += 300  # inside lagging TTL: negative cache serves
        again = market.daily("ACME", yahoo_symbol="ACME",
                             market="NASDAQ")
        self.assertTrue(again["cached"])
        self.assertEqual(len(calls), 1)
        clock[0] += 700  # past it: final close refetched, not 24h
        later = market.daily("ACME", yahoo_symbol="ACME",
                             market="NASDAQ")
        self.assertFalse(later["cached"])
        self.assertEqual(later["dates"][-1], "2026-12-21")
        self.assertEqual(later["complete_through"], "2026-12-21")
        self.assertEqual(len(calls), 2)
