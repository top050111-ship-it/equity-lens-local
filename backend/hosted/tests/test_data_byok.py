"""Data BYOK: per-user FRED/OpenDART keys for deep collection.

Synthetic transports and fake keys only; no live FRED/DART/model
call and no real key anywhere in this file. The properties under
test: encrypted storage with masked status, owner isolation,
user-key priority over the operator key, no silent fallback from
a rejected user key, shared-cache/global-limit attribution, and
non-exposure in API responses, export, audit log and reports.
"""
import io
import json
import os
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import unittest
from zipfile import ZipFile

from sqlalchemy import delete, select, text

from common import NetworkError
from hosted.analysis import execute
from hosted.jobs import Queue
from hosted.market import RealMarket
from hosted.public_data import OfficialCacheAdapter, SharedPublicCache
from hosted.settings import Settings
from hosted.store import (AUDIT_LOG, DATA_KEYS, PUBLIC_CACHE,
                          SCHEMA_MIGRATIONS, Store)
from official_sources import OfficialError

from .test_hosted import ISSUER, KEY, Visitor
from .test_stage4 import Stage4Base, consent_token, keyring_spec

FRED_USER = "syntheticfreduserkey00000001"
DART_USER = "synthetic-dart-user-key-0001"
FRED_OPERATOR = "syntheticfredoperatorkey0001"
DART_OPERATOR = "synthetic-dart-operator-0001"
KR_POSITION = {"symbol": "005930", "market": "KOSPI",
               "currency": "KRW", "asset_type": "auto"}


def zipped(name, body):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(name, body)
    return buffer.getvalue()


def combined_transport(calls, *, dart_status="000", fred_error=None):
    """Synthetic FRED + OpenDART dispatching on host/path."""

    def transport(url, headers=None, attempts=1, timeout=20,
                  raw=False, max_bytes=0):
        calls.append(url)
        target = urlsplit(url)
        if target.netloc == "api.stlouisfed.org":
            if fred_error is not None:
                raise fred_error
            series = parse_qs(target.query)["series_id"][0]
            if target.path.endswith("/observations"):
                return {"observations": [
                    {"date": "2026-11-01", "value": "4.25"},
                    {"date": "2026-10-01", "value": "4.10"},
                    {"date": "2025-11-01", "value": "3.90"}]}
            return {"seriess": [{
                "title": "Synthetic " + series, "units": "Percent",
                "frequency": "Monthly",
                "seasonal_adjustment": "Not Seasonally Adjusted",
                "last_updated": "2026-12-01"}]}
        if target.netloc == "opendart.fss.or.kr":
            if "corpCode.xml" in url:
                return zipped(
                    "CORPCODE.xml",
                    "<result><list><corp_code>00000001</corp_code>"
                    "<stock_code>005930</stock_code></list></result>")
            if "list.json" in url:
                if dart_status != "000":
                    return {"status": dart_status,
                            "message": "synthetic"}
                return {"status": "000", "total_page": 1, "list": [{
                    "rcept_no": "20261116000001",
                    "report_nm": "분기보고서 (2026.09)",
                    "rcept_dt": "20261116"}]}
            if "fnlttSinglAcntAll.json" in url:
                row = {"account_nm": "매출액", "sj_div": "IS",
                       "thstrm_amount": "200",
                       "thstrm_add_amount": "500",
                       "frmtrm_amount": "900",
                       "frmtrm_q_amount": "150",
                       "frmtrm_add_amount": "400", "currency": "KRW",
                       "rcept_no": "20261116000001",
                       "corp_code": "00000001"}
                return {"status": "000", "list": [
                    row, {**row, "account_nm": "영업활동현금흐름",
                          "sj_div": "CF", "thstrm_amount": "80"}]}
            if "document.xml" in url:
                return zipped(
                    "main.xml",
                    "<DOCUMENT><P>" + "매출 현금흐름 위험 전망 " * 30
                    + "</P></DOCUMENT>")
        raise AssertionError("unexpected url host/path")

    return transport


class DataKeyApiTests(Stage4Base):
    def encrypted_app(self, **overrides):
        return self.build(encryption_keys=keyring_spec("k1"),
                          encryption_active_key="k1", **overrides)

    def test_gate_off_by_default_and_delete_stays_available(self):
        _, store, app = self.encrypted_app()  # data BYOK off
        admin = self.admin(app)
        alice = self.member(app, admin)
        refused = alice.request(
            "PUT", "/data-keys/fred", {"api_key": FRED_USER})
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["error"],
                         "data_byok_unavailable")
        status = alice.get("/data-keys").json()
        self.assertFalse(status["enabled"])
        self.assertEqual(status["keys"], {"fred": None, "dart": None})

        # Register with the feature on, then switch it off: the
        # stored key must still be deletable (never stranded).
        _, store2, app2 = self.reopen(
            encryption_keys=store.settings.encryption_keys,
            encryption_active_key="k1", data_byok_enabled=True)
        alice2 = Visitor(app2, "alice")
        alice2.post("/session",
                    {"consent_version": consent_token(alice2)})
        self.assertEqual(alice2.request(
            "PUT", "/data-keys/fred",
            {"api_key": FRED_USER}).status_code, 200)
        _, _, app3 = self.reopen(
            encryption_keys=store.settings.encryption_keys,
            encryption_active_key="k1")  # flag off again
        alice3 = Visitor(app3, "alice")
        alice3.post("/session",
                    {"consent_version": consent_token(alice3)})
        self.assertIsNotNone(
            alice3.get("/data-keys").json()["keys"]["fred"])
        self.assertEqual(alice3.request(
            "DELETE", "/data-keys/fred").status_code, 204)
        self.assertIsNone(
            alice3.get("/data-keys").json()["keys"]["fred"])

    def test_lifecycle_masking_isolation_and_non_exposure(self):
        _, store, app = self.encrypted_app(data_byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        bob = self.member(app, admin, "bob")
        for provider, key in (("fred", FRED_USER),
                              ("dart", DART_USER)):
            saved = alice.request("PUT", "/data-keys/" + provider,
                                  {"api_key": key})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertNotIn(key, saved.text)
        status = alice.get("/data-keys").json()
        self.assertTrue(status["enabled"])
        for provider in ("fred", "dart"):
            self.assertEqual(
                len(status["keys"][provider]["fingerprint"]), 8)
        self.assertNotIn(FRED_USER, json.dumps(status))
        self.assertNotIn(DART_USER, json.dumps(status))
        # Isolation: bob sees and can delete only his own (none).
        self.assertEqual(bob.get("/data-keys").json()["keys"],
                         {"fred": None, "dart": None})
        self.assertEqual(bob.request(
            "DELETE", "/data-keys/fred").status_code, 204)
        self.assertIsNotNone(
            alice.get("/data-keys").json()["keys"]["fred"])
        # Same key, another account: different fingerprint.
        bob.request("PUT", "/data-keys/fred", {"api_key": FRED_USER})
        self.assertNotEqual(
            bob.get("/data-keys").json()["keys"]["fred"]
            ["fingerprint"],
            status["keys"]["fred"]["fingerprint"])
        # Ciphertext at rest, audit log and admin view carry no
        # key; admin sees presence only.
        with store.transaction(read_only=True) as db:
            rows = [dict(row) for row in db.execute(
                select(DATA_KEYS)).mappings()]
            audit = json.dumps([dict(row) for row in db.execute(
                select(AUDIT_LOG)).mappings()], default=str)
        for row in rows:
            self.assertNotIn(FRED_USER, row["ciphertext"])
            self.assertNotIn(DART_USER, row["ciphertext"])
            self.assertTrue(row["ciphertext"].startswith("v1:k1:"))
        self.assertNotIn(FRED_USER, audit)
        self.assertNotIn(DART_USER, audit)
        self.assertIn("data_key_set", audit)
        state = admin.get("/admin").json()
        member = [row for row in state["members"]
                  if row["email"] == "alice@example.test"][0]
        self.assertEqual(member["data_keys_present"],
                         {"fred": True, "dart": True})
        self.assertNotIn(FRED_USER, json.dumps(state))
        self.assertNotIn(
            status["keys"]["fred"]["fingerprint"],
            json.dumps(state))
        # Export: presence/timestamps only, no key, no fingerprint.
        exported = alice.post("/account/export", {"confirm": True})
        self.assertEqual(exported.status_code, 200)
        self.assertNotIn(FRED_USER, exported.text)
        self.assertNotIn(DART_USER, exported.text)
        self.assertNotIn(
            status["keys"]["fred"]["fingerprint"], exported.text)
        payload = exported.json()
        self.assertEqual(
            {row["provider"] for row in payload["data_keys"]},
            {"fred", "dart"})
        # Replace + delete one provider; the other stays.
        alice.request("PUT", "/data-keys/dart",
                      {"api_key": DART_USER + "-v2"})
        self.assertEqual(alice.request(
            "DELETE", "/data-keys/dart").status_code, 204)
        after = alice.get("/data-keys").json()["keys"]
        self.assertIsNone(after["dart"])
        self.assertIsNotNone(after["fred"])
        # Invalid provider / short key are refused, key not echoed.
        bad = alice.request("PUT", "/data-keys/sec",
                            {"api_key": FRED_USER})
        self.assertEqual(bad.status_code, 422)
        self.assertNotIn(FRED_USER, bad.text)
        short = alice.request("PUT", "/data-keys/fred",
                              {"api_key": "short"})
        self.assertEqual(short.status_code, 422)

    def test_no_encryption_no_storage(self):
        # Directly constructed settings: the gate check refuses
        # data BYOK without encryption before any key is stored.
        with self.assertRaises(ValueError):
            self.build(data_byok_enabled=True)
        # Store layer refuses too (defense in depth).
        _, store, app = self.build()
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice_id = alice.get("/session").json()["account_id"]
        from hosted.store import Rejected
        with store.transaction() as db:
            with self.assertRaises(Rejected):
                store.set_data_key(db, alice_id, "fred", FRED_USER)


class DataKeySettingsTests(unittest.TestCase):
    BASE_ENV = {
        "EQUITY_HOSTED_ENV": "production",
        "EQUITY_HOSTED_DATABASE_URL":
            "postgresql+psycopg://localhost/equity"
            "?sslmode=verify-full",
        "EQUITY_SITES_BRIDGE_SECRET": KEY,
        "EQUITY_SITES_ISSUER": "https://synthetic.example.test",
        "EQUITY_HOSTED_PROVIDER": "disabled",
    }

    def from_env(self, extra):
        env = {**self.BASE_ENV, **extra}
        with patch.dict(os.environ, env, clear=False):
            for name in list(os.environ):
                if name.startswith("EQUITY_HOSTED_") \
                        and name not in env:
                    os.environ.pop(name, None)
            return Settings.from_env()

    def test_data_byok_requires_encryption_and_fred_gate(self):
        with self.assertRaises(ValueError):
            self.from_env({"EQUITY_HOSTED_DATA_BYOK_ENABLED": "1"})
        configured = self.from_env({
            "EQUITY_HOSTED_DATA_BYOK_ENABLED": "1",
            "EQUITY_HOSTED_ENCRYPTION_KEYS": keyring_spec("k1"),
            "EQUITY_HOSTED_ENCRYPTION_ACTIVE_KEY": "k1",
            "EQUITY_HOSTED_FRED_ENABLED": "1",
            "EQUITY_HOSTED_FRED_API_KEY": FRED_OPERATOR,
        })
        self.assertTrue(configured.data_byok_configured)
        self.assertTrue(configured.fred_configured)
        self.assertNotIn(FRED_OPERATOR, repr(configured))
        # Stray operator key without its gate is dropped.
        stray = self.from_env(
            {"EQUITY_HOSTED_FRED_API_KEY": FRED_OPERATOR})
        self.assertFalse(stray.fred_configured)
        self.assertEqual(stray.fred_api_key, "")
        self.assertFalse(stray.data_byok_enabled)
        # FRED gate without a key fails closed.
        with self.assertRaises(ValueError):
            self.from_env({"EQUITY_HOSTED_FRED_ENABLED": "1"})


class DataKeyCollectionTests(Stage4Base):
    def market(self, transport, **overrides):
        values = dict(
            encryption_keys=keyring_spec("k1"),
            encryption_active_key="k1", data_byok_enabled=True,
            dart_enabled=True, dart_api_key=DART_OPERATOR,
            fred_enabled=True, fred_api_key=FRED_OPERATOR)
        values.update(overrides)
        settings, store, _app = self.build(**values)
        cache = SharedPublicCache(
            store, transport=transport, sleep=lambda _s: None)
        return settings, store, RealMarket(settings, cache)

    def bundles(self, market, data_keys=None):
        return market.research_bundles(
            [KR_POSITION], "2026-12-20T00:00:00Z",
            data_keys=data_keys)

    def test_user_key_priority_over_operator(self):
        calls = []
        _, _, market = self.market(combined_transport(calls))
        portfolio, macro = self.bundles(
            market, {"fred": FRED_USER, "dart": DART_USER})
        joined = "\n".join(calls)
        self.assertIn("crtfc_key=" + DART_USER, joined)
        self.assertIn("api_key=" + FRED_USER, joined)
        self.assertNotIn(DART_OPERATOR, joined)
        self.assertNotIn(FRED_OPERATOR, joined)
        self.assertTrue(any(
            source["provider"] == "DART"
            for source in portfolio["sources"]))
        self.assertTrue(any(
            source["provider"] == "FRED"
            for source in macro["sources"]))
        # Keys never enter the collected packets.
        packet = json.dumps([portfolio, macro], ensure_ascii=False)
        self.assertNotIn(FRED_USER, packet)
        self.assertNotIn(DART_USER, packet)

    def test_operator_fallback_and_no_key_partial(self):
        calls = []
        _, _, market = self.market(combined_transport(calls))
        self.bundles(market)  # no user keys: operator path
        joined = "\n".join(calls)
        self.assertIn("crtfc_key=" + DART_OPERATOR, joined)
        self.assertIn("api_key=" + FRED_OPERATOR, joined)

        calls = []
        _, _, bare = self.market(
            combined_transport(calls), dart_enabled=False,
            dart_api_key="", fred_enabled=False, fred_api_key="")
        portfolio, macro = self.bundles(bare)
        self.assertEqual(calls, [])
        self.assertIn("dart_disabled",
                      " ".join(portfolio["warnings"]))
        self.assertIn("개인 DART 키를 등록하면",
                      " ".join(portfolio["warnings"]))
        self.assertEqual(macro["sources"], [])
        self.assertIn("fred_disabled", macro["warnings"][0])

    def test_rejected_user_key_partial_no_operator_fallback(self):
        calls = []
        _, _, market = self.market(
            combined_transport(calls, dart_status="010"))
        portfolio, _ = self.bundles(market, {"dart": DART_USER})
        joined_warnings = " ".join(portfolio["warnings"])
        self.assertIn("dart_user_key_invalid", joined_warnings)
        self.assertIn("개인 DART 키가 거부됨", joined_warnings)
        self.assertNotIn(DART_USER, joined_warnings)
        # No silent retry on the operator key.
        self.assertNotIn(DART_OPERATOR, "\n".join(calls))

        calls = []
        _, _, market = self.market(combined_transport(
            calls, fred_error=NetworkError(400)))
        _, macro = self.bundles(market, {"fred": FRED_USER})
        self.assertEqual(macro["sources"], [])
        joined_warnings = " ".join(macro["warnings"])
        self.assertIn("fred_user_key_invalid", joined_warnings)
        self.assertNotIn(FRED_USER, joined_warnings)
        self.assertNotIn(FRED_OPERATOR, "\n".join(calls))

    def test_shared_cache_carries_no_key_or_account_attribution(self):
        calls = []
        _, store, market = self.market(combined_transport(calls))
        self.bundles(market, {"fred": FRED_USER, "dart": DART_USER})
        first_calls = len(calls)
        self.assertGreater(first_calls, 0)
        with store.transaction(read_only=True) as db:
            rows = [dict(row) for row in db.execute(
                select(PUBLIC_CACHE)).mappings()]
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn(FRED_USER, row["source"])
            self.assertNotIn(DART_USER, row["source"])
            self.assertNotIn(FRED_USER.encode(), bytes(row["payload"]))
            self.assertNotIn(DART_USER.encode(), bytes(row["payload"]))
            self.assertNotIn("owner", row)
        # A second account with no keys reuses the public
        # originals from cache: no live request, no attribution.
        portfolio, macro = self.bundles(market)
        self.assertEqual(len(calls), first_calls)
        self.assertTrue(macro["sources"])

    def test_global_dart_daily_limit_applies_to_user_key(self):
        calls = []
        settings, store, _ = self.market(
            combined_transport(calls), dart_daily_limit=1)
        cache = SharedPublicCache(
            store, transport=combined_transport(calls),
            sleep=lambda _s: None)
        adapter = OfficialCacheAdapter(
            cache, settings, data_keys={"dart": DART_USER})
        url = "https://opendart.fss.or.kr/api/list.json"
        adapter.get(url, provider="DART", params={
            "crtfc_key": DART_USER, "corp_code": "00000001"})
        with self.assertRaises(OfficialError) as refused:
            adapter.get(url, provider="DART", params={
                "crtfc_key": DART_USER, "corp_code": "00000002"})
        self.assertEqual(refused.exception.code, "dart_daily_limit")

    def test_deep_job_collects_with_owner_keys_only(self):
        settings, store, app = self.build(
            encryption_keys=keyring_spec("k1"),
            encryption_active_key="k1", data_byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice_id = alice.get("/session").json()["account_id"]
        self.assertEqual(admin.request(
            "PUT", f"/admin/members/{alice_id}/deep",
            {"enabled": True}).status_code, 204)
        alice.request("PUT", "/data-keys/fred",
                      {"api_key": FRED_USER})
        alice.request("PUT", "/data-keys/dart",
                      {"api_key": DART_USER})
        saved = alice.request("PUT", "/portfolio", {
            "expected_revision": None,
            "data": {"as_of": "2026-12-01", "basis": "priced",
                     "positions": [{
                         "symbol": "005930", "market": "KOSPI",
                         "currency": "KRW", "quantity": "10",
                         "price": "70000"}]}})
        self.assertEqual(saved.status_code, 200, saved.text)
        report = alice.post(
            "/reports", {"revision": saved.json()["revision"]})
        self.assertEqual(report.status_code, 201, report.text)
        admin.request("PUT", "/admin/ai", {"enabled": True})
        job = alice.post("/jobs", {
            "kind": "deep", "report_id": report.json()["id"],
            "intent": str(uuid4())})
        self.assertEqual(job.status_code, 202, job.text)
        calls = []
        cache = SharedPublicCache(
            store, transport=combined_transport(calls),
            sleep=lambda _s: None)
        queue = Queue(store)
        claimed = queue.claim()
        self.assertIsNotNone(claimed)
        execute(queue, *claimed[:2],
                market=RealMarket(settings, cache))
        joined = "\n".join(calls)
        self.assertIn("crtfc_key=" + DART_USER, joined)
        self.assertIn("api_key=" + FRED_USER, joined)
        detail = alice.get(f"/jobs/{job.json()['id']}").json()
        self.assertIn(detail["status"], ("completed", "partial"),
                      detail)
        stored = alice.get(
            f"/reports/{report.json()['id']}").json()
        packet = json.dumps(stored, ensure_ascii=False)
        self.assertIn('"provider": "FRED"', packet)
        self.assertNotIn(FRED_USER, packet)
        self.assertNotIn(DART_USER, packet)


class DataKeyEncryptionTests(Stage4Base):
    def test_inventory_reencrypt_decrypt_all_and_migration(self):
        settings, store, app = self.build(
            encryption_keys=keyring_spec("k1"),
            encryption_active_key="k1", data_byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice_id = alice.get("/session").json()["account_id"]
        alice.request("PUT", "/data-keys/fred",
                      {"api_key": FRED_USER})
        with store.transaction(read_only=True) as db:
            inventory = store.encryption_inventory(db)
        self.assertEqual(inventory["data_keys"]["total"], 1)
        self.assertEqual(
            inventory["data_keys"]["encrypted"], {"k1": 1})
        # Rotate: reopen with k2 active, reencrypt, key survives.
        spec = settings.encryption_keys + "," + keyring_spec("k2")
        _, store2, _ = self.reopen(
            encryption_keys=spec, encryption_active_key="k2",
            data_byok_enabled=True)
        with store2.transaction() as db:
            store2.reencrypt_all(db)
            self.assertEqual(
                store2.data_key(db, alice_id, "fred"), FRED_USER)
            row = db.execute(select(DATA_KEYS)).mappings().one()
            self.assertTrue(
                row["ciphertext"].startswith("v1:k2:"))
        # Rollback deletes data keys instead of plaintexting them.
        with store2.transaction() as db:
            result = store2.decrypt_all(db)
            self.assertEqual(result["data_keys_deleted"], 1)
            self.assertEqual(
                db.execute(select(DATA_KEYS)).mappings().all(), [])
        # Migration 6 recreates the table on a pre-existing DB.
        with store2.engine.begin() as db:
            db.execute(text("DROP TABLE data_keys"))
            db.execute(delete(SCHEMA_MIGRATIONS).where(
                SCHEMA_MIGRATIONS.c.version == 6))
        store2.initialize()
        with store2.transaction(read_only=True) as db:
            self.assertEqual(
                store2.data_key_statuses(db, alice_id),
                {"fred": None, "dart": None})


class InspectionFixTests(Stage4Base):
    """F1-F3 from the independent data-BYOK inspection."""

    # Same harness as DataKeyCollectionTests, without inheriting
    # (and re-running) its test methods.
    market = DataKeyCollectionTests.market
    bundles = DataKeyCollectionTests.bundles

    def test_warm_cache_marks_registered_key_unverified(self):
        # Warm the shared cache with the operator path, then
        # collect with a (would-be rejected) user key: everything
        # is a cache hit, no live request happens, and the report
        # must say the key was never verified instead of letting
        # a dead key look healthy.
        calls = []
        _, _, market = self.market(combined_transport(calls))
        self.bundles(market)
        warm_calls = len(calls)
        self.assertGreater(warm_calls, 0)
        portfolio, macro = self.bundles(
            market, {"fred": FRED_USER, "dart": DART_USER})
        self.assertEqual(len(calls), warm_calls)
        self.assertIn("data_key_unverified_cache",
                      " ".join(portfolio["warnings"]))
        self.assertIn("data_key_unverified_cache",
                      " ".join(macro["warnings"]))
        self.assertIn("검증되지 않았습니다",
                      " ".join(macro["warnings"]))

    def test_no_key_reuses_warm_cache_without_live_request(self):
        calls = []
        _, _, market = self.market(combined_transport(calls))
        self.bundles(market, {"fred": FRED_USER, "dart": DART_USER})
        warm_calls = len(calls)
        # Same store/cache, but no user key and no operator key:
        # cache-only reuse, named as such, zero live requests.
        _, _, bare = self.market(
            combined_transport(calls), dart_enabled=False,
            dart_api_key="", fred_enabled=False, fred_api_key="")
        # self.market builds a fresh store; reuse the warm cache.
        bare.cache = market.cache
        portfolio, macro = self.bundles(bare)
        self.assertEqual(len(calls), warm_calls)
        self.assertTrue(macro["sources"])
        self.assertIn("shared_cache_without_key",
                      " ".join(macro["warnings"]))
        self.assertIn("shared_cache_without_key",
                      " ".join(portfolio["warnings"]))

    def test_type_error_inside_collection_never_drops_data_keys(self):
        from hosted.analysis import _supported_kwargs, deep_report
        seen = []

        class Exploding:
            synthetic = False

            def research_bundles(self, positions, at, deadline=None,
                                 data_keys=None,
                                 data_key_failures=()):
                seen.append((data_keys, data_key_failures))
                raise TypeError("inside collection")

        snapshot = {"positions": [dict(KR_POSITION)]}
        base = {"report_at": "2026-12-20T00:00:00Z",
                "scenario": {}}
        with self.assertRaises(TypeError):
            deep_report(snapshot, base, Exploding(),
                        lambda *args: None,
                        data_keys={"dart": DART_USER},
                        data_key_failures=("fred",))
        # Exactly one collection attempt, keys intact: no blanket
        # retry re-collecting on the operator path.
        self.assertEqual(seen, [({"dart": DART_USER}, ("fred",))])
        # Legacy doubles without the newer parameters simply do
        # not receive them (signature inspection, not retry).
        def legacy(positions, at):
            return None
        self.assertEqual(
            _supported_kwargs(legacy, {"deadline": 1,
                                       "data_keys": {}}), {})
        def modern(positions, at, **kwargs):
            return None
        self.assertEqual(
            _supported_kwargs(modern, {"data_keys": {"a": 1}}),
            {"data_keys": {"a": 1}})

    def test_local_mode_refuses_data_byok_and_synthetic_skips_it(self):
        # from_env: local synthetic mode cannot enable data BYOK.
        env = {
            "EQUITY_HOSTED_ENV": "local",
            "EQUITY_HOSTED_DATABASE_URL": "sqlite+pysqlite://",
            "EQUITY_SITES_BRIDGE_SECRET": KEY,
            "EQUITY_SITES_ISSUER": "urn:equity-lens:synthetic",
            "EQUITY_HOSTED_PROVIDER": "mock",
            "EQUITY_HOSTED_DATA_BYOK_ENABLED": "1",
            "EQUITY_HOSTED_ENCRYPTION_KEYS": keyring_spec("k1"),
            "EQUITY_HOSTED_ENCRYPTION_ACTIVE_KEY": "k1",
        }
        with patch.dict(os.environ, env, clear=False):
            for name in list(os.environ):
                if name.startswith("EQUITY_HOSTED_") \
                        and name not in env:
                    os.environ.pop(name, None)
            with self.assertRaises(ValueError):
                Settings.from_env()
        # execute(): a synthetic-market deep job never decrypts
        # data keys (queue.data_keys is not even called).
        from portfolio_scenarios import scenario_report
        snapshot = {"as_of": "2026-12-01", "positions": [{
            "symbol": "FAMALPHA", "name": "합성전자",
            "market": "NASDAQ", "currency": "USD",
            "price_quality": "synthetic", "asset_type": "company",
            "weight_pct": 100.0, "quantity": "1", "price": "10",
            "value_krw": "10"}]}
        base = {"report_at": "2026-12-20T00:00:00Z",
                "scenario": scenario_report(
                    snapshot, "2026-12-20T00:00:00Z",
                    reason="synthetic")}
        decrypted = []

        class FakeQueue:
            def payload(self, job_id, lease):
                return "deep", snapshot, base

            def lease_until(self, job_id, lease):
                return None

            def funding_key(self, job_id, lease):
                return "operator", None

            def data_keys(self, job_id, lease):
                decrypted.append(True)
                return {"fred": FRED_USER}, ()

            def finish(self, job_id, lease, status, packet,
                       reason=None):
                self.finished = status

        queue = FakeQueue()
        execute(queue, "job", "lease")  # synthetic market default
        self.assertEqual(decrypted, [])
        self.assertIn(queue.finished, ("completed", "partial"))

    def test_terms_disclose_cache_exception_and_decrypt_fallback(self):
        from hosted.terms import TERMS_VERSION, terms_payload
        self.assertEqual(TERMS_VERSION, "2026-12-20-draft-9")
        section9 = [section for section in
                    terms_payload()["sections"]
                    if section["title"].startswith("9.")][0]["body"]
        self.assertIn("공유 캐시는 예외", section9)
        self.assertIn("검증되지 않았다", section9)
        self.assertIn("복호화할 수", section9)
        self.assertIn("운영자 경로로 수집", section9)


if __name__ == "__main__":
    unittest.main()
