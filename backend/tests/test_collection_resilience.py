"""PR 3 regressions: transport policy, rate limits, failure labels,
SEC/DART retry + partial collection, identity/freshness, calc wording.

Synthetic payloads and fake transports only; no network, no real keys.
"""
import json
import subprocess
import time as time_module
from datetime import date, datetime, time, timedelta, timezone
from email.message import Message
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import collectors
import common
import official_sources
from collectors import CollectionError, filter_evidence, fred, macro_bundle, reset_yahoo_cache, rss, yahoo
from common import NetworkError, ProviderGate, canonical_url, provider_for_url, reset_provider_gate
from official_sources import DART, OfficialError, PublicCache
from price_history import get_price_history
from price_history_sources import fetch_nasdaq, fetch_naver, fetch_naver_us
from research_runtime import _collect_with_retry
from technical_analysis import analyze_technical


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.payload if size < 0 else self.payload[:size]


def http_error(code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return HTTPError("https://example.com/", code, "fixture", headers, None)


class ResilienceCase(TestCase):
    def setUp(self):
        reset_provider_gate()
        reset_yahoo_cache()
        self.addCleanup(reset_provider_gate)
        self.addCleanup(reset_yahoo_cache)


class TransportPolicyTests(ResilienceCase):
    def test_canonical_url_blocks_private_loopback_linklocal_spellings(self):
        for url in (
            "http://127.0.0.1/admin", "http://2130706433/", "http://0x7f000001/",
            "http://0177.0.0.1/", "http://127.1/", "https://[::1]/",
            "https://[::ffff:127.0.0.1]/", "http://10.0.0.5/", "http://192.168.1.1/",
            "http://172.16.0.1/", "http://169.254.169.254/latest/meta-data/",
            "http://[fe80::1]/", "http://0.0.0.0/", "https://localhost:8000/",
            "https://printer.local/", "https://metadata.google.internal/",
            # Shared address space (CGNAT 100.64.0.0/10) is neither
            # is_private nor is_reserved, yet is not a public target;
            # same for documentation/benchmarking/multicast ranges.
            "http://100.64.0.1/", "http://100.127.255.254/",
            "http://1681915905/", "https://[::ffff:100.64.0.1]/",
            "http://192.0.2.1/", "http://198.51.100.1/",
            "http://203.0.113.1/", "http://198.18.0.1/",
            "http://224.0.0.1/", "https://[ff02::1]/",
            "https://[2001:db8::1]/",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                canonical_url(url)
        self.assertEqual(canonical_url("https://example.com/a?utm_source=x&b=1"),
                         "https://example.com/a?b=1")
        self.assertEqual(canonical_url("https://8.8.8.8/dns"), "https://8.8.8.8/dns")
        self.assertEqual(canonical_url("https://1.1.1.1/dns"), "https://1.1.1.1/dns")
        self.assertEqual(canonical_url("https://[2606:4700:4700::1111]/dns"),
                         "https://[2606:4700:4700::1111]/dns")

    def test_public_only_blocks_before_opening_a_socket(self):
        with patch("common._open_url") as opener:
            with self.assertRaises(ValueError):
                common.request("http://127.0.0.1:11434/api/version", public_only=True)
            opener.assert_not_called()
            # The local model endpoint stays reachable without public_only.
            opener.return_value = FakeResponse({"version": "fixture"})
            self.assertEqual(common.request("http://127.0.0.1:11434/api/version", attempts=1),
                             {"version": "fixture"})

    def test_redirect_is_an_error_not_followed(self):
        with patch("common._open_url", side_effect=http_error(302)):
            with self.assertRaises(NetworkError) as caught:
                common.request("https://example.com/feed", attempts=1, public_only=True)
        self.assertEqual(caught.exception.status, 302)
        self.assertEqual(caught.exception.category, "redirect")

    def test_response_size_cap_applies_to_collectors_and_official(self):
        big = FakeResponse(b"x" * 100)
        with patch("common._open_url", return_value=big):
            self.assertIsNone(collectors.request("https://example.com/feed", raw=True,
                                                 attempts=1, max_bytes=10))
            self.assertIn("response too large", collectors.request_error_label())
        with patch("common._open_url", return_value=FakeResponse(b"x" * 100)):
            with self.assertRaises(ValueError):
                official_sources.request("https://www.sec.gov/Archives/x.htm",
                                         raw=True, attempts=1, max_bytes=10)

    def test_collectors_request_distinguishes_400_429_timeout(self):
        cases = [
            (NetworkError(400), "HTTP 400"),
            (NetworkError(429), "HTTP 429 (rate limit)"),
            (NetworkError(0, category="timeout"), "timeout"),
            (NetworkError(0, category="connection"), "connection"),
        ]
        for error, expected in cases:
            with self.subTest(expected=expected), \
                    patch("collectors._transport_request", side_effect=error):
                self.assertIsNone(collectors.request("https://example.com/x", attempts=1))
                self.assertIn(expected, collectors.request_error_label())


class ProviderGateTests(ResilienceCase):
    def test_minimum_interval_spacing_with_fake_clock(self):
        gate = ProviderGate({"yahoo": 0.5})
        clock = [100.0]
        sleeps = []
        gate.acquire("yahoo", sleep=sleeps.append, clock=lambda: clock[0])
        gate.acquire("yahoo", sleep=sleeps.append, clock=lambda: clock[0])
        gate.acquire("yahoo", sleep=sleeps.append, clock=lambda: clock[0])
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_circuit_breaker_fails_fast_then_recovers(self):
        gate = ProviderGate({"yahoo": 0.0})
        clock = [0.0]
        gate.note_rate_limited("yahoo", 60, clock=lambda: clock[0])
        with self.assertRaises(NetworkError) as caught:
            gate.acquire("yahoo", sleep=Mock(), clock=lambda: clock[0])
        self.assertEqual(caught.exception.category, "circuit_open")
        self.assertEqual(caught.exception.status, 429)
        # The rate-limited request's own retry is not blocked by its circuit.
        gate.acquire("yahoo", sleep=Mock(), clock=lambda: clock[0], is_retry=True)
        clock[0] = 61.0
        gate.acquire("yahoo", sleep=Mock(), clock=lambda: clock[0])
        gate.note_rate_limited("yahoo", 60, clock=lambda: clock[0])
        gate.note_success("yahoo")
        self.assertEqual(gate.cooldown_remaining("yahoo", clock=lambda: clock[0]), 0.0)

    def test_gate_max_wait_refuses_without_reserving(self):
        gate = ProviderGate({"yahoo": 0.5})
        clock = [100.0]
        sleeps = []
        gate.acquire("yahoo", sleep=sleeps.append, clock=lambda: clock[0])
        # Next slot is 0.5s out; a 0.2s budget refuses as deadline
        # and must not push the queue further back.
        with self.assertRaises(NetworkError) as caught:
            gate.acquire("yahoo", sleep=sleeps.append,
                         clock=lambda: clock[0], max_wait=0.2)
        self.assertEqual(caught.exception.category, "deadline")
        self.assertEqual(sleeps, [])
        gate.acquire("yahoo", sleep=sleeps.append, clock=lambda: clock[0])
        self.assertEqual(sleeps, [0.5])

    def test_request_deadline_bounds_gate_wait_and_socket_timeout(self):
        # A short 429 cooldown (<=2s) would normally be slept through
        # inside the gate, extending past a caller's deadline.
        common.provider_gate.note_rate_limited("yahoo", 1.5)
        with patch("common._open_url") as opener:
            with self.assertRaises(NetworkError) as caught:
                common.request(
                    "https://query1.finance.yahoo.com/x", attempts=1,
                    timeout=8, deadline=time_module.time() + 0.2)
        opener.assert_not_called()
        self.assertEqual(caught.exception.category, "deadline")
        # With room to wait, the socket timeout shrinks to what
        # remains after the gate instead of the full timeout.
        reset_provider_gate()
        seen = {}

        def opener(req, timeout=None):
            seen["timeout"] = timeout
            return FakeResponse({"ok": True})

        with patch("common._open_url", side_effect=opener):
            result = common.request(
                "https://query1.finance.yahoo.com/x", attempts=1,
                timeout=8, deadline=time_module.time() + 0.5)
        self.assertEqual(result, {"ok": True})
        self.assertLessEqual(seen["timeout"], 0.5)

    def test_provider_buckets_by_host(self):
        self.assertEqual(provider_for_url("https://query1.finance.yahoo.com/x"), "yahoo")
        self.assertEqual(provider_for_url("https://data.sec.gov/x"), "sec")
        self.assertEqual(provider_for_url("https://opendart.fss.or.kr/api/list.json"), "dart")
        self.assertEqual(provider_for_url("https://api.stock.naver.com/x"), "naver")
        self.assertIsNone(provider_for_url("http://127.0.0.1:11434/api/chat"))
        # Model APIs keep their own retry handling; they are not gated.
        self.assertIsNone(provider_for_url("https://api.openai.com/v1/responses"))

    def test_empty_bundle_retry_backs_off(self):
        sleeps = []
        calls = []

        def collector():
            calls.append(1)
            return {"sources": [], "warnings": ["empty fixture"]}

        bundle = _collect_with_retry(collector, sleep=sleeps.append, backoff_seconds=7)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [7])
        self.assertEqual(bundle["collection_attempts"], 2)
        self.assertIn("collection_error", bundle)

    def test_cached_yahoo_failure_tries_naver_before_returning(self):
        alternate = {"provider": "네이버페이 증권(미국)",
                     "url": "https://m.stock.naver.com/worldstock/stock/ACME/total",
                     "price": "120", "observed_at": datetime.now(timezone.utc).isoformat(),
                     "currency": "USD"}
        with patch("collectors._yahoo_worker", return_value=([], ["Yahoo 실패"])), \
                patch("collectors.fetch_naver_quote", side_effect=[ValueError("down"), alternate]) as naver:
            items, _ = yahoo("ACME", 0)
            self.assertFalse(any(i.get("kind") == "quote" for i in items))
            # Second call hits the 300s failure cache; Naver is tried first
            # instead of the cache blocking the fallback.
            items, warnings = yahoo("ACME", 0)
        self.assertEqual(naver.call_count, 2)
        self.assertTrue(any(i.get("kind") == "quote" for i in items))
        self.assertTrue(any("네이버" in w for w in warnings))

    def test_cached_yahoo_failure_expiry_not_extended_by_naver_attempts(self):
        import time as time_module
        key = ("ACME", 0, True, None)
        failed_at = time_module.monotonic() - 290
        collectors._YAHOO_CACHE[key] = (failed_at, ([], ["Yahoo 실패"]))
        with patch("collectors.fetch_naver_quote", side_effect=ValueError("down")):
            yahoo("ACME", 0)
            yahoo("ACME", 0)
        # The negative-cache timestamp stays at the original failure,
        # so expiry is fixed instead of sliding forward on each attempt.
        self.assertEqual(collectors._YAHOO_CACHE[key][0], failed_at)
        # Once 300s have passed since that failure, Yahoo is retried.
        collectors._YAHOO_CACHE[key] = (time_module.monotonic() - 301,
                                       ([], ["Yahoo 실패"]))
        quote = {"kind": "quote", "provider": "Yahoo Finance", "id": "Efixture"}
        with patch("collectors._yahoo_worker", return_value=([quote], [])) as worker:
            items, _ = yahoo("ACME", 0)
        worker.assert_called_once()
        self.assertTrue(any(i.get("kind") == "quote" for i in items))

    def test_yahoo_circuit_skips_worker_and_tries_naver(self):
        common.provider_gate.note_rate_limited("yahoo", 60)
        alternate = {"provider": "네이버페이 증권(미국)",
                     "url": "https://m.stock.naver.com/worldstock/stock/ACME/total",
                     "price": "120", "observed_at": datetime.now(timezone.utc).isoformat(),
                     "currency": "USD"}
        with patch("collectors._yahoo_worker") as worker, \
                patch("collectors.fetch_naver_quote", return_value=alternate):
            items, warnings = yahoo("ACME", 0)
        worker.assert_not_called()
        self.assertTrue(any(i.get("kind") == "quote" for i in items))
        self.assertIn("회로차단", items[0]["fallback_reason"])
        self.assertFalse(any("회로차단" in w for w in warnings))


class FailureLabelTests(ResilienceCase):
    def test_rss_and_fred_labels_survive(self):
        with patch("collectors._transport_request", side_effect=NetworkError(429)):
            with self.assertRaises(CollectionError) as caught:
                rss("Fixture", "https://example.com/feed.xml")
        self.assertIn("HTTP 429", caught.exception.label)
        with patch("collectors._transport_request", side_effect=NetworkError(0, category="timeout")):
            with self.assertRaises(CollectionError) as caught:
                fred("DGS2", "fixture-key")
        self.assertIn("timeout", caught.exception.label)

    def test_macro_bundle_warning_names_the_http_cause(self):
        config = {"macro_feeds": [{"name": "FixtureFeed", "url": "https://example.com/feed.xml"}],
                  "macro_symbols": [], "fred_series": [], "news_lookback_hours": 48}
        with patch.dict("os.environ", {}, clear=False), \
                patch("collectors._transport_request", side_effect=NetworkError(400)):
            import os
            os.environ.pop("FRED_API_KEY", None)
            bundle = macro_bundle(config)
        self.assertTrue(any("FixtureFeed" in w and "HTTP 400" in w for w in bundle["warnings"]),
                        bundle["warnings"])

    def test_worker_timeout_keeps_partial_quote(self):
        quote = {"kind": "quote", "provider": "Yahoo Finance", "id": "Efixture"}
        stdout = collectors._YAHOO_RESULT + json.dumps(
            {"sources": [quote], "warnings": []}) + "\n"
        proc = Mock()
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd="worker", timeout=30), (stdout, "")]
        with patch("collectors.subprocess.Popen", return_value=proc):
            items, warnings = collectors._yahoo_worker("ACME", 8)
        proc.kill.assert_called_once()
        self.assertEqual(items, [quote])
        self.assertTrue(any("부분 결과" in w for w in warnings))

    def test_yahoo_fetch_emits_snapshot_after_quote_stage(self):
        chart = {"chart": {"result": [{"meta": {
            "symbol": "ACME", "regularMarketPrice": 100, "currency": "USD",
            "regularMarketTime": int(datetime.now(timezone.utc).timestamp())}}]}}
        snapshots = []
        with patch("collectors.request", return_value=chart), \
                patch("collectors.rss", side_effect=CollectionError("x", "HTTP 429 (rate limit)")):
            items, warnings = collectors._yahoo_fetch(
                "ACME", 8, emit=lambda i, w: snapshots.append((list(i), list(w))))
        self.assertEqual(len(snapshots), 2)
        self.assertEqual(snapshots[0][0][0]["kind"], "quote")
        self.assertTrue(any(i["kind"] == "quote" for i in items))
        self.assertTrue(any("HTTP 429" in w for w in warnings))


class OfficialRetryTests(ResilienceCase):
    def test_official_request_retries_429_honouring_retry_after(self):
        responses = [http_error(429, retry_after=3), FakeResponse({"status": "000"})]
        with patch("common._open_url", side_effect=responses), patch("common.time") as fake_time:
            result = official_sources.request("https://opendart.fss.or.kr/api/list.json")
        self.assertEqual(result, {"status": "000"})
        self.assertIn(3.0, [call.args[0] for call in fake_time.sleep.call_args_list])

    def test_long_retry_after_abandons_retry_and_rests_circuit(self):
        # Retry-After=120 must not be truncated to the 30s wait cap and
        # retried early: one attempt, no sleep, circuit rests ~120s.
        with patch("common._open_url", side_effect=http_error(429, retry_after=120)) as opener, \
                patch("common.time") as fake_time:
            with self.assertRaises(NetworkError) as caught:
                official_sources.request("https://data.sec.gov/submissions/CIK1.json")
        opener.assert_called_once()
        fake_time.sleep.assert_not_called()
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, 120.0)
        self.assertGreater(common.provider_gate.cooldown_remaining("sec"), 100.0)
        # A fresh request during the rest fails fast without a socket.
        with patch("common._open_url") as opener:
            with self.assertRaises(NetworkError) as caught:
                official_sources.request("https://data.sec.gov/submissions/CIK2.json")
        opener.assert_not_called()
        self.assertEqual(caught.exception.category, "circuit_open")

    def test_long_retry_after_on_503_also_rests_provider(self):
        with patch("common._open_url", side_effect=http_error(503, retry_after=120)) as opener, \
                patch("common.time") as fake_time:
            with self.assertRaises(NetworkError) as caught:
                official_sources.request("https://opendart.fss.or.kr/api/list.json")
        opener.assert_called_once()
        fake_time.sleep.assert_not_called()
        self.assertEqual(caught.exception.status, 503)
        self.assertGreater(common.provider_gate.cooldown_remaining("dart"), 100.0)

    def test_single_attempt_5xx_long_retry_after_still_rests_provider(self):
        # PR 3 recheck P3: with attempts=1 there is no retry branch,
        # but a 503 + long Retry-After must still open the circuit.
        with patch("common._open_url", side_effect=http_error(503, retry_after=600)) as opener:
            with self.assertRaises(NetworkError) as caught:
                common.request("https://data.sec.gov/submissions/CIK1.json",
                               attempts=1, sleep=lambda _: None)
        opener.assert_called_once()
        self.assertEqual(caught.exception.status, 503)
        self.assertGreater(common.provider_gate.cooldown_remaining("sec"), 500.0)
        # The next fresh call fails fast instead of re-hitting SEC.
        with patch("common._open_url") as opener:
            with self.assertRaises(NetworkError) as caught:
                common.request("https://data.sec.gov/submissions/CIK2.json",
                               attempts=1, sleep=lambda _: None)
        opener.assert_not_called()
        self.assertEqual(caught.exception.category, "circuit_open")

    def test_single_attempt_5xx_short_retry_after_still_rests_provider(self):
        # attempts=1 with a short Retry-After: no retry branch runs,
        # but the provider still rests for the window it asked for,
        # so the next caller does not re-hit it immediately.
        with patch("common._open_url", side_effect=http_error(503, retry_after=5)) as opener:
            with self.assertRaises(NetworkError) as caught:
                common.request("https://data.sec.gov/submissions/CIK1.json",
                               attempts=1, sleep=lambda _: None)
        opener.assert_called_once()
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.retry_after, 5.0)
        remaining = common.provider_gate.cooldown_remaining("sec")
        self.assertGreater(remaining, 2.0)
        self.assertLessEqual(remaining, 5.0)
        # A fresh call inside the rest fails fast without a socket.
        with patch("common._open_url") as opener:
            with self.assertRaises(NetworkError) as caught:
                common.request("https://data.sec.gov/submissions/CIK2.json",
                               attempts=1, sleep=lambda _: None)
        opener.assert_not_called()
        self.assertEqual(caught.exception.category, "circuit_open")

    def test_collectors_long_retry_after_gives_up_to_fallback(self):
        # Collectors cap a slept wait at 15s; Retry-After=120 abandons
        # the retry (label carries it) instead of retrying at 15s.
        sleeps = []
        with patch("common._open_url", side_effect=http_error(429, retry_after=120)) as opener:
            result = collectors.request(
                "https://query1.finance.yahoo.com/v8/finance/chart/ACME",
                attempts=2, sleep=sleeps.append)
        self.assertIsNone(result)
        opener.assert_called_once()
        self.assertNotIn(15.0, sleeps)
        self.assertIn("Retry-After 120초", collectors.request_error_label())
        self.assertGreater(common.provider_gate.cooldown_remaining("yahoo"), 100.0)

    def test_retry_after_within_cap_still_retries_after_full_wait(self):
        sleeps = []
        responses = [http_error(429, retry_after=10), FakeResponse({"ok": True})]
        with patch("common._open_url", side_effect=responses) as opener:
            result = collectors.request("https://example.com/feed",
                                        attempts=2, sleep=sleeps.append)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(opener.call_count, 2)
        self.assertIn(10.0, sleeps)

    def test_circuit_honours_retry_after_beyond_old_300s_cap(self):
        gate = ProviderGate({"sec": 0.0})
        gate.note_rate_limited("sec", 600, clock=lambda: 0.0)
        self.assertEqual(gate.cooldown_remaining("sec", clock=lambda: 0.0), 600.0)

    def test_yahoo_worker_retry_after_rests_parent_gate_in_full(self):
        warning = "ACME: Yahoo chart 시세 실패 (HTTP 429 (rate limit; Retry-After 120초))"
        with patch("collectors._yahoo_worker", return_value=([], [warning])):
            collectors._run_yahoo_worker("ACME", 0)
        self.assertGreater(common.provider_gate.cooldown_remaining("yahoo"), 100.0)

    def test_official_request_does_not_retry_400(self):
        with patch("common._open_url", side_effect=http_error(400)) as opener:
            with self.assertRaises(NetworkError) as caught:
                official_sources.request("https://data.sec.gov/submissions/CIK1.json")
        self.assertEqual(caught.exception.status, 400)
        opener.assert_called_once()

    def test_public_cache_asks_for_retries(self):
        with TemporaryDirectory() as directory, \
                patch("official_sources.request", return_value={"status": "000"}) as request:
            PublicCache(directory).get("https://example.com/x", provider="DART")
        self.assertEqual(request.call_args.kwargs["attempts"], 3)

    def test_dart_regular_listing_failure_is_partial_not_total(self):
        class FakeCache:
            def get(self, *args, **kwargs):
                raise OfficialError("DART", "HTTP_503/connection")

        dart = DART.__new__(DART)
        dart.key, dart.cache = "fixture", FakeCache()
        event = {"rcept_no": "20261218000001", "report_nm": "주요사항보고서"}
        with patch.object(DART, "resolve", return_value="00000001"), \
                patch.object(DART, "listing",
                             side_effect=[OfficialError("DART", "HTTP_429/circuit_open"),
                                          ([event], False)]):
            out = dart.collect("005930", {})
        self.assertTrue(any("정기공시 목록" in w and "부분 수집" in w for w in out["warnings"]))
        self.assertEqual([f["accession"] for f in out["filings"]], ["20261218000001"])
        self.assertTrue(out["sources"])

    def test_dart_listing_later_page_failure_keeps_rows(self):
        dart = DART.__new__(DART)
        dart.key, dart.cache = "fixture", None
        page1 = {"list": [{"rcept_no": "20261218000001"}], "total_page": 3}
        with patch.object(DART, "get", side_effect=[page1, OfficialError("DART", "HTTP_500")]):
            rows, truncated = dart.listing("00000001", regular=True)
        self.assertEqual(len(rows), 1)
        # The reason is the page failure, not the 300-row cap.
        self.assertTrue(truncated.startswith("page_failed:2:"), truncated)
        self.assertIn("HTTP_500", truncated)

    def test_dart_listing_cap_reason_only_when_more_pages_exist(self):
        dart = DART.__new__(DART)
        dart.key, dart.cache = "fixture", None
        page = {"list": [{"rcept_no": "20261218000001"}], "total_page": 5}
        with patch.object(DART, "get", return_value=page):
            rows, truncated = dart.listing("00000001", regular=True)
        self.assertEqual(len(rows), 3)
        self.assertEqual(truncated, "cap")

    def test_dart_collect_warning_names_actual_cut_reason(self):
        dart = DART.__new__(DART)
        dart.key, dart.cache = "fixture", None
        event = {"rcept_no": "20261218000001", "report_nm": "주요사항보고서"}
        with patch.object(DART, "resolve", return_value="00000001"), \
                patch.object(DART, "listing",
                             side_effect=[([], "cap"),
                                          ([event], "page_failed:2:DART [HTTP_500]")]):
            out = dart.collect("005930", {})
        self.assertTrue(any("정기공시 목록 300건 상한" in w for w in out["warnings"]),
                        out["warnings"])
        self.assertTrue(any("최근공시 목록 2페이지 조회 실패" in w
                            and "HTTP_500" in w for w in out["warnings"]),
                        out["warnings"])
        self.assertFalse(any("최근공시 목록 300건 상한" in w for w in out["warnings"]))


def yahoo_payload(days, closes, *, symbol="ACME", currency="USD"):
    zone = ZoneInfo("America/New_York")
    return {"chart": {"result": [{
        "meta": {"symbol": symbol, "currency": currency,
                 "exchangeTimezoneName": "America/New_York", "instrumentType": "EQUITY"},
        "timestamp": [datetime.combine(d, time(9, 30), zone).timestamp() for d in days],
        "indicators": {"quote": [{"close": closes, "volume": [1000] * len(days)}]},
    }]}}


class IdentityFreshnessTests(ResilienceCase):
    def setUp(self):
        super().setUp()
        self.today = datetime.now(timezone.utc).date()
        self.recent = [self.today - timedelta(days=3), self.today - timedelta(days=2)]

    def test_yahoo_symbol_and_currency_mismatch_rejected(self):
        for payload in (yahoo_payload(self.recent, [100, 101], symbol="OTHER"),
                        yahoo_payload(self.recent, [100, 101], currency="EUR")):
            with TemporaryDirectory() as directory, \
                    patch("price_history.fetch_alternate", side_effect=NetworkError(403)):
                result = get_price_history("ACME", cache_dir=directory,
                                           fetch=Mock(return_value=payload))
            self.assertEqual(result["status"], "missing")
            self.assertIn("불일치", result["reason"])

    def test_stale_and_future_only_series_are_not_ok(self):
        old = [self.today - timedelta(days=40), self.today - timedelta(days=39)]
        with TemporaryDirectory() as directory, \
                patch("price_history.fetch_alternate", side_effect=NetworkError(403)):
            stale = get_price_history("ACME", cache_dir=directory,
                                      fetch=Mock(return_value=yahoo_payload(old, [100, 101])))
        self.assertEqual(stale["status"], "missing")
        self.assertIn("오래된 가격 이력", stale["reason"])
        future = [self.today + timedelta(days=5)]
        with TemporaryDirectory() as directory, \
                patch("price_history.fetch_alternate", side_effect=NetworkError(403)):
            ahead = get_price_history("ACME", cache_dir=directory,
                                      fetch=Mock(return_value=yahoo_payload(future, [100])))
        self.assertEqual(ahead["status"], "missing")

    def test_result_records_currency_and_price_basis(self):
        with TemporaryDirectory() as directory:
            result = get_price_history("ACME", cache_dir=directory,
                                       fetch=Mock(return_value=yahoo_payload(self.recent, [100, 101])))
        self.assertEqual(result["currency"], "USD")
        self.assertIn("원시 종가", result["price_basis"])

    def test_naver_us_nyse_amex_codes_and_identity(self):
        rows = [{"localDate": (self.today - timedelta(days=2)).strftime("%Y%m%d"),
                 "closePrice": 100, "accumulatedTradingVolume": 10}]
        for market, first_code in (("NYSE", "ACME"), ("AMEX", "ACME"), ("NASDAQ", "ACME.O")):
            with self.subTest(market=market), \
                    patch("price_history_sources.request", return_value=rows) as request:
                series = fetch_naver_us("ACME", market, 5)
            self.assertIn(f"/item/{first_code}/day?", request.call_args.args[0])
            self.assertEqual(series["currency"], "USD")
        # A payload naming a different exchange's code is skipped, and the
        # NYSE suffix is acceptable for a NYSE listing.
        named_wrong = [dict(rows[0], reutersCode="ACME.O")]
        named_right = [dict(rows[0], reutersCode="ACME.N")]
        with patch("price_history_sources.request", side_effect=[named_wrong, named_wrong, named_right]):
            series = fetch_naver_us("ACME", "NYSE", 5)
        self.assertEqual(series["closes"], [100.0])

    def test_missing_identity_fields_rejected(self):
        xml = (b'<?xml version="1.0"?><protocol><chartdata>'
               b'<item data="20261218|1|1|1|100|10"/></chartdata></protocol>')
        with patch("price_history_sources.request", return_value=xml):
            with self.assertRaises(ValueError):
                fetch_naver("005930.KS", 5)
        payload = {"data": {"tradesTable": {"rows": [
            {"date": "12/18/2026", "close": "$100", "volume": "10"}]}}}
        with patch("price_history_sources.request", return_value=payload):
            with self.assertRaises(ValueError):
                fetch_nasdaq("ACME", "company", 5)

    def test_dateless_news_excluded_with_warning(self):
        now_iso = datetime.now(timezone.utc).isoformat()
        items = [
            {"id": "E1", "kind": "news", "observed_at": None},
            {"id": "E2", "kind": "news", "observed_at": now_iso},
            {"id": "E3", "kind": "indicator", "observed_at": None},
            {"id": "E4", "kind": "news",
             "observed_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()},
        ]
        warnings = []
        kept = filter_evidence([dict(i) for i in items], 48, warnings)
        self.assertEqual({i["id"] for i in kept}, {"E2", "E3"})
        self.assertTrue(any("날짜를 확인할 수 없는 뉴스 1건" in w for w in warnings))
        self.assertTrue(any("미래 시각" in w for w in warnings))


class CalculationWordingTests(ResilienceCase):
    def test_support_resistance_states_actual_window_and_close_extremes(self):
        closes = [100.0] * 29 + [100.5]
        closes[3] = 99.6  # within 1% of the last close
        result = analyze_technical("ACME", closes, [1000.0] * 30,
                                   price_basis="원시 종가(배당·분할 미조정)", currency="USD")
        levels = result["indicators"]["support_resistance"]
        self.assertEqual(levels["window_sessions"], 30)
        self.assertEqual(levels["basis"], "종가 극값")
        self.assertEqual(result["price_basis"], "원시 종가(배당·분할 미조정)")
        self.assertEqual(result["currency"], "USD")
        signal = next(s for s in result["signals"] if s["indicator"] == "support_resistance")
        self.assertIn("최근 30거래일 종가 최저", signal["observation"])
        self.assertEqual(signal["timeframe"], "30일")

    def test_dividend_distortion_warns_only_when_gap_is_large(self):
        closes = [100.0] * 20 + [95.0]  # ex-dividend style drop in raw closes
        adjusted = [95.0] * 21
        result = analyze_technical("ACME", closes, [1000.0] * 21, adjusted_closes=adjusted)
        self.assertTrue(any("배당락" in w for w in result["warnings"]))
        # Complete adjusted series switches the indicator basis.
        self.assertIn("조정종가", result["price_basis"])
        self.assertEqual(result["indicators"]["ma"]["ma20"], 95.0)
        calm = analyze_technical("ACME", [100.0] * 21, [1000.0] * 21,
                                 adjusted_closes=[100.0] * 21)
        self.assertFalse(any("배당락" in w for w in calm["warnings"]))
