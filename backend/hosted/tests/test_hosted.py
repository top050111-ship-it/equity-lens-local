"""Private application contracts exercised on an isolated synthetic database."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
import unittest

from fastapi.testclient import TestClient
import jwt
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from hosted.analysis import SyntheticProvider, execute
from hosted.app import PREFIX, create_app
from hosted.identity import AUDIENCE
from hosted.jobs import JOBS, USAGE, Queue
from hosted.settings import Settings
from hosted.public_data import FeedUnavailable, SecPublicTransport
from hosted.market import SyntheticMarket
from hosted.store import INVITES, PORTFOLIOS, REPORTS, Store, epoch

KEY = "synthetic-local-testing-bridge-key-" + "x" * 24
ISSUER = "urn:equity-lens:synthetic"
SYNTH = {
    "as_of": "2025-02-01", "basis": "priced", "fx": "1400",
    "positions": [
        {"symbol": "FAMALPHA", "market": "NASDAQ", "currency": "USD", "quantity": "2", "price": "10"},
        {"symbol": "FAMBETA", "market": "NYSE", "currency": "USD", "quantity": "1", "price": "25"},
    ],
}


class Visitor:
    def __init__(self, app, name, key=KEY):
        self.client = TestClient(app)
        self.name = name
        self.key = key

    def request(self, method, path, body=None, *, headers=None, claims=None):
        path = PREFIX + path
        at = epoch()
        token = jwt.encode({
            "iss": ISSUER, "sub": self.name, "email": self.name + "@example.test", "aud": AUDIENCE,
            "iat": at, "exp": at + 20, "htm": method, "path": urlsplit(path).path, **(claims or {}),
        }, self.key, algorithm="HS256")
        return self.client.request(method, path, json=body, headers={"Authorization": "Bearer " + token, **(headers or {})})

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body):
        return self.request("POST", path, body)


class HostedTests(unittest.TestCase):
    def setUp(self):
        test_url = os.getenv("EQUITY_HOSTED_TEST_DATABASE")
        if test_url:
            url = make_url(test_url)
            if url.get_backend_name() != "postgresql" or url.host not in {"localhost", "127.0.0.1"}:
                raise AssertionError("PostgreSQL tests require a dedicated loopback test instance")
            engine = create_engine(url)
            namespace = "synthetic_" + uuid4().hex
            with engine.begin() as db:
                db.execute(CreateSchema(namespace))

            def cleanup():
                with engine.begin() as db:
                    db.execute(DropSchema(namespace, cascade=True))
                engine.dispose()

            self.addCleanup(cleanup)
            test_url = url.update_query_dict({"options": "-csearch_path=" + namespace}).render_as_string(hide_password=False)
        else:
            temp = TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            test_url = "sqlite+pysqlite:///" + str(Path(temp.name) / "hosted.sqlite")
        self.settings = Settings("local", test_url, ISSUER, KEY, frozenset({"owner@example.test"}), "mock")
        self.store = Store(self.settings)
        self.addCleanup(self.store.engine.dispose)
        self.store.initialize()
        self.queue = Queue(self.store)
        self.app = create_app(self.settings, self.store)
        self.admin = Visitor(self.app, "owner")
        self.assertEqual(self.admin.post("/session", {}).status_code, 204)

    def invite(self, name):
        issued = self.admin.post("/admin/invites", {"email": name + "@example.test"})
        self.assertEqual(issued.status_code, 201, issued.text)
        return issued.json()

    def member(self, name):
        invite = self.invite(name)
        member = Visitor(self.app, name)
        self.assertEqual(member.get("/session").json()["state"], "invitation")
        self.assertEqual(member.post("/session", {"code": invite["code"]}).status_code, 204)
        return member

    def report(self, member, *, data=SYNTH):
        saved = member.request("PUT", "/portfolio", {"expected_revision": None, "data": data})
        self.assertEqual(saved.status_code, 200, saved.text)
        report = member.post("/reports", {"revision": saved.json()["revision"]})
        self.assertEqual(report.status_code, 201, report.text)
        return report.json()

    def enable(self, member=None):
        self.assertEqual(self.admin.request("PUT", "/admin/ai", {"enabled": True}).status_code, 204)
        if member is not None:
            owner = member.get("/session").json()["account_id"]
            self.assertEqual(self.admin.request("PUT", f"/admin/members/{owner}/deep", {"enabled": True}).status_code, 204)

    def enqueue(self, member, report, kind="summary", intent=None):
        return member.post("/jobs", {"kind": kind, "report_id": report["id"], "intent": intent or str(uuid4())})

    def test_invite_is_email_bound_single_use_and_revocable(self):
        alice, bob = Visitor(self.app, "alice"), Visitor(self.app, "bob")
        invitation = self.invite("alice")
        self.assertEqual(bob.post("/session", {"code": invitation["code"]}).status_code, 403)
        self.assertEqual(alice.post("/session", {"code": invitation["code"]}).status_code, 204)
        self.assertEqual(alice.post("/session", {"code": invitation["code"]}).status_code, 403)
        self.assertEqual(bob.get("/reports").status_code, 401)
        expired = self.invite("bob")
        with self.store.transaction() as db:
            db.execute(update(INVITES).where(INVITES.c.id == expired["id"]).values(expires_at=epoch() - 1))
            digest = db.scalar(select(INVITES.c.token_digest).where(INVITES.c.id == invitation["id"]))
        self.assertNotEqual(digest, invitation["code"])
        self.assertEqual(bob.post("/session", {"code": expired["code"]}).status_code, 403)
        report = self.report(alice)
        self.enable()
        job = self.enqueue(alice, report).json()
        self.assertEqual(self.admin.request("DELETE", f"/admin/invites/{invitation['id']}").status_code, 204)
        self.assertEqual(alice.get("/reports").status_code, 401)
        self.assertEqual(alice.post("/session", {}).status_code, 403)
        self.assertIsNone(self.queue.claim())
        with self.store.transaction() as db:
            self.assertEqual(db.scalar(select(JOBS.c.status).where(JOBS.c.id == job["id"])), "cancelled")

    def test_gateway_and_private_resources(self):
        alice, bob = self.member("alice"), self.member("bob")
        report, other = self.report(alice), self.report(bob)
        self.assertEqual(report["basic"]["total_krw"], "63000")
        self.assertEqual(report["basic"]["position_count"], 2)
        self.assertEqual(report["basic"]["scenario"]["status"], "completed")
        self.assertEqual([r["id"] for r in bob.get("/reports").json()], [other["id"]])
        self.assertEqual(bob.request("PUT", "/portfolio", {"expected_revision": report["revision"], "data": SYNTH}).status_code, 409)
        self.assertEqual(bob.request("DELETE", f"/portfolio/{report['revision']}").status_code, 404)
        paths = [f"/reports/{report['id']}", f"/reports/{report['id']}/export/json", f"/reports/{report['id']}/export/md"]
        for path in paths:
            self.assertEqual(bob.get(path).status_code, 404)
        self.assertEqual(bob.request("DELETE", paths[0]).status_code, 404)
        self.assertEqual(self.enqueue(bob, report).status_code, 404)
        self.assertEqual(self.admin.get(paths[0]).status_code, 404)
        self.assertEqual(bob.get("/admin").status_code, 403)
        admin = self.admin.get("/admin").json()
        self.assertEqual(len(admin["members"]), 2)
        self.assertFalse(admin["ai_enabled"])
        self.assertNotIn("reports", admin)
        self.assertTrue(all(set(row) == {"id", "email", "active", "deep_allowed"} for row in admin["members"]))
        self.assertEqual(alice.request("GET", "/reports", claims={"aud": "other"}).status_code, 401)
        self.assertEqual(alice.request("GET", "/reports", claims={"path": PREFIX + "/portfolio"}).status_code, 401)
        self.assertEqual(alice.request("GET", "/reports", claims={"iat": epoch()-40, "exp": epoch()-20}).status_code, 401)
        direct = alice.client.get(PREFIX + "/reports", headers={"oai-authenticated-user-id": "alice",
                                                               "oai-authenticated-user-email": "alice@example.test"})
        self.assertEqual(direct.status_code, 401)
        self.assertEqual(alice.request("POST", "/reports", {"revision": report["revision"]},
                                       headers={"Origin": "https://unrelated.example"}).status_code, 403)
        self.assertIn("attachment", alice.get(paths[1]).headers["content-disposition"])
        self.assertIn("과거 롤링", alice.get(paths[2]).text)
        self.assertEqual(alice.request("DELETE", paths[0]).status_code, 204)
        self.assertEqual(alice.get(paths[0]).status_code, 404)

    def test_duplicate_submission_snapshot_freeze_and_mock_models(self):
        alice = self.member("alice")
        report = self.report(alice)
        self.assertEqual(self.enqueue(alice, report).status_code, 403)
        self.enable()
        self.assertEqual(self.enqueue(alice, report, "deep").status_code, 403)
        self.enable(alice)
        intent = str(uuid4())
        first = self.enqueue(alice, report, intent=intent)
        self.assertEqual(first.status_code, 202, first.text)
        job = first.json()
        self.assertEqual(self.enqueue(alice, report, intent=intent).json()["id"], job["id"])
        self.assertEqual(self.enqueue(alice, report, "deep", intent=intent).status_code, 409)
        modified = {**SYNTH, "positions": [SYNTH["positions"][0]]}
        self.assertEqual(alice.request("PUT", "/portfolio", {"expected_revision": report["revision"], "data": modified}).status_code, 200)
        with self.store.transaction() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(JOBS)), 1)
        # The second worker instance represents a process restart with the same DB.
        reopened = Store(self.settings)
        self.addCleanup(reopened.engine.dispose)
        resumed = Queue(reopened)
        claimed = resumed.claim()
        execute(resumed, *claimed[:2])
        updated = alice.get(f"/reports/{report['id']}").json()
        self.assertEqual(updated["summary"]["takeaways"][0]["value"], 2)
        self.assertEqual(updated["basic"]["total_krw"], report["basic"]["total_krw"])
        deep = self.enqueue(alice, report, "deep").json()
        claim = resumed.claim()
        execute(resumed, *claim[:2])
        detail = alice.get(f"/jobs/{deep['id']}").json()
        self.assertEqual(detail["status"], "completed", detail)
        rich = alice.get(f"/reports/{report['id']}").json()["deep"]["report"]
        self.assertTrue(all(rich["section_status"][stage]["status"] == "completed" for stage in
                            ("companies", "macro", "synthesis", "technical_analysis")))

    def test_atomic_quota_and_uncertain_lease(self):
        self.enable()
        alice, bob = self.member("alice"), self.member("bob")
        report_a, report_b = self.report(alice), self.report(bob)
        for user, report in ((alice, report_a), (bob, report_b)):
            self.assertEqual(self.enqueue(user, report).status_code, 202)
        self.queue = Queue(self.store)
        self.queue.settings = replace(self.settings, global_daily_micro_usd=2000)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: self.queue.claim(), range(2)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)
        job_id, lease, _ = next(claim for claim in claims if claim)
        self.queue.begin_call(job_id, lease, 1, 1, 10)
        with self.store.transaction() as db:
            db.execute(update(JOBS).where(JOBS.c.id == job_id).values(lease_until=epoch() - 1))
        self.assertIsNone(self.queue.claim())
        with self.store.transaction() as db:
            job = db.execute(select(JOBS).where(JOBS.c.id == job_id)).mappings().one()
            usage = db.execute(select(USAGE).where(USAGE.c.job_id == job_id)).mappings().one()
            self.assertTrue(usage["uncertain"])
            self.assertEqual(usage["held"], 2000)
            self.assertEqual(job["reason"], "billing_unknown")
        for user, report in ((alice, report_a), (bob, report_b)):
            if report["id"] == job["report_id"]:
                self.assertEqual(self.enqueue(user, report).status_code, 409)
                self.assertEqual(user.get(f"/reports/{report['id']}").json()["basic"]["position_count"], 2)
        self.queue.reconcile_unknown(job_id, 17)
        with self.store.transaction() as db:
            usage = db.execute(select(USAGE).where(USAGE.c.job_id == job_id)).mappings().one()
            self.assertEqual((usage["spent"], usage["held"], usage["uncertain"]), (17, 0, False))

    def test_before_dispatch_restart_and_logout(self):
        alice = self.member("alice")
        report = self.report(alice)
        self.enable()
        job = self.enqueue(alice, report).json()
        old = self.queue.claim()
        with self.store.transaction() as db:
            db.execute(update(JOBS).where(JOBS.c.id == job["id"]).values(lease_until=epoch() - 1))
        new = self.queue.claim()
        self.assertEqual(new[0], old[0])
        self.assertNotEqual(new[1], old[1])
        self.assertEqual(alice.request("DELETE", "/session").status_code, 204)
        execute(self.queue, *new[:2])
        self.assertEqual(alice.get("/reports").status_code, 401)
        with self.store.transaction() as db:
            self.assertEqual(db.scalar(select(JOBS.c.status).where(JOBS.c.id == job["id"])), "cancelled")
            self.assertIsNone(db.scalar(select(USAGE.c.job_id).where(USAGE.c.job_id == job["id"])))

    def test_verification_failure_and_missing_prices_keep_base(self):
        alice = self.member("alice")
        positions = [{"symbol": "UNLISTED", "market": "NYSE", "currency": "USD", "value_krw": "50000"}]
        report = self.report(alice, data={"as_of": "2025-02-01", "basis": "value", "positions": positions})
        self.assertEqual(report["basic"]["total_krw"], "50000")
        self.assertNotEqual(report["basic"]["scenario"]["status"], "completed")
        self.enable()
        queued = self.enqueue(alice, report).json()

        class WrongAmount(SyntheticProvider):
            def complete(self, role, body, schema, output_limit, seconds):
                reply = super().complete(role, body, schema, output_limit, seconds)
                reply.data["takeaways"][0]["value"] = 99
                return reply

        execute(self.queue, *self.queue.claim()[:2], provider_factory=WrongAmount)
        self.assertEqual(alice.get(f"/jobs/{queued['id']}").json()["reason"], "verification_failed")
        after = alice.get(f"/reports/{report['id']}").json()
        self.assertEqual(after["basic"], report["basic"])
        self.assertIsNone(after["summary"])

    def test_market_outage_and_incomplete_deep_state(self):
        from unittest.mock import patch

        alice = self.member("alice")
        positions = [{**SYNTH["positions"][0]}, {**SYNTH["positions"][1], "symbol": "UNLISTED"}]
        with patch.object(SyntheticMarket, "scenarios", side_effect=TimeoutError("private diagnostic")):
            report = self.report(alice, data={**SYNTH, "positions": positions})
        self.assertEqual(report["basic"]["total_krw"], "63000")
        self.assertEqual(report["basic"]["scenario"]["status"], "unavailable")
        self.assertNotIn("private diagnostic", report["basic"]["scenario"]["reason"])
        self.enable(alice)
        job = self.enqueue(alice, report, "deep").json()
        execute(self.queue, *self.queue.claim()[:2])
        self.assertEqual(alice.get(f"/jobs/{job['id']}").json()["status"], "partial")
        partial = alice.get(f"/reports/{report['id']}").json()
        self.assertFalse(partial["deep"]["report"]["complete"])
        self.assertEqual(partial["basic"], report["basic"])

    def test_sec_disabled_and_aggregate_rate_limit(self):
        from unittest.mock import Mock

        request = Mock(return_value={"filings": {}})
        url = "https://data.sec.gov/submissions/CIK0000000001.json"
        contact = "service@example.test"
        with self.assertRaisesRegex(FeedUnavailable, "sec_disabled"):
            SecPublicTransport(self.store, contact, transport=request).get(url)
        first = SecPublicTransport(self.store, contact, approved=True, transport=request)
        separate_worker = SecPublicTransport(Store(self.settings), contact, approved=True, transport=request)
        self.addCleanup(separate_worker.store.engine.dispose)
        with self.assertRaisesRegex(FeedUnavailable, "sec_unapproved_route"):
            first.get("https://unrelated.example/submissions/CIK0000000001.json")
        self.assertEqual(first.get(url), {"filings": {}})
        with self.assertRaisesRegex(FeedUnavailable, "sec_rate_limit"):
            separate_worker.get(url)
        request.assert_called_once()
        self.assertEqual(request.call_args.kwargs["headers"]["User-Agent"], "Equity Lens research " + contact)

    def test_personal_keys_cannot_enable_production_models(self):
        env = {
            "EQUITY_HOSTED_ENV": "production",
            "EQUITY_HOSTED_DATABASE_URL": "postgresql+psycopg://localhost/equity?sslmode=verify-full",
            "EQUITY_SITES_BRIDGE_SECRET": KEY, "EQUITY_SITES_ISSUER": "https://synthetic.example.test",
            "EQUITY_HOSTED_PROVIDER": "disabled", "LLM_BACKEND": "codex",
            "OPENAI_API_KEY": "synthetic-local-key", "FRED_API_KEY": "synthetic-fred",
            "DART_API_KEY": "synthetic-dart", "TOSS_CLIENT_SECRET": "synthetic-toss",
        }
        with patch.dict(os.environ, env):
            hosted = Settings.from_env()
            self.assertEqual(hosted.provider, "disabled")
            self.assertNotIn("synthetic-local-key", repr(hosted))
            with patch.dict(os.environ, {"EQUITY_HOSTED_PROVIDER": "mock"}):
                with self.assertRaisesRegex(ValueError, "no approved provider"):
                    Settings.from_env()

    def test_minimum_input_and_account_deletion(self):
        alice, bob = self.member("alice"), self.member("bob")
        report = self.report(alice)
        other = self.report(bob)
        saved = alice.get("/portfolio").json()
        bad = {**SYNTH, "positions": [{**SYNTH["positions"][0], "account_number": "mock-private"}]}
        response = alice.request("PUT", "/portfolio", {"expected_revision": saved["revision"], "data": bad})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("mock-private", response.text)
        self.assertEqual(alice.get("/portfolio").json(), saved)
        export = alice.get("/account/export")
        self.assertEqual([row["id"] for row in export.json()["reports"]], [report["id"]])
        self.assertNotIn(other["id"], export.text)
        self.enable()
        job = self.enqueue(alice, report).json()
        self.assertEqual(alice.request("DELETE", "/account").status_code, 204)
        self.assertEqual(alice.get("/account/export").status_code, 401)
        self.assertEqual(bob.get(f"/reports/{other['id']}").status_code, 200)
        with self.store.transaction() as db:
            self.assertIsNone(db.scalar(select(REPORTS.c.id).where(REPORTS.c.id == report["id"])))
            row = db.execute(select(JOBS).where(JOBS.c.id == job["id"])).mappings().one()
            self.assertEqual((row["owner_id"], row["report_id"], row["status"]), (None, None, "cancelled"))
            self.assertEqual(db.scalar(select(func.count()).select_from(PORTFOLIOS)), 1)


class PortfolioDateTests(unittest.TestCase):
    def test_kst_today_is_not_a_future_valuation_date(self):
        # Judging "future" in UTC rejected a KST-today portfolio every
        # Korean morning (00:00-09:00 KST is still yesterday in UTC).
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo

        from pydantic import ValidationError

        from hosted.portfolio import Portfolio

        kst_today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        portfolio = Portfolio.model_validate({**SYNTH, "as_of": kst_today.isoformat()})
        self.assertEqual(portfolio.as_of, kst_today)
        with self.assertRaises(ValidationError):
            Portfolio.model_validate({**SYNTH, "as_of": (kst_today + timedelta(days=1)).isoformat()})
