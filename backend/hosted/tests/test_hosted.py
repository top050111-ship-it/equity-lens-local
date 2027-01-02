"""Private application contracts exercised on an isolated synthetic database."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
import unittest

from fastapi.testclient import TestClient
import jwt
from sqlalchemy import create_engine, delete, func, insert, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from hosted.analysis import SyntheticProvider, execute
from hosted.app import PREFIX, create_app
from hosted.identity import AUDIENCE, digest
from hosted.jobs import JOBS, USAGE, Queue
from hosted.settings import Settings
from hosted.public_data import FeedUnavailable, SecPublicTransport
from hosted.market import SyntheticMarket
from hosted.store import (AUDIT_LOG, CONSENTS, INVITES, PORTFOLIOS, REPORTS,
                          SCHEMA_MIGRATIONS, SESSIONS, AttemptLimiter,
                          SlidingWindowLimiter, Store, epoch)
from hosted.terms import TERMS_VERSION, consent_version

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
        self.assertEqual(self.admin.post("/session", {"consent_version": consent_version("off")}).status_code, 204)

    def invite(self, name):
        issued = self.admin.post("/admin/invites", {"email": name + "@example.test"})
        self.assertEqual(issued.status_code, 201, issued.text)
        return issued.json()

    def member(self, name):
        invite = self.invite(name)
        member = Visitor(self.app, name)
        profile = member.get("/session").json()
        self.assertEqual(profile["state"], "invitation")
        self.assertTrue(profile["consent_required"])
        self.assertEqual(member.post("/session", {"code": invite["code"],
                                                  "consent_version": consent_version("off")}).status_code, 204)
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
        self.assertEqual(alice.post("/session", {"code": invitation["code"], "consent_version": consent_version("off")}).status_code, 204)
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
        # Stage 1.5: revoking a used code no longer touches the
        # account that joined through it; the lineage action is the
        # separate, deliberate step.
        self.assertEqual(self.admin.request("DELETE", f"/admin/invites/{invitation['id']}").status_code, 204)
        self.assertEqual(alice.get("/reports").status_code, 200)
        lineage = self.admin.post(
            f"/admin/invites/{invitation['id']}/lineage-action",
            {"action": "block", "confirm": True,
             "reason_code": "suspected_sharing"})
        self.assertEqual(lineage.status_code, 200, lineage.text)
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
        self.assertEqual(bob.get(paths[0]).status_code, 404)
        for path in paths[1:]:
            self.assertEqual(bob.post(path, {"confirm": True}).status_code, 404)
            self.assertEqual(bob.get(path).status_code, 405)
        self.assertEqual(bob.request("DELETE", paths[0]).status_code, 404)
        self.assertEqual(self.enqueue(bob, report).status_code, 404)
        self.assertEqual(self.admin.get(paths[0]).status_code, 404)
        self.assertEqual(bob.get("/admin").status_code, 403)
        admin = self.admin.get("/admin").json()
        # Stage 1.5 lists every account, owner included and marked.
        self.assertEqual(len(admin["members"]), 3)
        self.assertFalse(admin["ai_enabled"])
        self.assertNotIn("reports", admin)
        self.assertTrue(all(
            {"id", "email", "active", "deep_allowed", "role", "blocked",
             "trusted", "created_at", "last_login_at", "invite", "usage",
             "quota"} <= set(row) for row in admin["members"]))
        self.assertEqual(
            [row["role"] for row in admin["members"]].count("admin"), 1)
        self.assertEqual(alice.request("GET", "/reports", claims={"aud": "other"}).status_code, 401)
        self.assertEqual(alice.request("GET", "/reports", claims={"path": PREFIX + "/portfolio"}).status_code, 401)
        self.assertEqual(alice.request("GET", "/reports", claims={"iat": epoch()-40, "exp": epoch()-20}).status_code, 401)
        direct = alice.client.get(PREFIX + "/reports", headers={"oai-authenticated-user-id": "alice",
                                                               "oai-authenticated-user-email": "alice@example.test"})
        self.assertEqual(direct.status_code, 401)
        self.assertEqual(alice.request("POST", "/reports", {"revision": report["revision"]},
                                       headers={"Origin": "https://unrelated.example"}).status_code, 403)
        self.assertEqual(alice.post(paths[1], {}).status_code, 422)
        exported = alice.post(paths[1], {"confirm": True})
        self.assertIn("attachment", exported.headers["content-disposition"])
        markdown = alice.post(paths[2], {"confirm": True}).text
        self.assertIn("과거 롤링", markdown)
        self.assertIn("투자 자문", markdown)
        self.assertEqual(alice.request("DELETE", paths[0]).status_code, 204)
        self.assertEqual(alice.get(paths[0]).status_code, 404)

    def test_duplicate_submission_snapshot_freeze_and_mock_models(self):
        alice = self.member("alice")
        report = self.report(alice)
        rolling = report["basic"]["scenario"]
        self.assertEqual(rolling["version"], 2)
        self.assertTrue(all(set(row) == {"months", "return_basis", "rolling"} for row in rolling["horizons"]))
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
        self.assertEqual(rich["portfolio_scenarios"], rolling)

    def test_saved_version_one_report_exposes_existing_rolling_results(self):
        alice = self.member("alice")
        report = self.report(alice)
        rolling = report["basic"]["scenario"]
        legacy = {**rolling, "version": 1, "settings": {**rolling["settings"], "paths": 400},
                  "horizons": [{**row, "monte_carlo": {"status": "ok"}} for row in rolling["horizons"]]}
        with self.store.transaction() as db:
            owner_id = db.scalar(select(REPORTS.c.owner_id).where(REPORTS.c.id == report["id"]))
            basic = self.store.encode_field(owner_id, "basic", {**report["basic"], "scenario": legacy},
                                            row_id=report["id"])
            db.execute(update(REPORTS).where(REPORTS.c.id == report["id"]).values(basic=basic))
        self.assertEqual(alice.get(f"/reports/{report['id']}").json()["basic"]["scenario"], rolling)

    def test_atomic_quota_and_uncertain_lease(self):
        self.enable()
        alice, bob = self.member("alice"), self.member("bob")
        report_a, report_b = self.report(alice), self.report(bob)
        for user, report in ((alice, report_a), (bob, report_b)):
            self.assertEqual(self.enqueue(user, report).status_code, 202)
        self.queue = Queue(self.store)
        self.queue.settings = replace(self.settings, global_daily_micro_usd=4500)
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
            self.assertEqual(usage["held"], 4500)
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
        sleeps = []
        first = SecPublicTransport(self.store, contact, approved=True,
                                   transport=request,
                                   sleep=sleeps.append)
        separate_worker = SecPublicTransport(
            Store(self.settings), contact, approved=True,
            transport=request, sleep=sleeps.append)
        self.addCleanup(separate_worker.store.engine.dispose)
        with self.assertRaisesRegex(FeedUnavailable, "sec_unapproved_route"):
            first.get("https://unrelated.example/submissions/CIK0000000001.json")
        self.assertEqual(first.get(url), {"filings": {}})
        # Shared cache: the same document from another worker is a
        # cache hit, not a second live request.
        self.assertEqual(separate_worker.get(url), {"filings": {}})
        request.assert_called_once()
        # A different document waits for the deployment-wide fair
        # access slot (250ms) instead of bursting or failing.
        other = "https://data.sec.gov/submissions/CIK0000000002.json"
        self.assertEqual(separate_worker.get(other), {"filings": {}})
        self.assertEqual(request.call_count, 2)
        self.assertTrue(sleeps and 0 < sleeps[-1] <= 0.25)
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
        self.assertEqual(alice.get("/account/export").status_code, 405)
        export = alice.post("/account/export", {"confirm": True})
        self.assertEqual([row["id"] for row in export.json()["reports"]], [report["id"]])
        self.assertNotIn(other["id"], export.text)
        self.enable()
        job = self.enqueue(alice, report).json()
        self.assertEqual(alice.request("DELETE", "/account").status_code, 204)
        self.assertEqual(alice.post("/account/export", {"confirm": True}).status_code, 401)
        self.assertEqual(bob.get(f"/reports/{other['id']}").status_code, 200)
        with self.store.transaction() as db:
            self.assertIsNone(db.scalar(select(REPORTS.c.id).where(REPORTS.c.id == report["id"])))
            row = db.execute(select(JOBS).where(JOBS.c.id == job["id"])).mappings().one()
            self.assertEqual((row["owner_id"], row["report_id"], row["status"]), (None, None, "cancelled"))
            self.assertEqual(db.scalar(select(func.count()).select_from(PORTFOLIOS)), 1)


class PortfolioDateTests(unittest.TestCase):
    def test_review_available_before_nine_am_kst(self):
        from hosted.portfolio import Portfolio
        from portfolio_review import portfolio_review
        result = {"research_v2": {}, "created_at": "2025-01-31T16:00:00Z"}
        for basis, field in (("weight", "weight_pct"), ("value", "value_krw"), ("priced", "quantity")):
            rows = [{**row, field: n} for row, n in zip(SYNTH["positions"], (60, 40))]
            if basis != "priced":
                for row in rows:
                    del row["price"], row["quantity"]
            portfolio = Portfolio.model_validate({**SYNTH, "basis": basis, "positions": rows,
                                                   "fx": 1400 if basis == "priced" else None})
            review = portfolio_review(result, portfolio.freeze())
            self.assertEqual(review["status"], "ok", review)
            self.assertEqual(review["usd_pct"], 100)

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

class HardeningTests(unittest.TestCase):
    """PR 4: session cap, progressive-delay limiter, pool, read gate."""

    def test_attempt_limiter_delays_progressively_without_lockout(self):
        clock = [1000.0]
        sleeps = []
        limiter = AttemptLimiter(8.0, clock=lambda: clock[0],
                                 sleep=lambda seconds: sleeps.append(seconds))
        key = ("session", "alice@example.test")
        self.assertEqual(limiter.wait(key), 0.0)
        for expected in (0.5, 1.0, 2.0, 4.0, 8.0, 8.0):
            self.assertEqual(limiter.record_failure(key), expected)
        # The next attempt waits out the cap, then proceeds: delayed,
        # never locked out. A success resets the progression.
        limiter.wait(key)
        self.assertEqual(sleeps, [8.0])
        limiter.record_success(key)
        self.assertEqual(limiter.wait(key), 0.0)
        self.assertEqual(limiter.record_failure(key), 0.5)
        # Other keys are unaffected by one key's failures.
        self.assertEqual(limiter.wait(("session", "bob@example.test")), 0.0)

    def test_attempt_limiter_serializes_forty_parallel_attempts(self):
        # 40 simultaneous attempts for one key must not all read the
        # same remaining delay and burst through together: slots are
        # reserved atomically, spaced 0.5s apart, with any single
        # wait still capped (no lockout of the correct code).
        clock = [1000.0]
        sleeps, sleeps_lock = [], threading.Lock()

        def record(seconds):
            with sleeps_lock:
                sleeps.append(seconds)

        limiter = AttemptLimiter(8.0, clock=lambda: clock[0], sleep=record)
        key = ("session", "alice@example.test")
        barrier = threading.Barrier(40)

        def attempt():
            barrier.wait(timeout=10)
            return limiter.wait(key)

        with ThreadPoolExecutor(max_workers=40) as pool:
            waits = sorted(pool.map(lambda _: attempt(), range(40)))
        self.assertEqual(waits[:17], [index * 0.5 for index in range(17)])
        self.assertTrue(all(wait == 8.0 for wait in waits[17:]))
        self.assertLessEqual(max(waits), 8.0)  # delay cap, never a lockout
        self.assertEqual(sorted(sleeps), [wait for wait in waits if wait > 0])
        self.assertEqual(limiter._waiters, 0)
        # The queue horizon is clamped: after the cap passes, the key
        # is usable again instead of staying scheduled far ahead.
        clock[0] += 9.0
        self.assertEqual(limiter.wait(key), 0.0)
        # A different key was never delayed by the flood.
        self.assertEqual(limiter.wait(("session", "bob@example.test")), 0.0)

    def test_session_cap_revokes_oldest_and_prunes_expired(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        settings = Settings("local", "sqlite+pysqlite:///" + str(Path(temp.name) / "h.sqlite"),
                            ISSUER, KEY, frozenset({"owner@example.test"}), "mock",
                            max_sessions_per_account=3)
        store = Store(settings); self.addCleanup(store.engine.dispose)
        store.initialize()
        app = create_app(settings, store,
                         attempt_limiter=AttemptLimiter(sleep=lambda _: None))
        admin = Visitor(app, "owner")
        self.assertEqual(admin.post("/session", {"consent_version": consent_version("off")}).status_code, 204)
        invite = admin.post("/admin/invites", {"email": "alice@example.test"}).json()
        cookies = []
        for index in range(5):
            visitor = Visitor(app, "alice")
            body = {"code": invite["code"], "consent_version": consent_version("off")} if index == 0 else {}
            response = visitor.post("/session", body)
            self.assertEqual(response.status_code, 204, response.text)
            cookies.append(visitor.client.cookies.get(settings.cookie_name))
            # No expiry stagger: logins land in the same second and
            # share expires_at, so the cap must revoke by creation
            # sequence (oldest first), not by expiry or digest order.
        with store.transaction(read_only=True) as db:
            live = db.scalar(select(func.count()).select_from(SESSIONS).where(
                ~SESSIONS.c.revoked, SESSIONS.c.expires_at > epoch()))
        # 3 for alice (cap) + 1 for the admin.
        self.assertEqual(live, 4)
        # The newest cookie works; the oldest was revoked by the cap.
        newest = Visitor(app, "alice")
        newest.client.cookies.set(settings.cookie_name, cookies[-1])
        self.assertEqual(newest.get("/session").json()["state"], "authenticated")
        oldest = Visitor(app, "alice")
        oldest.client.cookies.set(settings.cookie_name, cookies[0])
        self.assertNotEqual(oldest.get("/session").json().get("state"),
                            "authenticated")
        second = Visitor(app, "alice")
        second.client.cookies.set(settings.cookie_name, cookies[1])
        self.assertNotEqual(second.get("/session").json().get("state"),
                            "authenticated")
        third = Visitor(app, "alice")
        third.client.cookies.set(settings.cookie_name, cookies[2])
        self.assertEqual(third.get("/session").json()["state"],
                         "authenticated")

    def test_failed_invite_attempts_are_delayed_not_locked(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        settings = Settings("local", "sqlite+pysqlite:///" + str(Path(temp.name) / "h.sqlite"),
                            ISSUER, KEY, frozenset({"owner@example.test"}), "mock")
        store = Store(settings); self.addCleanup(store.engine.dispose)
        store.initialize()
        sleeps = []
        limiter = AttemptLimiter(8.0, sleep=sleeps.append)
        app = create_app(settings, store, attempt_limiter=limiter)
        admin = Visitor(app, "owner")
        self.assertEqual(admin.post("/session", {"consent_version": consent_version("off")}).status_code, 204)
        invite = admin.post("/admin/invites", {"email": "alice@example.test"}).json()
        alice = Visitor(app, "alice")
        wrong = "A" * 43
        for _ in range(3):
            self.assertEqual(alice.post("/session", {"code": wrong}).status_code, 403)
        # Progressive waits were slept through before later attempts...
        self.assertTrue(sleeps and max(sleeps) <= 8.0)
        # ...and the correct code still works: no lockout.
        self.assertEqual(alice.post("/session", {"code": invite["code"], "consent_version": consent_version("off")}).status_code, 204)

    def test_pool_is_bounded_and_reads_bypass_the_write_gate(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        settings = Settings("local", "sqlite+pysqlite:///" + str(Path(temp.name) / "h.sqlite"),
                            ISSUER, KEY, frozenset(), "mock",
                            db_pool_size=3, db_pool_timeout_seconds=7)
        store = Store(settings); self.addCleanup(store.engine.dispose)
        store.initialize()
        self.assertEqual(store.engine.pool.size(), 3)
        self.assertEqual(store.engine.pool.timeout(), 7)
        # While a write transaction holds the gate, a read-only
        # transaction still completes (separate connection).
        with store.transaction() as writer:
            writer.execute(select(REPORTS.c.id))
            with store.transaction(read_only=True) as reader:
                self.assertIsNotNone(reader.scalar(
                    select(func.count()).select_from(REPORTS)))



class Stage1Tests(unittest.TestCase):
    """Invite-distribution stage 1: consent, audit, rate limits, migrations."""

    def setUp(self):
        HostedTests.setUp(self)
        for helper in ("invite", "member", "report", "enable", "enqueue"):
            setattr(self, helper, getattr(HostedTests, helper).__get__(self))

    def test_consent_gates_invite_acceptance_without_consuming_it(self):
        invite = self.invite("alice")
        alice = Visitor(self.app, "alice")
        terms = alice.get("/terms").json()
        self.assertEqual(terms["version"], consent_version("off"))
        self.assertEqual(terms["terms_version"], TERMS_VERSION)
        self.assertNotIn("plaintext_remaining", terms)
        self.assertTrue(terms["draft"])
        joined = " ".join(section["body"] for section in terms["sections"])
        for phrase in ("투자 자문", "평문", "partial", "백업", "쿼터", "모델"):
            self.assertIn(phrase, joined)
        refused = alice.post("/session", {"code": invite["code"]})
        self.assertEqual((refused.status_code, refused.json()["error"]),
                         (403, "consent_required"))
        stale = alice.post("/session", {"code": invite["code"],
                                        "consent_version": "old-version"})
        self.assertEqual(stale.status_code, 403)
        # The invite survived both refusals and works with consent.
        accepted = alice.post("/session", {"code": invite["code"],
                                           "consent_version": consent_version("off")})
        self.assertEqual(accepted.status_code, 204, accepted.text)
        with self.store.transaction(read_only=True) as db:
            rows = db.execute(select(CONSENTS)).mappings().all()
        mine = [row for row in rows
                if row["terms_version"] == consent_version("off")]
        self.assertEqual(len(mine), 2)  # admin + alice, version + time recorded
        self.assertTrue(all(row["accepted_at"] > 0 for row in mine))

    def test_terms_version_bump_blocks_until_reconsent(self):
        alice = self.member("alice")
        report = self.report(alice)
        with self.store.transaction() as db:
            db.execute(update(CONSENTS).values(terms_version="previous-version"))
        profile = alice.get("/session").json()
        self.assertEqual(profile["state"], "consent")
        self.assertEqual(alice.get("/reports").status_code, 403)
        # Data rights stay open without consent; everything else waits.
        self.assertEqual(alice.post("/account/export", {"confirm": True}).status_code, 200)
        self.assertEqual(alice.post("/consent", {"version": "previous-version"}).status_code, 403)
        self.assertEqual(alice.post("/consent", {"version": consent_version("off")}).status_code, 204)
        self.assertEqual(alice.get("/session").json()["state"], "authenticated")
        self.assertEqual(alice.get(f"/reports/{report['id']}").status_code, 200)

    def test_audit_log_minimum_set_without_private_material(self):
        alice = self.member("alice")
        report = self.report(alice)
        self.assertEqual(alice.post(f"/reports/{report['id']}/export/md",
                                    {"confirm": True}).status_code, 200)
        self.assertEqual(alice.post("/account/export", {"confirm": True}).status_code, 200)
        self.enable()
        self.assertEqual(self.admin.request("PUT", "/admin/ai", {"enabled": False}).status_code, 204)
        bob = self.member("bob")
        bob_id = bob.get("/session").json()["account_id"]
        self.assertEqual(self.admin.request("DELETE", f"/admin/members/{bob_id}").status_code, 204)
        spare = self.invite("carol")
        self.assertEqual(self.admin.request("DELETE", f"/admin/invites/{spare['id']}").status_code, 204)
        self.assertEqual(alice.request("DELETE", "/account").status_code, 204)
        audit = self.admin.get("/admin").json()["audit"]
        events = [row["event"] for row in audit]
        for event in ("invite_issued", "invite_revoked", "member_revoked",
                      "ai_switch", "account_deleted", "account_export",
                      "report_export", "consent_recorded"):
            self.assertIn(event, events)
        blob = str(audit)
        for private in ("FAMALPHA", "alice@example.test", "63000"):
            self.assertNotIn(private, blob)
        self.assertEqual(bob.get("/admin").status_code, 401)

    def test_export_and_report_rate_limits_per_account_and_ip(self):
        clock = [1000.0]
        limiter = SlidingWindowLimiter(clock=lambda: clock[0])
        account = (("export", "a"), 2, 3600)
        ip = (("export-ip", "h"), 3, 3600)
        self.assertEqual(limiter.check([account, ip]), 0)
        self.assertEqual(limiter.check([account, ip]), 0)
        self.assertGreater(limiter.check([account, ip]), 0)  # account cap
        # A rejected hit is not recorded against the IP key either.
        other = (("export", "b"), 2, 3600)
        self.assertEqual(limiter.check([other, ip]), 0)
        self.assertGreater(limiter.check([other, ip]), 0)  # IP cap now
        clock[0] += 3601
        self.assertEqual(limiter.check([account, ip]), 0)

    def test_export_rate_limit_returns_429(self):
        from hosted.app import create_app as make_app
        app = make_app(self.settings, self.store,
                       rate_limiter=SlidingWindowLimiter())
        admin = Visitor(app, "owner")
        self.assertEqual(admin.post("/session", {}).status_code, 204)
        invite = admin.post("/admin/invites", {"email": "alice@example.test"}).json()
        alice = Visitor(app, "alice")
        self.assertEqual(alice.post("/session", {"code": invite["code"],
            "consent_version": consent_version("off")}).status_code, 204)
        statuses = [alice.post("/account/export", {"confirm": True}).status_code
                    for _ in range(12)]
        self.assertEqual(statuses[:10], [200] * 10)
        self.assertEqual(statuses[10:], [429, 429])

    def test_migrations_recorded_and_upgrade_is_idempotent(self):
        with self.store.transaction(read_only=True) as db:
            versions = sorted(db.execute(
                select(SCHEMA_MIGRATIONS.c.version)).scalars())
        self.assertEqual(versions, [1, 2, 3, 4, 5, 6])
        self.store.initialize()  # second run: no-op, still ready
        # Simulate a pre-stage-1 deployment: drop stage-1 tables and
        # their version row, then migrate again in place.
        from sqlalchemy import text as sql_text
        with self.store.engine.begin() as db:
            db.execute(sql_text("DROP TABLE consents"))
            db.execute(sql_text("DROP TABLE audit_log"))
            db.execute(sql_text("DELETE FROM schema_migrations WHERE version = 2"))
        self.store.initialize()
        with self.store.transaction(read_only=True) as db:
            versions = sorted(db.execute(
                select(SCHEMA_MIGRATIONS.c.version)).scalars())
            self.assertEqual(db.scalar(select(func.count()).select_from(AUDIT_LOG)), 0)
        self.assertEqual(versions, [1, 2, 3, 4, 5, 6])

    def test_data_rights_entry_after_session_expiry_without_consent(self):
        alice = self.member("alice")
        report = self.report(alice)
        with self.store.transaction() as db:
            db.execute(update(CONSENTS).values(terms_version="previous-version"))
        # Session expires (logout stands in for expiry): the gate now
        # reports login + consent owed + an existing account.
        self.assertEqual(alice.request("DELETE", "/session").status_code, 204)
        profile = alice.get("/session").json()
        self.assertEqual(profile["state"], "login")
        self.assertTrue(profile["consent_required"])
        self.assertTrue(profile["account_exists"])
        # A normal sign-in still demands consent...
        refused = alice.post("/session", {})
        self.assertEqual((refused.status_code, refused.json()["error"]),
                         (403, "consent_required"))
        # ...but the data-rights entry opens export/delete only.
        self.assertEqual(alice.post("/session", {"data_rights": True}).status_code, 204)
        profile = alice.get("/session").json()
        self.assertEqual(profile["state"], "consent")
        self.assertTrue(profile["account_id"])
        self.assertGreater(profile["backup_retention_days"], 0)
        for path in ("/reports", "/portfolio", "/jobs", "/admin"):
            self.assertEqual(alice.get(path).status_code, 403, path)
        exported = alice.post("/account/export", {"confirm": True})
        self.assertEqual(exported.status_code, 200)
        self.assertEqual([row["id"] for row in exported.json()["reports"]],
                         [report["id"]])
        # No consent was recorded on the way in, and logout works.
        self.assertEqual(alice.get("/session").json()["state"], "consent")
        self.assertEqual(alice.request("DELETE", "/session").status_code, 204)
        # Deletion is reachable the same way, without consenting.
        self.assertEqual(alice.post("/session", {"data_rights": True}).status_code, 204)
        self.assertEqual(alice.request("DELETE", "/account").status_code, 204)
        profile = alice.get("/session").json()
        self.assertEqual(profile["state"], "invitation")
        self.assertFalse(profile["account_exists"])
        self.assertEqual(alice.post("/session", {"data_rights": True}).status_code, 403)

    def test_data_rights_never_creates_account_or_consumes_invite(self):
        invite = self.invite("carol")
        carol = Visitor(self.app, "carol")
        self.assertEqual(carol.post("/session", {"data_rights": True}).status_code, 403)
        self.assertEqual(carol.post("/session", {"code": invite["code"],
                                                 "data_rights": True}).status_code, 403)
        profile = carol.get("/session").json()
        self.assertEqual(profile["state"], "invitation")
        self.assertFalse(profile["account_exists"])
        # The invite survived and still joins with consent.
        self.assertEqual(carol.post("/session", {"code": invite["code"],
            "consent_version": consent_version("off")}).status_code, 204)
        self.assertEqual(carol.get("/session").json()["state"], "authenticated")

    def test_retry_after_is_the_actual_limiter_wait(self):
        from hosted.app import create_app as make_app
        clock = [1000.0]
        app = make_app(self.settings, self.store,
                       rate_limiter=SlidingWindowLimiter(clock=lambda: clock[0]))
        admin = Visitor(app, "owner")
        self.assertEqual(admin.post("/session", {}).status_code, 204)
        invite = admin.post("/admin/invites", {"email": "alice@example.test"}).json()
        alice = Visitor(app, "alice")
        self.assertEqual(alice.post("/session", {"code": invite["code"],
            "consent_version": consent_version("off")}).status_code, 204)
        for _ in range(10):
            self.assertEqual(alice.post("/account/export",
                                        {"confirm": True}).status_code, 200)
        clock[0] += 600  # oldest hit expires in exactly 3000s
        limited = alice.post("/account/export", {"confirm": True})
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.headers["retry-after"], "3000")

    def test_audit_store_rejects_symbol_shaped_free_text(self):
        actor, target = str(uuid4()), str(uuid4())
        with self.store.transaction() as db:
            Store.audit(db, actor, target, "report_export", "md")
            Store.audit(db, actor, None, "ai_switch", "enabled")
            Store.audit(db, None, target, "member_revoked")
            Store.audit(db, actor, actor, "consent_recorded",
                        consent_version("off"))
            for args in (
                (actor, target, "report_export", "FAMALPHA"),
                (actor, target, "report_export", "005930"),
                (actor, target, "account_export", "md"),
                (actor, None, "ai_switch", None),
                (actor, actor, "consent_recorded", "FAMALPHA"),
                (actor, actor, "consent_recorded", TERMS_VERSION),
                ("alice@example.test", target, "account_export", None),
                (actor, "FAMALPHA", "report_export", "json"),
                (12345, target, "account_export", None),
                (actor, target, "unknown_event", None),
            ):
                with self.assertRaises(ValueError, msg=str(args)):
                    Store.audit(db, *args)
        with self.store.transaction(read_only=True) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(AUDIT_LOG)
                                       .where(AUDIT_LOG.c.actor_id == actor)), 3)

    def test_ready_rejects_future_migration_version(self):
        with self.store.engine.begin() as db:
            db.execute(insert(SCHEMA_MIGRATIONS).values(version=999,
                                                       applied_at=epoch()))
        with self.assertRaises(RuntimeError):
            self.store.ready()
        with self.assertRaises(RuntimeError):
            self.store.initialize()
        with self.store.engine.begin() as db:
            db.execute(delete(SCHEMA_MIGRATIONS)
                       .where(SCHEMA_MIGRATIONS.c.version == 999))
        self.store.ready()  # known versions only: ready again

    def test_export_404_and_assembly_failure_spend_no_limit_or_audit(self):
        alice = self.member("alice")
        report = self.report(alice)

        def audit_count(event):
            with self.store.transaction(read_only=True) as db:
                return db.scalar(select(func.count()).select_from(AUDIT_LOG)
                                 .where(AUDIT_LOG.c.event == event))

        # More 404s than the hourly export cap: none may spend it.
        for _ in range(12):
            missing = alice.post(f"/reports/{uuid4()}/export/json",
                                 {"confirm": True})
            self.assertEqual(missing.status_code, 404)
        self.assertEqual(audit_count("report_export"), 0)
        # Assembly (rendering) failures likewise spend nothing.
        with patch("hosted.app.render_report", side_effect=RuntimeError("boom")):
            for _ in range(12):
                with self.assertRaises(RuntimeError):
                    alice.post(f"/reports/{report['id']}/export/md",
                               {"confirm": True})
        self.assertEqual(audit_count("report_export"), 0)
        with patch.object(Store, "decode_report", side_effect=RuntimeError("boom")):
            for _ in range(12):
                with self.assertRaises(RuntimeError):
                    alice.post("/account/export", {"confirm": True})
        self.assertEqual(audit_count("account_export"), 0)
        # The full allowance is still there for real exports, and
        # each success writes exactly one audit row.
        self.assertEqual(alice.post(f"/reports/{report['id']}/export/md",
                                    {"confirm": True}).status_code, 200)
        self.assertEqual(alice.post("/account/export",
                                    {"confirm": True}).status_code, 200)
        self.assertEqual(audit_count("report_export"), 1)
        self.assertEqual(audit_count("account_export"), 1)


class Stage15Tests(unittest.TestCase):
    """Invite-distribution stage 1.5: admin remote user management."""

    def setUp(self):
        HostedTests.setUp(self)
        for helper in ("invite", "member", "report", "enable", "enqueue"):
            setattr(self, helper, getattr(HostedTests, helper).__get__(self))

    def account_id(self, visitor):
        return visitor.get("/session").json()["account_id"]

    def admin_state(self):
        response = self.admin.get("/admin")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def member_row(self, email):
        return next(row for row in self.admin_state()["members"]
                    if row["email"] == email)

    def test_bulk_force_logout_keeps_trusted_and_owner_sessions(self):
        alice, bob, carol = (self.member("alice"), self.member("bob"),
                             self.member("carol"))
        alice_id = self.account_id(alice)
        self.assertEqual(self.admin.request(
            "PUT", f"/admin/members/{alice_id}/trusted",
            {"enabled": True, "reason_code": "owner_request"}).status_code, 204)
        preview = self.admin.post("/admin/bulk/preview",
                                  {"action": "force_logout"})
        self.assertEqual(preview.status_code, 200, preview.text)
        preview = preview.json()
        self.assertEqual(preview["count"], 2)
        self.assertEqual({row["email"] for row in preview["targets"]},
                         {"bob@example.test", "carol@example.test"})
        result = self.admin.post("/admin/bulk", {
            "action": "force_logout", "confirm": True,
            "reason_code": "suspected_sharing",
            "expected_target_ids": [row["id"] for row in preview["targets"]]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["count"], 2)
        # Trusted member and owner keep working sessions; the rest
        # are cut but may sign in again (logout is not a block).
        self.assertEqual(alice.get("/reports").status_code, 200)
        self.assertEqual(self.admin.get("/admin").status_code, 200)
        self.assertEqual(bob.get("/reports").status_code, 401)
        self.assertEqual(carol.get("/reports").status_code, 401)
        self.assertEqual(bob.post("/session", {}).status_code, 204)
        self.assertEqual(bob.get("/reports").status_code, 200)

    def test_bulk_recalculates_after_trusted_change_since_preview(self):
        alice, bob = self.member("alice"), self.member("bob")
        preview = self.admin.post("/admin/bulk/preview",
                                  {"action": "block"}).json()
        self.assertEqual({row["email"] for row in preview["targets"]},
                         {"alice@example.test", "bob@example.test"})
        # Protect alice after the preview; execution must recompute
        # server-side and spare her despite the stale preview list.
        self.assertEqual(self.admin.request(
            "PUT", f"/admin/members/{self.account_id(alice)}/trusted",
            {"enabled": True}).status_code, 204)
        result = self.admin.post("/admin/bulk", {
            "action": "block", "confirm": True,
            "reason_code": "cost_control",
            "expected_target_ids": [row["id"] for row in preview["targets"]]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual([row["email"] for row in result.json()["targets"]],
                         ["bob@example.test"])
        self.assertEqual(alice.get("/reports").status_code, 200)
        self.assertEqual(bob.get("/reports").status_code, 401)
        self.assertEqual(bob.post("/session", {}).status_code, 403)

    def test_block_prevents_relogin_and_jobs_until_unblocked(self):
        alice = self.member("alice")
        report = self.report(alice)
        self.enable()
        job = self.enqueue(alice, report).json()
        alice_id = self.account_id(alice)
        self.assertEqual(self.admin.post(
            f"/admin/members/{alice_id}/block",
            {"reason_code": "policy_violation"}).status_code, 204)
        self.assertEqual(alice.get("/reports").status_code, 401)
        # Re-login is refused, with or without a fresh-looking code,
        # and no job can be created or dispatched.
        self.assertEqual(alice.post("/session", {}).status_code, 403)
        # The gate still answers for a blocked account, but only to
        # offer the data-rights entry: no general sign-in.
        profile = alice.get("/session").json()
        self.assertEqual(profile["state"], "login")
        self.assertTrue(profile["blocked"])
        self.assertTrue(profile["account_exists"])
        self.assertEqual(self.enqueue(alice, report).status_code, 401)
        self.assertIsNone(self.queue.claim())
        with self.store.transaction(read_only=True) as db:
            self.assertEqual(db.scalar(select(JOBS.c.status).where(
                JOBS.c.id == job["id"])), "cancelled")
        row = self.member_row("alice@example.test")
        self.assertTrue(row["blocked"])
        self.assertFalse(row["active"])
        # Unblocking restores sign-in and job creation.
        self.assertEqual(self.admin.post(
            f"/admin/members/{alice_id}/unblock", {}).status_code, 204)
        self.assertEqual(alice.post("/session", {}).status_code, 204)
        self.assertEqual(alice.get("/reports").status_code, 200)
        self.assertEqual(self.enqueue(alice, report).status_code, 202)

    def test_individual_force_logout_cancels_jobs_but_allows_relogin(self):
        alice = self.member("alice")
        report = self.report(alice)
        self.enable()
        job = self.enqueue(alice, report).json()
        self.assertEqual(self.admin.post(
            f"/admin/members/{self.account_id(alice)}/force-logout",
            {"reason_code": "security"}).status_code, 204)
        self.assertEqual(alice.get("/reports").status_code, 401)
        self.assertIsNone(self.queue.claim())
        with self.store.transaction(read_only=True) as db:
            self.assertEqual(db.scalar(select(JOBS.c.status).where(
                JOBS.c.id == job["id"])), "cancelled")
        self.assertEqual(alice.post("/session", {}).status_code, 204)
        self.assertEqual(alice.get("/reports").status_code, 200)

    def test_regular_user_cannot_call_admin_api_and_no_role_grant(self):
        alice, bob = self.member("alice"), self.member("bob")
        alice_id, bob_id = self.account_id(alice), self.account_id(bob)
        calls = [
            ("GET", "/admin", None),
            ("POST", "/admin/invites", {"email": "x@example.test"}),
            ("PUT", f"/admin/members/{bob_id}/trusted", {"enabled": True}),
            ("POST", f"/admin/members/{bob_id}/force-logout", {}),
            ("POST", f"/admin/members/{bob_id}/block", {}),
            ("POST", f"/admin/members/{bob_id}/unblock", {}),
            ("PUT", f"/admin/members/{bob_id}/quota", {"quota_day_jobs": 0}),
            ("PUT", f"/admin/members/{bob_id}/deep", {"enabled": True}),
            ("DELETE", f"/admin/members/{bob_id}", None),
            ("POST", "/admin/bulk/preview", {"action": "block"}),
            ("POST", "/admin/bulk", {"action": "block", "confirm": True}),
            ("PUT", "/admin/global-caps", {"day_micro_usd": 0}),
            ("PUT", "/admin/ai", {"enabled": False}),
        ]
        for method, path, body in calls:
            response = alice.request(method, path, body)
            self.assertEqual(response.status_code, 403, (method, path))
        # No admin-grant endpoint exists for anyone, owner included.
        for method, path in (("PUT", f"/admin/members/{alice_id}/role"),
                             ("POST", f"/admin/members/{alice_id}/admin")):
            self.assertIn(self.admin.request(
                method, path, {"role": "admin"}).status_code, (404, 405))
        self.assertEqual(self.member_row("alice@example.test")["role"],
                         "member")
        # The owner cannot be targeted by member actions either.
        owner_id = self.admin_state()["admin_id"]
        self.assertEqual(self.admin.post(
            f"/admin/members/{owner_id}/block", {}).status_code, 404)
        self.assertEqual(self.admin.post(
            f"/admin/members/{owner_id}/force-logout", {}).status_code, 404)

    def test_lineage_usage_quota_and_recent_signups_are_visible(self):
        alice = self.member("alice")
        report = self.report(alice)
        self.enable()
        job = self.enqueue(alice, report).json()
        claimed = self.queue.claim()
        self.assertEqual(claimed[0], job["id"])
        self.queue.begin_call(job["id"], claimed[1], 10, 5, 100)
        self.queue.record_call(job["id"], claimed[1], 10, 5, 100)
        self.queue.finish(job["id"], claimed[1], "completed",
                          {"status": "completed"})
        state = self.admin_state()
        row = next(r for r in state["members"]
                   if r["email"] == "alice@example.test")
        self.assertIsNotNone(row["created_at"])
        self.assertIsNotNone(row["last_login_at"])
        self.assertEqual(row["invite"]["issued_by_email"],
                         "owner@example.test")
        self.assertIsNotNone(row["invite"]["issued_at"])
        self.assertIsNotNone(row["invite"]["accepted_at"])
        for period in ("today", "month", "total"):
            usage = row["usage"][period]
            self.assertEqual(usage["reports"], 1, period)
            self.assertEqual(usage["jobs"], 1, period)
            self.assertEqual(usage["tokens"], 15, period)
            self.assertEqual(usage["spent_micro_usd"], 100, period)
        self.assertEqual(row["quota"]["remaining"]["month_jobs"],
                         row["quota"]["effective"]["month_jobs"] - 1)
        invite = next(r for r in state["invites"]
                      if r["email"] == "alice@example.test")
        self.assertEqual(invite["accepted_email"], "alice@example.test")
        self.assertEqual(invite["issued_by_email"], "owner@example.test")
        self.assertEqual(state["recent_members"][0]["email"],
                         "alice@example.test")
        self.assertIn("global_caps", state)
        self.assertEqual(state["global_caps"]["day"]["level"], 0)

    def test_per_account_quota_and_global_cap_stop_new_ai_work(self):
        alice, bob = self.member("alice"), self.member("bob")
        report_a, report_b = self.report(alice), self.report(bob)
        self.enable()
        alice_id = self.account_id(alice)
        # Zero job quota: enqueue is refused immediately.
        self.assertEqual(self.admin.request(
            "PUT", f"/admin/members/{alice_id}/quota",
            {"quota_day_jobs": 0, "reason_code": "cost_control"}
        ).status_code, 204)
        refused = self.enqueue(alice, report_a)
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.json()["error"], "quota_exhausted")
        # Token quota below one summary ceiling also refuses.
        self.assertEqual(self.admin.request(
            "PUT", f"/admin/members/{alice_id}/quota",
            {"quota_month_tokens": 100}).status_code, 204)
        self.assertEqual(self.enqueue(alice, report_a).status_code, 429)
        # Reset restores the settings defaults.
        self.assertEqual(self.admin.request(
            "PUT", f"/admin/members/{alice_id}/quota", {}).status_code, 204)
        self.assertEqual(self.enqueue(alice, report_a).status_code, 202)
        # Global cap of 0 stops everyone, and the badge level is 100.
        self.assertEqual(self.admin.request(
            "PUT", "/admin/global-caps",
            {"day_micro_usd": 0, "month_micro_usd": None,
             "reason_code": "cost_control"}).status_code, 204)
        self.assertEqual(self.enqueue(bob, report_b).status_code, 429)
        caps = self.admin_state()["global_caps"]
        self.assertEqual(caps["day"]["cap_micro_usd"], 0)
        self.assertEqual(caps["day"]["level"], 100)
        self.assertTrue(caps["day"]["badge"])
        # 50/80 thresholds surface from ledger usage vs the cap.
        self.assertEqual(self.admin.request(
            "PUT", "/admin/global-caps",
            {"day_micro_usd": 9_000, "month_micro_usd": None}
        ).status_code, 204)
        claimed = self.queue.claim()
        self.assertIsNotNone(claimed)  # holds 4_500 of the 9_000 cap
        caps = self.admin_state()["global_caps"]
        self.assertEqual(caps["day"]["used_micro_usd"], 4_500)
        self.assertEqual(caps["day"]["level"], 50)
        self.assertEqual(self.admin.request(
            "PUT", "/admin/global-caps",
            {"day_micro_usd": 5_625, "month_micro_usd": None}
        ).status_code, 204)
        self.assertEqual(self.admin_state()["global_caps"]["day"]["level"], 80)

    def test_admin_actions_are_audited_with_reason_codes_only(self):
        alice, bob = self.member("alice"), self.member("bob")
        alice_id, bob_id = self.account_id(alice), self.account_id(bob)
        self.admin.request("PUT", f"/admin/members/{alice_id}/trusted",
                           {"enabled": True, "reason_code": "owner_request"})
        self.admin.request("PUT", f"/admin/members/{bob_id}/quota",
                           {"quota_day_jobs": 1,
                            "reason_code": "cost_control"})
        self.admin.request("PUT", "/admin/global-caps",
                           {"day_micro_usd": 123_456,
                            "reason_code": "cost_control"})
        self.admin.post("/admin/bulk", {"action": "force_logout",
                                        "confirm": True,
                                        "reason_code": "security"})
        self.admin.post(f"/admin/members/{bob_id}/block",
                        {"reason_code": "suspected_sharing"})
        self.admin.post(f"/admin/members/{bob_id}/unblock", {})
        audit = self.admin_state()["audit"]
        events = {(row["event"], row["detail"]) for row in audit}
        for expected in (("member_trusted", "trusted:owner_request"),
                         ("member_quota_changed", "set:cost_control"),
                         ("global_cap_changed", "set:cost_control"),
                         ("bulk_action", "force_logout:security"),
                         ("member_force_logout", "bulk_logout:security"),
                         ("member_blocked", "blocked:suspected_sharing"),
                         ("member_unblocked", "unblocked:unspecified")):
            self.assertIn(expected, events)
        blob = str(audit)
        for private in ("FAMALPHA", "alice@example.test", "bob@example.test"):
            self.assertNotIn(private, blob)
        # Free-text reasons are rejected at the API boundary.
        refused = self.admin.post(f"/admin/members/{bob_id}/block",
                                  {"reason_code": "FAMALPHA memo"})
        self.assertEqual(refused.status_code, 422)

    def test_migration_3_backfills_legacy_rows_idempotently(self):
        alice = self.member("alice")
        alice_id = self.account_id(alice)
        from hosted.store import ACCOUNTS
        with self.store.engine.begin() as db:
            # Simulate a pre-1.5 revoked member and unknown fields.
            db.execute(update(ACCOUNTS).where(ACCOUNTS.c.id == alice_id)
                       .values(active=False, blocked=False,
                               created_at=None))
            db.execute(update(INVITES).values(issued_at=None))
            db.execute(delete(SCHEMA_MIGRATIONS).where(
                SCHEMA_MIGRATIONS.c.version == 3))
        self.store.initialize()
        self.store.initialize()  # idempotent
        row = self.member_row("alice@example.test")
        self.assertTrue(row["blocked"])
        self.assertIsNotNone(row["created_at"])  # from consent time
        self.assertIsNotNone(row["invite"]["issued_at"])
        with self.store.transaction(read_only=True) as db:
            versions = sorted(db.execute(
                select(SCHEMA_MIGRATIONS.c.version)).scalars())
        self.assertEqual(versions, [1, 2, 3, 4, 5, 6])


    def test_admin_lineage_survives_over_200_invites(self):
        invitation = self.invite("alice")
        alice = Visitor(self.app, "alice")
        self.assertEqual(alice.post("/session", {
            "code": invitation["code"],
            "consent_version": consent_version("off")}).status_code, 204)
        # 204 newer pending invites push alice's accepted invite out
        # of the 200-row display list (205 invites in total).
        with self.store.transaction() as db:
            for index in range(204):
                db.execute(insert(INVITES).values(
                    id=str(uuid4()),
                    token_digest=digest(f"synthetic-pending-{index}"),
                    email=f"pending{index}@example.test",
                    expires_at=epoch() + 3600, revoked=False,
                    accepted_by=None, issued_by=None,
                    issued_at=epoch() + 1000 + index, accepted_at=None))
        state = self.admin_state()
        self.assertEqual(len(state["invites"]), 200)
        self.assertNotIn(invitation["id"],
                         [row["id"] for row in state["invites"]])
        row = next(r for r in state["members"]
                   if r["email"] == "alice@example.test")
        # Lineage is not truncated with the display list...
        self.assertEqual(row["invite"]["id"], invitation["id"])
        self.assertEqual(row["invite"]["issued_by_email"],
                         "owner@example.test")
        # ...so the lineage action keyed by that invite still works.
        action = self.admin.post(
            f"/admin/invites/{row['invite']['id']}/lineage-action",
            {"action": "force_logout", "confirm": True,
             "reason_code": "security"})
        self.assertEqual(action.status_code, 200, action.text)
        self.assertEqual(alice.get("/reports").status_code, 401)

    def test_blocked_account_data_rights_only(self):
        alice = self.member("alice")
        report = self.report(alice)
        self.enable()
        self.enqueue(alice, report)
        alice_id = self.account_id(alice)
        # Blocked and owing re-consent at once: the stage-1 consent
        # exemption and the block must compose, not cancel out.
        with self.store.transaction() as db:
            db.execute(update(CONSENTS).where(
                CONSENTS.c.account_id == alice_id
            ).values(terms_version="previous-version"))
        self.assertEqual(self.admin.post(
            f"/admin/members/{alice_id}/block",
            {"reason_code": "policy_violation"}).status_code, 204)
        profile = alice.get("/session").json()
        self.assertEqual(profile["state"], "login")
        self.assertTrue(profile["blocked"])
        self.assertTrue(profile["account_exists"])
        self.assertTrue(profile["consent_required"])
        # General re-login stays blocked, consent or not.
        self.assertEqual(alice.post("/session", {}).status_code, 403)
        self.assertEqual(alice.post("/session", {
            "consent_version": consent_version("off")}).status_code, 403)
        # The data-rights-only session opens export/delete/logout.
        self.assertEqual(alice.post(
            "/session", {"data_rights": True}).status_code, 204)
        profile = alice.get("/session").json()
        self.assertEqual(profile["state"], "data_rights")
        self.assertEqual(profile["account_id"], alice_id)
        for path in ("/reports", "/portfolio", "/jobs", "/admin"):
            self.assertEqual(alice.get(path).status_code, 401, path)
        # Not even consent recording: that would be a way back in.
        self.assertEqual(alice.post(
            "/consent", {"version": consent_version("off")}).status_code, 401)
        self.assertEqual(self.enqueue(alice, report).status_code, 401)
        self.assertIsNone(self.queue.claim())
        exported = alice.post("/account/export", {"confirm": True})
        self.assertEqual(exported.status_code, 200)
        self.assertEqual([row["id"] for row in exported.json()["reports"]],
                         [report["id"]])
        self.assertEqual(alice.request("DELETE", "/session").status_code, 204)
        self.assertEqual(alice.get("/session").json()["state"], "login")
        # Deletion is reachable the same way, without unblocking.
        self.assertEqual(alice.post(
            "/session", {"data_rights": True}).status_code, 204)
        self.assertEqual(alice.request("DELETE", "/account").status_code, 204)
        profile = alice.get("/session").json()
        self.assertEqual(profile["state"], "invitation")
        self.assertFalse(profile["account_exists"])
        self.assertFalse(profile["blocked"])
        self.assertEqual(alice.post(
            "/session", {"data_rights": True}).status_code, 403)

    def test_enqueue_reserves_queued_quota_and_global_cap(self):
        alice, bob, carol = (self.member("alice"), self.member("bob"),
                             self.member("carol"))
        report_a, report_b, report_c = (self.report(alice), self.report(bob),
                                        self.report(carol))
        self.enable(alice)
        alice_id, carol_id = self.account_id(alice), self.account_id(carol)
        # Account job quota: the queued job reserves the only slot,
        # so a second enqueue is refused before any usage exists.
        self.assertEqual(self.admin.request(
            "PUT", f"/admin/members/{alice_id}/quota",
            {"quota_day_jobs": 1}).status_code, 204)
        job_a = self.enqueue(alice, report_a)
        self.assertEqual(job_a.status_code, 202, job_a.text)
        refused = self.enqueue(alice, report_a, "deep")
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.json()["error"], "quota_exhausted")
        # Cancelling the queued job frees the reservation.
        self.assertEqual(alice.request(
            "DELETE", f"/jobs/{job_a.json()['id']}").status_code, 204)
        job_a = self.enqueue(alice, report_a)
        self.assertEqual(job_a.status_code, 202, job_a.text)
        self.assertEqual(alice.request(
            "DELETE", f"/jobs/{job_a.json()['id']}").status_code, 204)
        # Global cap: bob's queued summary reserves the whole day
        # cap, so carol is refused at enqueue, not only at claim.
        self.assertEqual(self.admin.request(
            "PUT", "/admin/global-caps",
            {"day_micro_usd": 4_500, "month_micro_usd": None}).status_code, 204)
        job_b = self.enqueue(bob, report_b)
        self.assertEqual(job_b.status_code, 202, job_b.text)
        self.assertEqual(self.enqueue(carol, report_c).status_code, 429)
        # Claim re-check still passes for the reserved job, and the
        # running hold keeps refusing carol.
        claimed = self.queue.claim()
        self.assertEqual(claimed[0], job_b.json()["id"])
        self.assertEqual(self.enqueue(carol, report_c).status_code, 429)
        self.queue.finish(job_b.json()["id"], claimed[1], "completed",
                          {"status": "completed"})
        self.assertEqual(self.admin.request(
            "PUT", "/admin/global-caps", {}).status_code, 204)
        # Account token quota: one summary ceiling exactly, reserved
        # by the queued job against a second report's summary.
        self.assertEqual(self.admin.request(
            "PUT", f"/admin/members/{carol_id}/quota",
            {"quota_day_tokens": 2_560}).status_code, 204)
        self.assertEqual(self.enqueue(carol, report_c).status_code, 202)
        saved = carol.request("PUT", "/portfolio", {
            "expected_revision": report_c["revision"],
            "data": {**SYNTH, "positions": [SYNTH["positions"][0]]}})
        self.assertEqual(saved.status_code, 200, saved.text)
        report_c2 = carol.post("/reports", {"revision": saved.json()["revision"]})
        self.assertEqual(report_c2.status_code, 201, report_c2.text)
        self.assertEqual(
            self.enqueue(carol, report_c2.json()).status_code, 429)
