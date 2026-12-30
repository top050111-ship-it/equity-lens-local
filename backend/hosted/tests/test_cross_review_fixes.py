"""Cross-review hosted fixes (2026-12-20): synthetic DB/transport only."""
from dataclasses import replace
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
import unittest
import urllib.request

from sqlalchemy import insert, select

from common import NoRedirect
from hosted.identity import Identity, digest
from hosted.jobs import Queue
from hosted.provider import BillingUncertain, OpenAIProvider
from hosted.settings import Settings
from hosted.store import (ACCOUNTS, AUDIT_LOG, JOBS, SESSIONS, USAGE,
                          Rejected, Store, epoch, new_id)
from hosted.terms import consent_version

KEY = "synthetic-local-testing-bridge-key-" + "x" * 24
ISSUER = "urn:equity-lens:synthetic"
OWNER = Identity("owner", "owner@example.test")


class CrossReviewHostedTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        url = "sqlite+pysqlite:///" + str(Path(temp.name) / "hosted.sqlite")
        self.settings = Settings("local", url, ISSUER, KEY,
                                 frozenset({"owner@example.test"}), "mock")
        self.store = Store(self.settings)
        self.addCleanup(self.store.engine.dispose)
        self.store.initialize()

    def sign_in(self, store=None):
        store = store or self.store
        with store.transaction() as db:
            return store.start_session(db, OWNER, None,
                                       consent_version("off"))

    def account(self):
        with self.store.transaction(read_only=True) as db:
            return dict(db.execute(select(ACCOUNTS)).mappings().one())

    def insert_job(self, session_digest, status="queued", finished_at=None):
        job_id = new_id()
        with self.store.transaction() as db:
            db.execute(insert(JOBS).values(
                id=job_id, owner_id=self.account()["id"], report_id=None,
                session_digest=session_digest, intent=new_id(),
                kind="summary", status=status, reason=None,
                cancel_requested=False, created_at=epoch(),
                finished_at=finished_at, lease=None, lease_until=None,
                calls=0, in_flight=False, funding="operator",
                input_tokens=0, output_tokens=0))
        return job_id

    def test_admin_role_syncs_from_env_at_sign_in(self):
        first = self.sign_in()
        self.assertEqual(self.account()["role"], "admin")
        # Removed from the admin list: demoted at next sign-in, the
        # session minted while admin is revoked, and it is audited.
        demoted_store = Store(replace(self.settings, admin_emails=frozenset()))
        self.addCleanup(demoted_store.engine.dispose)
        self.sign_in(demoted_store)
        self.assertEqual(self.account()["role"], "member")
        with self.store.transaction(read_only=True) as db:
            old = db.execute(select(SESSIONS).where(
                SESSIONS.c.digest == digest(first))).mappings().one_or_none()
            events = db.execute(select(AUDIT_LOG.c.event, AUDIT_LOG.c.detail)
                                .where(AUDIT_LOG.c.event == "admin_role_synced")
                                ).all()
        # Revoked at demotion, then pruned by the same sign-in's hygiene.
        self.assertTrue(old is None or old["revoked"])
        self.assertEqual(events, [("admin_role_synced", "demoted")])
        # Restored to the list: promoted again, also audited.
        self.sign_in()
        self.assertEqual(self.account()["role"], "admin")
        with self.store.transaction(read_only=True) as db:
            details = db.execute(select(AUDIT_LOG.c.detail).where(
                AUDIT_LOG.c.event == "admin_role_synced")).scalars().all()
        self.assertEqual(details, ["demoted", "promoted"])

    def test_existing_admin_session_loses_privileges_before_next_sign_in(self):
        from hosted.app import create_app
        from hosted.tests.test_hosted import Visitor
        first = self.sign_in()
        # Same database and existing cookie, deployed with an updated
        # allowlist. Requests must be denied before any new sign-in.
        changed = replace(self.settings, admin_emails=frozenset())
        demoted_store = Store(changed)
        self.addCleanup(demoted_store.engine.dispose)
        app = create_app(changed, demoted_store)
        visitor = Visitor(app, "owner")
        visitor.client.cookies.set(changed.cookie_name, first)
        self.assertEqual(visitor.get("/admin").status_code, 403)
        self.assertEqual(visitor.post("/admin/invites", {
            "email": "other@example.test"}).status_code, 403)
        self.assertEqual(visitor.get("/session").json()["role"], "member")
        self.assertEqual(self.account()["role"], "admin")
        # Own-data access remains available, but adding the email back
        # to the allowlist does not elevate a newly demoted member
        # session until they explicitly sign in again.
        member = self.sign_in(demoted_store)
        restored = Visitor(create_app(self.settings, self.store), "owner")
        restored.client.cookies.set(self.settings.cookie_name, member)
        self.assertEqual(restored.get("/admin").status_code, 403)
        self.assertEqual(restored.get("/session").json()["role"], "member")

    def test_session_cap_revocation_cancels_jobs(self):
        capped = Store(replace(self.settings, max_sessions_per_account=1))
        self.addCleanup(capped.engine.dispose)
        self.store = capped
        first = self.sign_in(capped)
        job_id = self.insert_job(digest(first))
        self.sign_in(capped)
        with capped.transaction(read_only=True) as db:
            job = db.execute(select(JOBS).where(
                JOBS.c.id == job_id)).mappings().one()
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["reason"], "session_revoked")

    def test_cleanup_keeps_job_with_uncertain_usage(self):
        self.sign_in()
        old = epoch() - 100 * 86400
        uncertain_job = self.insert_job("a" * 64, status="failed",
                                        finished_at=old)
        plain_job = self.insert_job("b" * 64, status="failed",
                                    finished_at=old)
        with self.store.transaction() as db:
            db.execute(insert(USAGE).values(
                job_id=uncertain_job, owner_id=self.account()["id"],
                kind="summary", day="2026-01-01", month="2026-01",
                held=100, spent=0, uncertain=True, held_tokens=0,
                funding="operator"))
        Queue(self.store).cleanup()
        with self.store.transaction(read_only=True) as db:
            remaining = set(db.execute(select(JOBS.c.id)).scalars())
        self.assertIn(uncertain_job, remaining)
        self.assertNotIn(plain_job, remaining)

    def test_global_cap_override_limited_to_10x_env_default(self):
        day_max = 10 * self.settings.global_daily_micro_usd
        month_max = 10 * self.settings.global_monthly_micro_usd
        with self.store.transaction() as db:
            self.store.set_global_caps(db, day_max, month_max)
        for day, month in ((day_max + 1, None), (None, month_max + 1)):
            with self.assertRaises(Rejected) as caught:
                with self.store.transaction() as db:
                    self.store.set_global_caps(db, day, month)
            self.assertEqual(caught.exception.status, 422)

    def test_provider_transport_never_follows_redirects(self):
        provider = OpenAIProvider(
            replace(self.settings, provider="openai",
                    provider_api_key="synthetic-not-real"))
        handlers = []

        class FakeOpener:
            def open(self, request, timeout=None):
                raise HTTPError(request.full_url, 302, "fixture",
                                Message(), None)

        def build_opener(*args):
            handlers.extend(args)
            return FakeOpener()

        with patch.object(urllib.request, "build_opener", build_opener):
            with self.assertRaises(BillingUncertain):
                provider._https_transport(
                    "https://api.openai.com/v1/responses", {}, {}, 5)
        self.assertTrue(any(isinstance(handler, NoRedirect)
                            for handler in handlers))


if __name__ == "__main__":
    unittest.main()
