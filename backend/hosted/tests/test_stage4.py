"""Stage 4 synthetic verification: encryption, observability,
session self-service, BYOK and OIDC. Synthetic data only; the
OIDC IdP and alert webhook are in-process fakes, BYOK keys are
fake strings that never leave the process."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import jwt
from sqlalchemy import insert, select, update

from hosted.analysis import execute
from hosted.app import create_app, device_label
from hosted.crypto import (DecryptionError, Keyring, generate_key,
                           parse_keyring)
from hosted import identity as identity_module
from hosted.identity import AUDIENCE, verify_oidc_token
from hosted.jobs import Queue, StopWork
from hosted.observability import (_REASON_VALUES, AlertDispatcher,
                                  evaluate_alerts, log_event, sanitize)
from hosted.settings import Settings
from hosted.store import (AUDIT_LOG, BYOK_KEYS, JOBS, PORTFOLIOS,
                          REPORTS, SESSIONS, USAGE, Store, epoch)
from hosted.terms import (TERMS_VERSION, consent_version,
                          terms_payload)
from hosted.tests.test_hosted import ISSUER, KEY, SYNTH, Visitor

FAKE_BYOK = "sk-synthetic-byok-key-0123456789abcdef"


def keyring_spec(*ids):
    return ",".join(f"{key_id}:{generate_key()}" for key_id in ids)


def consent_token(visitor):
    """Current state-specific consent token, as the UI fetches it."""
    return visitor.get("/terms").json()["version"]


class Stage4Base(unittest.TestCase):
    """File-backed synthetic DB so key rotation can reopen it."""

    def build(self, **overrides):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db_url = "sqlite+pysqlite:///" + str(
            Path(temp.name) / "hosted.sqlite")
        return self.reopen(**overrides)

    def reopen(self, **overrides):
        settings = Settings(
            "local", self.db_url, ISSUER, KEY,
            frozenset({"owner@example.test"}), "mock", **overrides)
        store = Store(settings)
        self.addCleanup(store.engine.dispose)
        store.initialize()
        app = create_app(settings, store)
        return settings, store, app

    def admin(self, app):
        admin = Visitor(app, "owner")
        self.assertEqual(admin.post(
            "/session",
            {"consent_version": consent_token(admin)}).status_code,
            204)
        return admin

    def member(self, app, admin, name="alice", headers=None):
        issued = admin.post("/admin/invites",
                            {"email": name + "@example.test"})
        self.assertEqual(issued.status_code, 201, issued.text)
        member = Visitor(app, name)
        response = member.request(
            "POST", "/session",
            {"code": issued.json()["code"],
             "consent_version": consent_token(member)},
            headers=headers)
        self.assertEqual(response.status_code, 204, response.text)
        return member

    def report(self, member):
        saved = member.request("PUT", "/portfolio",
                               {"expected_revision": None, "data": SYNTH})
        self.assertEqual(saved.status_code, 200, saved.text)
        created = member.post(
            "/reports", {"revision": saved.json()["revision"]})
        self.assertEqual(created.status_code, 201, created.text)
        return created.json()


class CryptoUnitTests(unittest.TestCase):
    def test_roundtrip_aad_and_wrong_key_fail_closed(self):
        spec = keyring_spec("k1")
        ring = Keyring(parse_keyring(spec), "k1")
        stored = ring.encrypt_json("owner-a", "portfolio", SYNTH)
        self.assertNotIn("FAMALPHA", json.dumps(stored))
        self.assertEqual(
            ring.decrypt_json("owner-a", "portfolio", stored), SYNTH)
        # Ciphertext copied to another owner/field must not open.
        with self.assertRaises(DecryptionError):
            ring.decrypt_json("owner-b", "portfolio", stored)
        with self.assertRaises(DecryptionError):
            ring.decrypt_json("owner-a", "basic", stored)
        # Lost/wrong key: fail closed, never garbage.
        other = Keyring(parse_keyring(keyring_spec("k1")), "k1")
        with self.assertRaises(DecryptionError):
            other.decrypt_json("owner-a", "portfolio", stored)
        # Legacy plaintext and None pass through untouched.
        self.assertEqual(ring.decrypt_json("owner-a", "basic", SYNTH),
                         SYNTH)
        self.assertIsNone(ring.encrypt_json("owner-a", "summary", None))
        # Key material never appears in reprs.
        self.assertNotIn(spec.split(":", 1)[1], repr(ring))

    def test_keyring_parsing_and_rotation_markers(self):
        with self.assertRaises(ValueError):
            parse_keyring("k1:not-a-32-byte-key")
        with self.assertRaises(ValueError):
            Keyring(parse_keyring(keyring_spec("k1")), "missing")
        old = Keyring(parse_keyring(keyring_spec("k1")), "k1")
        stored = old.encrypt_json("o", "basic", {"a": 1})
        rotated = Keyring({**old._keys,
                           **parse_keyring(keyring_spec("k2"))}, "k2")
        self.assertTrue(rotated.needs_reencrypt(stored))
        self.assertTrue(rotated.needs_reencrypt({"plain": True}))
        fresh = rotated.encrypt_json("o", "basic", {"a": 1})
        self.assertFalse(rotated.needs_reencrypt(fresh))
        self.assertEqual(rotated.decrypt_json("o", "basic", stored),
                         {"a": 1})


class EncryptionIntegrationTests(Stage4Base):
    def test_encrypted_storage_rotation_and_key_loss(self):
        spec1 = keyring_spec("k1")
        settings, store, app = self.build(
            encryption_keys=spec1, encryption_active_key="k1")
        admin = self.admin(app)
        alice = self.member(app, admin)
        report = self.report(alice)
        self.assertEqual(admin.request(
            "PUT", "/admin/ai", {"enabled": True}).status_code, 204)
        job = alice.post("/jobs", {"kind": "summary",
                                   "report_id": report["id"],
                                   "intent": str(uuid4())})
        self.assertEqual(job.status_code, 202, job.text)
        queue = Queue(store)
        claimed = queue.claim()
        execute(queue, *claimed[:2])
        # Raw rows carry no plaintext symbols anywhere.
        with store.transaction(read_only=True) as db:
            raw = json.dumps([
                dict(row) for row in db.execute(
                    select(PORTFOLIOS)).mappings()], default=str)
            raw += json.dumps([
                dict(row) for row in db.execute(
                    select(REPORTS)).mappings()], default=str)
            inventory = store.encryption_inventory(db)
        self.assertNotIn("FAMALPHA", raw)
        self.assertEqual(inventory["plaintext"], 0)
        self.assertGreater(inventory["encrypted"]["k1"], 0)
        # Owner reads/exports still see plaintext.
        self.assertEqual(
            alice.get("/portfolio").json()["data"]["positions"][0]
            ["symbol"], "FAMALPHA")
        exported = alice.post("/account/export", {"confirm": True})
        self.assertIn("FAMALPHA", exported.text)
        profile = alice.get("/session").json()
        self.assertTrue(profile["encryption_enabled"])
        self.assertIn("암호화되어 보관", json.dumps(
            alice.get("/terms").json(), ensure_ascii=False))

        # Rotate: add k2 as active, re-encrypt, drop k1.
        spec2 = spec1 + "," + keyring_spec("k2")
        _, store2, app2 = self.reopen(
            encryption_keys=spec2, encryption_active_key="k2")
        with store2.transaction() as db:
            converted = store2.reencrypt_all(db)
            inventory = store2.encryption_inventory(db)
        self.assertGreater(converted, 0)
        self.assertEqual(set(inventory["encrypted"]), {"k2"})
        # Idempotent second run converts nothing.
        with store2.transaction() as db:
            self.assertEqual(store2.reencrypt_all(db), 0)
        k2_only = "k2:" + spec2.split("k2:", 1)[1]
        _, store3, app3 = self.reopen(
            encryption_keys=k2_only, encryption_active_key="k2")
        alice3 = Visitor(app3, "alice")
        self.assertEqual(alice3.post(
            "/session",
            {"consent_version": consent_token(alice3)}).status_code,
            204)
        self.assertEqual(
            alice3.get("/portfolio").json()["data"]["positions"][0]
            ["symbol"], "FAMALPHA")

        # Key loss: reads fail closed with 503, rows preserved.
        _, store4, app4 = self.reopen(
            encryption_keys=keyring_spec("k9"),
            encryption_active_key="k9")
        alice4 = Visitor(app4, "alice")
        alice4.post("/session", {"consent_version": consent_token(alice4)})
        refused = alice4.get("/portfolio")
        self.assertEqual(refused.status_code, 503)
        self.assertEqual(refused.json()["error"], "data_unavailable")
        with store4.transaction(read_only=True) as db:
            inventory4 = store4.encryption_inventory(db)
            self.assertGreater(inventory4["unknown_key"], 0)
            self.assertEqual(inventory4["encrypted"], {})

    def test_legacy_plaintext_migration_and_rollback(self):
        _, store, app = self.build()  # no keys: legacy plaintext
        admin = self.admin(app)
        alice = self.member(app, admin)
        self.report(alice)
        with store.transaction(read_only=True) as db:
            self.assertGreater(
                store.encryption_inventory(db)["plaintext"], 0)
        self.assertIn("평문으로 저장", json.dumps(
            alice.get("/terms").json(), ensure_ascii=False))
        # Enabling keys + reencrypt converts existing rows in place.
        spec = keyring_spec("k1")
        _, store2, app2 = self.reopen(
            encryption_keys=spec, encryption_active_key="k1",
            byok_enabled=True)
        with store2.transaction() as db:
            store2.reencrypt_all(db)
            self.assertEqual(
                store2.encryption_inventory(db)["plaintext"], 0)
        alice2 = Visitor(app2, "alice")
        alice2.post("/session", {"consent_version": consent_token(alice2)})
        self.assertEqual(alice2.request("PUT", 
            "/byok", {"api_key": FAKE_BYOK}).status_code, 200)
        # Rollback: content back to plaintext, BYOK keys deleted
        # (never decrypted into a plaintext row).
        with store2.transaction() as db:
            result = store2.decrypt_all(db)
            self.assertGreater(result["decrypted"], 0)
            self.assertEqual(result["byok_keys_deleted"], 1)
            self.assertEqual(
                store2.encryption_inventory(db)["encrypted"], {})
        _, _, app3 = self.reopen()
        alice3 = Visitor(app3, "alice")
        alice3.post("/session", {"consent_version": consent_token(alice3)})
        self.assertEqual(
            alice3.get("/portfolio").json()["data"]["positions"][0]
            ["symbol"], "FAMALPHA")


class ObservabilityTests(Stage4Base):
    def test_sanitize_and_alert_thresholds(self):
        clean = sanitize({"event": "cost_cap_day", "count": 3,
                          "email": "alice@example.test",
                          "reason": "free text with spaces",
                          "portfolio": {"symbol": "FAMALPHA"}})
        self.assertEqual(clean, {"event": "cost_cap_day", "count": 3})
        payload = log_event("job_failure_rate", "warning", failures=3,
                            finished=4, failure_rate=0.75)
        self.assertNotIn("@", json.dumps(payload))
        alerts = evaluate_alerts({
            "global_caps": {"day": {"level": 80, "ratio": 0.8,
                                    "used_micro_usd": 8,
                                    "cap_micro_usd": 10},
                            "month": {"level": 50, "ratio": 0.5}},
            "uncertain": {"count": 1, "held_micro_usd": 100},
            "jobs_24h": {"finished": 4, "failures": 3,
                         "failure_rate": 0.75},
            "worker": {"age_seconds": 9999}})
        self.assertEqual(
            {alert["event"] for alert in alerts},
            {"cost_cap_day", "uncertain_ledger", "job_failure_rate",
             "worker_stale"})
        self.assertEqual(evaluate_alerts({}), [])

    def test_dispatcher_off_by_default_cooldown_and_failure(self):
        sent = []
        off = AlertDispatcher("", transport=lambda u, p: sent.append(p))
        result = off.dispatch([{"event": "cost_cap_day",
                                "level": "warning", "threshold": 80}])
        self.assertEqual((result["sent"], result["suppressed"]), (0, 1))
        self.assertEqual(sent, [])  # nothing left the process
        clock = [1000.0]
        on = AlertDispatcher(
            "https://hooks.example.test/alert",
            transport=lambda u, p: sent.append(p) or 200,
            clock=lambda: clock[0])
        alert = {"event": "cost_cap_day", "level": "warning",
                 "threshold": 80, "email": "alice@example.test"}
        self.assertEqual(on.dispatch([alert])["sent"], 1)
        self.assertNotIn("email", sent[0])
        self.assertEqual(on.dispatch([alert])["suppressed"], 1)
        clock[0] += 3601
        self.assertEqual(on.dispatch([alert])["sent"], 1)
        broken = AlertDispatcher(
            "https://hooks.example.test/alert",
            transport=lambda u, p: (_ for _ in ()).throw(OSError()),
            clock=lambda: clock[0])
        self.assertEqual(broken.dispatch([alert])["failed"], 1)

    def test_admin_observability_and_dispatch_default_off(self):
        _, store, app = self.build()
        admin = self.admin(app)
        alice = self.member(app, admin)
        self.report(alice)
        state = admin.get("/admin").json()
        observed = state["observability"]
        self.assertFalse(observed["alert_webhook_configured"])
        self.assertFalse(observed["encryption"]["configured"])
        self.assertIn("jobs_24h", observed)
        self.assertIn("uncertain", observed)
        self.assertIsNone(observed["worker"]["last_seen_at"])
        with store.transaction() as db:
            store.worker_heartbeat(db)
        state = admin.get("/admin").json()
        self.assertIsNotNone(
            state["observability"]["worker"]["last_seen_at"])
        self.assertFalse(state["observability"]["worker"]["stale"])
        dispatched = admin.post("/admin/alerts/dispatch", {})
        self.assertEqual(dispatched.status_code, 200)
        self.assertFalse(dispatched.json()["webhook_configured"])
        self.assertEqual(dispatched.json()["sent"], 0)
        # Members cannot reach observability or dispatch.
        self.assertEqual(alice.get("/admin").status_code, 403)
        self.assertEqual(
            alice.post("/admin/alerts/dispatch", {}).status_code, 403)


class SessionSelfServiceTests(Stage4Base):
    def test_list_revoke_others_and_idor(self):
        _, store, app = self.build()
        admin = self.admin(app)
        alice = self.member(
            app, admin, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh) Chrome/120 Safari/1"})
        second = Visitor(app, "alice")
        self.assertEqual(second.request(
            "POST", "/session",
            {"consent_version": consent_token(second)},
            headers={"User-Agent": "Mozilla/5.0 (iPhone) Safari/1"}
        ).status_code, 204)
        bob = self.member(app, admin, "bob")
        listing = alice.get("/sessions").json()["sessions"]
        self.assertEqual(len(listing), 2)
        current = [row for row in listing if row["current"]]
        other = [row for row in listing if not row["current"]]
        self.assertEqual(len(current), 1)
        self.assertEqual(other[0]["device_label"], "Safari · iPhone")
        self.assertEqual(current[0]["device_label"], "Chrome · macOS")
        self.assertNotIn("digest", json.dumps(listing))
        # IDOR: bob cannot revoke alice's session.
        self.assertEqual(bob.request(
            "DELETE", f"/sessions/{other[0]['id']}").status_code, 404)
        # Revoke the other session; it stops working immediately.
        self.assertEqual(alice.request(
            "DELETE", f"/sessions/{other[0]['id']}").status_code, 204)
        self.assertEqual(second.get("/session").json()["state"], "login")
        self.assertEqual(
            len(alice.get("/sessions").json()["sessions"]), 1)
        # Revoke-others keeps the current session.
        third = Visitor(app, "alice")
        third.post("/session", {"consent_version": consent_token(third)})
        result = alice.post("/sessions/revoke-others", {"confirm": True})
        self.assertEqual(result.json()["revoked"], 1)
        self.assertEqual(third.get("/session").json()["state"], "login")
        self.assertEqual(alice.get("/session").json()["state"],
                         "authenticated")
        with store.transaction(read_only=True) as db:
            events = [row[0] for row in db.execute(
                select(AUDIT_LOG.c.event))]
        self.assertIn("session_revoked", events)
        self.assertIn("sessions_revoked_others", events)

    def test_device_label_is_coarse(self):
        self.assertEqual(device_label("Mozilla Chrome/1 Windows"),
                         "Chrome · Windows")
        self.assertEqual(device_label(None), "브라우저 · 기기")
        self.assertNotIn("Mozilla", device_label("Mozilla Chrome/1"))


class ByokTests(Stage4Base):
    def encrypted_app(self, **overrides):
        spec = keyring_spec("k1")
        return self.build(encryption_keys=spec,
                          encryption_active_key="k1", **overrides)

    def test_disabled_gate_and_key_lifecycle(self):
        _, store, app = self.encrypted_app()  # BYOK off by default
        admin = self.admin(app)
        alice = self.member(app, admin)
        self.assertEqual(alice.request("PUT", 
            "/byok", {"api_key": FAKE_BYOK}).status_code, 403)
        self.assertEqual(alice.get("/byok").json(),
                         {"enabled": False, "key": None})

        _, store2, app2 = self.reopen(
            encryption_keys=store.settings.encryption_keys,
            encryption_active_key="k1", byok_enabled=True)
        alice2 = Visitor(app2, "alice")
        alice2.post("/session", {"consent_version": consent_token(alice2)})
        saved = alice2.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotIn(FAKE_BYOK, saved.text)
        status = alice2.get("/byok").json()
        self.assertTrue(status["enabled"])
        self.assertEqual(len(status["key"]["fingerprint"]), 8)
        self.assertNotIn(FAKE_BYOK, json.dumps(status))
        with store2.transaction(read_only=True) as db:
            raw = db.execute(select(BYOK_KEYS.c.ciphertext)).scalar_one()
            audit = json.dumps([dict(row) for row in db.execute(
                select(AUDIT_LOG)).mappings()], default=str)
        self.assertNotIn(FAKE_BYOK, raw)
        self.assertNotIn(FAKE_BYOK, audit)
        # Admin sees presence only, never the key/fingerprint.
        admin2 = Visitor(app2, "owner")
        admin2.post("/session", {"consent_version": consent_token(admin2)})
        state = admin2.get("/admin").json()
        member = [row for row in state["members"]
                  if row["email"] == "alice@example.test"][0]
        self.assertTrue(member["byok_present"])
        self.assertNotIn(FAKE_BYOK, json.dumps(state))
        # Export carries status only.
        exported = alice2.post("/account/export", {"confirm": True})
        self.assertNotIn(FAKE_BYOK, exported.text)
        # Delete, then BYOK jobs refuse (no operator fallback).
        report = self.report(alice2)
        self.assertEqual(alice2.request("DELETE", "/byok").status_code,
                                         204)
        self.assertIsNone(alice2.get("/byok").json()["key"])
        admin2.request("PUT", "/admin/ai", {"enabled": True})
        refused = alice2.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["error"], "byok_key_required")

    def test_byok_job_ledger_separation(self):
        _, store, app = self.encrypted_app(byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        report = self.report(alice)
        admin.request("PUT", "/admin/ai", {"enabled": True})
        # Exhaust the operator global cap: BYOK still runs, the
        # operator path does not.
        admin.request("PUT", "/admin/global-caps",
                      {"day_micro_usd": 0, "month_micro_usd": 0})
        operator = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4())})
        self.assertEqual(operator.status_code, 429)
        byok = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(byok.status_code, 202, byok.text)
        self.assertEqual(byok.json()["funding"], "byok")
        queue = Queue(store)
        claimed = queue.claim()
        self.assertIsNotNone(claimed)
        execute(queue, *claimed[:2])
        detail = alice.get(f"/jobs/{byok.json()['id']}").json()
        self.assertEqual(detail["status"], "completed", detail)
        with store.transaction(read_only=True) as db:
            rows = [dict(row) for row in db.execute(
                select(USAGE)).mappings()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["funding"], "byok")
        state = admin.get("/admin").json()
        self.assertEqual(
            state["global_caps"]["day"]["used_micro_usd"], 0)
        member = [row for row in state["members"]
                  if row["email"] == "alice@example.test"][0]
        self.assertEqual(member["usage"]["today"]["total_micro_usd"], 0)
        self.assertGreater(member["byok_usage"]["jobs"], 0)

    def test_uncertain_and_breach_stay_in_funding_lane(self):
        _, store, app = self.encrypted_app(byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        report = self.report(alice)
        admin.request("PUT", "/admin/ai", {"enabled": True})
        alice_id = alice.get("/session").json()["account_id"]
        with store.transaction() as db:
            db.execute(insert(USAGE).values(
                job_id=str(uuid4()), owner_id=alice_id, kind="summary",
                day="2026-12-20", month="2026-12", held=100, spent=0,
                uncertain=True, held_tokens=0, funding="byok"))
        # BYOK uncertain blocks BYOK, not operator work.
        self.assertEqual(alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"}).status_code, 409)
        self.assertEqual(alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4())}).status_code, 202)


class OidcTests(Stage4Base):
    ISSUER_URL = "https://idp.example.test"
    AUDIENCE_ID = "equity-lens-test-client"

    def make_idp(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        private = rsa.generate_private_key(65537, 2048)
        pem = private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())
        public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(
            private.public_key()))
        public_jwk.update({"kid": "test-key-1", "use": "sig",
                           "alg": "RS256"})
        return pem, {"keys": [public_jwk]}

    def token(self, pem, **claims):
        at = epoch()
        payload = {"iss": self.ISSUER_URL, "aud": self.AUDIENCE_ID,
                   "sub": "alice-subject", "email": "alice@example.test",
                   "email_verified": True, "iat": at, "exp": at + 600,
                   **claims}
        return jwt.encode(payload, pem, algorithm="RS256",
                          headers={"kid": "test-key-1"})

    def oidc_app(self, jwks, **overrides):
        identity_module._JWKS_CACHE.clear()
        settings, store, _ = self.build(
            oidc_enabled=True, oidc_issuer=self.ISSUER_URL,
            oidc_audience=self.AUDIENCE_ID,
            oidc_jwks_url=self.ISSUER_URL + "/jwks", **overrides)
        app = create_app(settings, store,
                         oidc_fetcher=lambda url: jwks)
        return settings, store, app

    def test_oidc_identity_feeds_invite_and_session_flow(self):
        pem, jwks = self.make_idp()
        settings, store, app = self.oidc_app(jwks)
        admin = self.admin(app)
        issued = admin.post("/admin/invites",
                            {"email": "alice@example.test"}).json()
        from fastapi.testclient import TestClient
        client = TestClient(app)
        headers = {"Authorization": "Bearer " + self.token(pem)}
        profile = client.get("/api/hosted/session", headers=headers)
        self.assertEqual(profile.json()["state"], "invitation")
        signed = client.post(
            "/api/hosted/session", headers=headers,
            json={"code": issued["code"],
                  "consent_version": consent_version("off")})
        self.assertEqual(signed.status_code, 204, signed.text)
        profile = client.get("/api/hosted/session", headers=headers)
        self.assertEqual(profile.json()["state"], "authenticated")
        self.assertTrue(profile.json()["oidc_enabled"])
        # Subject is namespaced away from Sites subjects.
        with store.transaction(read_only=True) as db:
            from hosted.store import ACCOUNTS
            subject = db.execute(select(ACCOUNTS.c.subject).where(
                ACCOUNTS.c.email == "alice@example.test")).scalar_one()
        from hashlib import sha256 as _sha
        namespace = _sha(self.ISSUER_URL.encode()).hexdigest()[:16]
        self.assertEqual(subject, f"oidc:{namespace}:alice-subject")

    def test_oidc_failures_are_fail_closed(self):
        pem, jwks = self.make_idp()
        settings, store, app = self.oidc_app(jwks)
        from fastapi.testclient import TestClient
        client = TestClient(app)
        at = epoch()
        bad_tokens = [
            self.token(pem, aud="other-client"),
            self.token(pem, iss="https://evil.example.test"),
            self.token(pem, email_verified=False),
            self.token(pem, iat=at - 7200, exp=at - 3600),
            self.token(pem, email="not-an-email"),
            # HS256 confusion: bridge-style token on the OIDC path.
            jwt.encode({"iss": self.ISSUER_URL, "aud": self.AUDIENCE_ID,
                        "sub": "x", "email": "alice@example.test",
                        "email_verified": True, "iat": at,
                        "exp": at + 600}, KEY, algorithm="HS256",
                       headers={"kid": "test-key-1"}),
        ]
        for token in bad_tokens:
            response = client.get(
                "/api/hosted/session",
                headers={"Authorization": "Bearer " + token})
            self.assertEqual(response.status_code, 401, response.text)
        # Unknown kid after refresh, and a dead JWKS endpoint.
        identity_module._JWKS_CACHE.clear()
        with self.assertRaises(ValueError):
            verify_oidc_token(self.token(pem), settings,
                              fetcher=lambda url: {"keys": []})
        identity_module._JWKS_CACHE.clear()
        def dead(url):
            raise OSError("synthetic outage")
        # JWKS outage is the same fail-closed ValueError contract
        # (API: 401), never an unhandled 500.
        with self.assertRaises(ValueError):
            verify_oidc_token(self.token(pem), settings, fetcher=dead)
        # Disabled by default: a valid RS256 token gets nothing.
        _, _, plain_app = self.build()
        plain = TestClient(plain_app)
        response = plain.get(
            "/api/hosted/session",
            headers={"Authorization": "Bearer " + self.token(pem)})
        self.assertEqual(response.status_code, 401)


class SettingsGateTests(unittest.TestCase):
    BASE_ENV = {
        "EQUITY_HOSTED_ENV": "local",
        "EQUITY_HOSTED_DATABASE_URL": "sqlite+pysqlite:///:memory:",
        "EQUITY_SITES_BRIDGE_SECRET": KEY,
        "EQUITY_SITES_ISSUER": ISSUER,
        "EQUITY_HOSTED_PROVIDER": "mock",
    }

    def from_env(self, **extra):
        with patch.dict(os.environ, {**self.BASE_ENV, **extra},
                        clear=True):
            return Settings.from_env()

    def test_stage4_gates_default_closed(self):
        settings = self.from_env()
        self.assertFalse(settings.byok_enabled)
        self.assertFalse(settings.oidc_configured)
        self.assertFalse(settings.encryption_configured)
        self.assertEqual(settings.alert_webhook_url, "")

    def test_half_configured_gates_fail_at_startup(self):
        spec = keyring_spec("k1")
        for extra in (
                {"EQUITY_HOSTED_BYOK_ENABLED": "1"},
                {"EQUITY_HOSTED_REQUIRE_ENCRYPTION": "1"},
                {"EQUITY_HOSTED_ENCRYPTION_KEYS": spec},
                {"EQUITY_HOSTED_ENCRYPTION_KEYS": spec,
                 "EQUITY_HOSTED_ENCRYPTION_ACTIVE_KEY": "nope"},
                {"EQUITY_HOSTED_OIDC_ENABLED": "1",
                 "EQUITY_HOSTED_OIDC_ISSUER": "http://idp.example.test",
                 "EQUITY_HOSTED_OIDC_AUDIENCE": "client",
                 "EQUITY_HOSTED_OIDC_JWKS_URL":
                     "https://idp.example.test/jwks"},
                {"EQUITY_HOSTED_ALERT_WEBHOOK_URL":
                     "http://hooks.example.test/alert"}):
            with self.assertRaises(ValueError, msg=str(extra)):
                self.from_env(**extra)
        settings = self.from_env(
            EQUITY_HOSTED_ENCRYPTION_KEYS=spec,
            EQUITY_HOSTED_ENCRYPTION_ACTIVE_KEY="k1",
            EQUITY_HOSTED_BYOK_ENABLED="1",
            EQUITY_HOSTED_ALERT_WEBHOOK_URL=
            "https://hooks.example.test/alert")
        self.assertTrue(settings.encryption_configured)
        self.assertTrue(settings.byok_enabled)
        self.assertNotIn(spec.split(":", 1)[1], repr(settings))

    def test_terms_version_and_encryption_wording(self):
        self.assertEqual(TERMS_VERSION, "2026-12-20-draft-7")
        off = json.dumps(terms_payload(False), ensure_ascii=False)
        on = json.dumps(terms_payload(True), ensure_ascii=False)
        self.assertIn("평문으로 저장", off)
        self.assertIn("암호화되어 보관", on)
        self.assertIn("복구할 수 없습니다", on)
        self.assertIn("BYOK", on)
        # Consent tokens are state-specific; the bare version and
        # the global plaintext count never appear in the payload.
        self.assertEqual(terms_payload(False)["version"],
                         consent_version("off"))
        self.assertEqual(terms_payload(True)["version"],
                         consent_version("on"))
        self.assertEqual(
            terms_payload(True, plaintext_remaining=3)["version"],
            consent_version("transition"))
        for payload in (terms_payload(False), terms_payload(True),
                        terms_payload(True, plaintext_remaining=3)):
            self.assertNotIn("plaintext_remaining", payload)


class Stage4FixTests(Stage4Base):
    """Inspection fixes: funding conflicts, BYOK-only, deletion,
    transitional encryption disclosure, alert coverage, OIDC
    namespace/error contract, and the P3 hardening batch."""

    def encrypted_app(self, **overrides):
        spec = keyring_spec("k1")
        return self.build(encryption_keys=spec,
                          encryption_active_key="k1", **overrides)

    def test_active_duplicate_funding_conflict_both_ways(self):
        _, store, app = self.encrypted_app(byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        report = self.report(alice)
        admin.request("PUT", "/admin/ai", {"enabled": True})
        first = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(first.status_code, 202, first.text)
        # Operator request must not silently return the BYOK job.
        conflict = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4())})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"], "funding_conflict")
        # Same funding still returns the active job.
        again = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(again.json()["id"], first.json()["id"])
        # Reverse direction on a second report.
        alice.request("DELETE", f"/jobs/{first.json()['id']}")
        with store.transaction() as db:
            db.execute(update(JOBS).values(status="cancelled"))
        operator = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4())})
        self.assertEqual(operator.status_code, 202, operator.text)
        conflict = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"], "funding_conflict")

    def test_byok_only_configuration(self):
        # Direct Settings: openai kind/model, NO operator key.
        spec = keyring_spec("k1")
        self.build()  # sets self.db_url
        settings = Settings(
            "local", self.db_url, ISSUER, KEY,
            frozenset({"owner@example.test"}), "openai",
            provider_model="gpt-5.4-mini", provider_api_key="",
            encryption_keys=spec, encryption_active_key="k1",
            byok_enabled=True)
        store = Store(settings)
        self.addCleanup(store.engine.dispose)
        store.initialize()
        app = create_app(settings, store)
        self.assertFalse(settings.provider_configured)
        self.assertTrue(settings.byok_configured)
        self.assertTrue(settings.ai_configured)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        report = self.report(alice)
        # AI switch opens on the BYOK lane alone.
        self.assertEqual(admin.request(
            "PUT", "/admin/ai", {"enabled": True}).status_code, 204)
        profile = alice.get("/session").json()
        self.assertTrue(profile["ai_enabled"])
        self.assertFalse(profile["operator_ai_enabled"])
        self.assertTrue(profile["byok_ai_enabled"])
        # Operator-funded work stays closed; BYOK queues.
        refused = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4())})
        self.assertEqual(refused.status_code, 403)
        queued = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(queued.status_code, 202, queued.text)
        state = admin.get("/admin").json()
        self.assertFalse(state["provider_configured"])
        self.assertTrue(state["byok_configured"])
        self.assertTrue(state["ai_configured"])

    def test_byok_only_from_env_and_operator_key_still_required(self):
        spec = keyring_spec("k1")
        base = {
            "EQUITY_HOSTED_ENV": "staging",
            "EQUITY_HOSTED_DATABASE_URL":
                "postgresql+psycopg://u:p@db.example.test/db"
                "?sslmode=verify-full",
            "EQUITY_SITES_BRIDGE_SECRET": KEY,
            "EQUITY_SITES_ISSUER": "https://app.example.test",
            "EQUITY_HOSTED_PROVIDER": "openai",
            "EQUITY_HOSTED_PROVIDER_MODEL": "gpt-5.4-mini",
            "EQUITY_HOSTED_ENCRYPTION_KEYS": spec,
            "EQUITY_HOSTED_ENCRYPTION_ACTIVE_KEY": "k1",
        }
        with patch.dict(os.environ, base, clear=True):
            with self.assertRaises(ValueError):
                Settings.from_env()  # no key, no BYOK
        with patch.dict(os.environ,
                        {**base, "EQUITY_HOSTED_BYOK_ENABLED": "1"},
                        clear=True):
            settings = Settings.from_env()
        self.assertFalse(settings.provider_configured)
        self.assertTrue(settings.byok_configured)

    def test_delete_byok_key_cancels_queued_and_running(self):
        _, store, app = self.encrypted_app(byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        report = self.report(alice)
        admin.request("PUT", "/admin/ai", {"enabled": True})
        queued = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"}).json()
        # A second, running BYOK job (synthetic row state).
        running_id = str(uuid4())
        alice_id = alice.get("/session").json()["account_id"]
        with store.transaction() as db:
            db.execute(insert(JOBS).values(
                id=running_id, owner_id=alice_id,
                report_id=report["id"], session_digest="x" * 64,
                intent=str(uuid4()), kind="deep", status="running",
                cancel_requested=False, created_at=epoch(), calls=1,
                in_flight=False, input_tokens=0, output_tokens=0,
                funding="byok"))
        self.assertEqual(alice.request("DELETE", "/byok").status_code,
                         204)
        with store.transaction(read_only=True) as db:
            rows = {row["id"]: dict(row) for row in db.execute(
                select(JOBS)).mappings()}
        self.assertEqual(rows[queued["id"]]["status"], "cancelled")
        self.assertEqual(rows[queued["id"]]["reason"],
                         "byok_key_deleted")
        self.assertEqual(rows[running_id]["status"], "running")
        self.assertTrue(rows[running_id]["cancel_requested"])
        # Re-registering a key does not resurrect the cancelled job.
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        with store.transaction(read_only=True) as db:
            status = db.execute(select(JOBS.c.status).where(
                JOBS.c.id == queued["id"])).scalar_one()
        self.assertEqual(status, "cancelled")

    def test_terms_transition_and_admin_alert_until_reencrypt(self):
        _, store, app = self.build()  # legacy plaintext rows
        admin = self.admin(app)
        alice = self.member(app, admin)
        self.report(alice)
        spec = keyring_spec("k1")
        _, store2, app2 = self.reopen(
            encryption_keys=spec, encryption_active_key="k1")
        alice2 = Visitor(app2, "alice")
        alice2.post("/session", {"consent_version": consent_token(alice2)})
        terms = alice2.get("/terms").json()
        self.assertEqual(terms["encryption_state"], "transition")
        # Global plaintext count is admin inventory detail, not
        # shown to every identity that can read the terms.
        self.assertNotIn("plaintext_remaining", terms)
        with store2.transaction(read_only=True) as db:
            self.assertGreater(
                store2.encryption_inventory(db)["plaintext"], 0)
        self.assertIn("전환되지 않은 기존 평문 행",
                      json.dumps(terms, ensure_ascii=False))
        admin2 = Visitor(app2, "owner")
        admin2.post("/session", {"consent_version": consent_token(admin2)})
        alerts = admin2.get("/admin").json()["observability"]["alerts"]
        self.assertIn("encryption_plaintext_remaining",
                      {alert["event"] for alert in alerts})
        with store2.transaction() as db:
            store2.reencrypt_all(db)
        terms = alice2.get("/terms").json()
        self.assertEqual(terms["encryption_state"], "on")
        self.assertNotIn("plaintext_remaining", terms)
        self.assertIn("암호화되어 보관",
                      json.dumps(terms, ensure_ascii=False))
        # Metadata plaintext scope is disclosed in every state.
        self.assertIn("운영 메타데이터는 평문으로 저장",
                      json.dumps(terms, ensure_ascii=False))

    def test_alert_coverage_cap0_never_seen_partial_uncertain(self):
        alerts = evaluate_alerts({
            "global_caps": {
                "day": {"level": 0, "ratio": None,
                        "used_micro_usd": 5, "cap_micro_usd": 0},
                "month": {"level": 0, "ratio": 0.0,
                          "used_micro_usd": 0, "cap_micro_usd": 0}},
            "uncertain": {"count": 3, "held_micro_usd": 30,
                          "by_funding": {
                              "operator": {"count": 1,
                                           "held_micro_usd": 10},
                              "byok": {"count": 2,
                                       "held_micro_usd": 20}}},
            "jobs_24h": {"by_status": {"completed": 1, "partial": 2,
                                       "failed": 1, "cancelled": 9}},
            "worker": {"age_seconds": None, "never_seen": True},
            "queue_depth": 2,
            "encryption": {"configured": True,
                           "inventory": {"plaintext": 4}}})
        events = {alert["event"] for alert in alerts}
        self.assertEqual(events, {
            "cost_cap_day", "uncertain_ledger",
            "uncertain_ledger_byok", "job_failure_rate",
            "worker_never_seen", "encryption_plaintext_remaining"})
        cap = [a for a in alerts if a["event"] == "cost_cap_day"][0]
        self.assertEqual(cap["threshold"], 100)
        rate = [a for a in alerts
                if a["event"] == "job_failure_rate"][0]
        self.assertEqual(rate["finished"], 4)  # cancelled excluded
        self.assertEqual(rate["degraded_rate"], 0.75)
        # No queue -> never-seen is not an outage alert.
        self.assertEqual(evaluate_alerts({
            "worker": {"age_seconds": None, "never_seen": True},
            "queue_depth": 0}), [])

    def test_sanitizer_value_allowlist(self):
        clean = sanitize({
            "event": "evil_event", "level": "shout", "kind": "FAMALPHA",
            "reason": "FAMALPHA", "funding": "alice@example.test",
            "provider": "unknown", "status": "whatever",
            "threshold": 63, "ratio": float("inf"),
            "failure_rate": 1.5, "count": -1, "http_status": 999,
            "queue_depth": 3})
        self.assertEqual(clean, {"queue_depth": 3})
        clean = sanitize({"event": "cost_cap_day", "level": "error",
                          "kind": "summary", "reason": "deadline",
                          "funding": "byok", "threshold": 100,
                          "ratio": 1.2, "failure_rate": 0.5})
        self.assertEqual(len(clean), 8)

    def test_oidc_namespace_full_issuer_and_jwks_401(self):
        pem_jwks = OidcTests("test_oidc_identity_feeds_invite_and_session_flow")
        pem, jwks = pem_jwks.make_idp()
        identity_module._JWKS_CACHE.clear()
        settings, store, app = self.build(
            oidc_enabled=True,
            oidc_issuer="https://idp.example.test/tenant-a",
            oidc_audience="equity-lens-test-client",
            oidc_jwks_url="https://idp.example.test/jwks")
        at = epoch()
        token = jwt.encode(
            {"iss": "https://idp.example.test/tenant-a",
             "aud": "equity-lens-test-client", "sub": "alice-subject",
             "email": "alice@example.test", "email_verified": True,
             "iat": at, "exp": at + 600, "nonce": "n-1"},
            pem, algorithm="RS256", headers={"kid": "test-key-1"})
        identity = verify_oidc_token(
            token, settings, fetcher=lambda url: jwks,
            expected_nonce="n-1")
        from hashlib import sha256 as _sha
        namespace = _sha(
            b"https://idp.example.test/tenant-a").hexdigest()[:16]
        self.assertEqual(identity.subject,
                         f"oidc:{namespace}:alice-subject")
        with self.assertRaises(ValueError):
            verify_oidc_token(token, settings,
                              fetcher=lambda url: jwks,
                              expected_nonce="wrong")
        # Dead JWKS through the API is 401, not 500.
        def dead(url):
            raise OSError("synthetic outage")
        identity_module._JWKS_CACHE.clear()
        app2 = create_app(settings, store, oidc_fetcher=dead)
        from fastapi.testclient import TestClient
        response = TestClient(app2).get(
            "/api/hosted/session",
            headers={"Authorization": "Bearer " + token})
        self.assertEqual(response.status_code, 401)

    def test_direct_settings_gate_bypass_refused(self):
        spec = keyring_spec("k1")
        for overrides in (
                {"byok_enabled": True},  # no encryption
                {"oidc_enabled": True,
                 "oidc_issuer": "http://idp.example.test",
                 "oidc_audience": "client",
                 "oidc_jwks_url": "https://idp.example.test/jwks"},
                {"alert_webhook_url": "http://hooks.example.test/a"},
                {"encryption_keys": spec,
                 "encryption_active_key": "nope"},
                {"require_encryption": True}):
            settings, store, _ = self.build()
            from dataclasses import replace as _replace
            bad = _replace(settings, **overrides)
            with self.assertRaises(ValueError, msg=str(overrides)):
                create_app(bad, store)

    def test_inventory_byok_and_salted_fingerprint(self):
        _, store, app = self.encrypted_app(byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        bob = self.member(app, admin, "bob")
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        bob.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        alice_fp = alice.get("/byok").json()["key"]["fingerprint"]
        bob_fp = bob.get("/byok").json()["key"]["fingerprint"]
        self.assertNotEqual(alice_fp, bob_fp)
        from hashlib import sha256 as _sha
        self.assertNotEqual(
            alice_fp, _sha(FAKE_BYOK.encode()).hexdigest()[:8])
        with store.transaction(read_only=True) as db:
            inventory = store.encryption_inventory(db)
        self.assertEqual(inventory["byok_keys"]["total"], 2)
        self.assertEqual(inventory["byok_keys"]["plaintext"], 0)
        self.assertEqual(
            inventory["byok_keys"]["encrypted"], {"k1": 2})

    def test_revoke_others_ignores_expired_sessions(self):
        _, store, app = self.build()
        admin = self.admin(app)
        alice = self.member(app, admin)
        second = Visitor(app, "alice")
        second.post("/session", {"consent_version": consent_token(second)})
        from hosted.identity import digest as _digest
        current = _digest(alice.client.cookies.get(
            "equity_dev_session"))
        with store.transaction() as db:
            db.execute(update(SESSIONS).where(
                SESSIONS.c.digest != current).values(
                expires_at=epoch() - 10))
        result = alice.post("/sessions/revoke-others",
                            {"confirm": True})
        self.assertEqual(result.json()["revoked"], 0)

    def test_row_bound_aad_and_legacy_reencrypt(self):
        _, store, app = self.encrypted_app()
        admin = self.admin(app)
        alice = self.member(app, admin)
        report = self.report(alice)
        alice_id = alice.get("/session").json()["account_id"]
        with store.transaction(read_only=True) as db:
            row = db.execute(select(REPORTS).where(
                REPORTS.c.id == report["id"])).mappings().one()
            snapshot = row["snapshot"]
        # Copied into another report row: must not decrypt.
        from hosted.store import Rejected
        with self.assertRaises(Rejected):
            store.decode_field(alice_id, "snapshot", snapshot,
                               row_id=str(uuid4()))
        self.assertIn("positions", store.decode_field(
            alice_id, "snapshot", snapshot, row_id=report["id"]))
        # Legacy owner+field AAD row: readable, reencrypt binds it.
        legacy = store.keyring.encrypt_json(
            alice_id, "snapshot", {"legacy": True})
        with store.transaction() as db:
            db.execute(update(REPORTS).where(
                REPORTS.c.id == report["id"]).values(snapshot=legacy))
        self.assertEqual(store.decode_field(
            alice_id, "snapshot", legacy, row_id=report["id"]),
            {"legacy": True})
        with store.transaction() as db:
            converted = store.reencrypt_all(db)
            self.assertGreaterEqual(converted, 1)
            stored = db.execute(select(REPORTS.c.snapshot).where(
                REPORTS.c.id == report["id"])).scalar_one()
        with self.assertRaises(Rejected):
            store.decode_field(alice_id, "snapshot", stored,
                               row_id=str(uuid4()))

    def test_manual_alert_dispatch_audited(self):
        _, store, app = self.build()
        admin = self.admin(app)
        self.assertEqual(admin.post(
            "/admin/alerts/dispatch", {}).status_code, 200)
        with store.transaction(read_only=True) as db:
            events = [row[0] for row in db.execute(
                select(AUDIT_LOG.c.event))]
        self.assertIn("alerts_dispatched", events)

    def test_byok_breach_cooldown(self):
        _, store, app = self.encrypted_app(byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        report = self.report(alice)
        admin.request("PUT", "/admin/ai", {"enabled": True})
        alice_id = alice.get("/session").json()["account_id"]
        with store.transaction() as db:
            db.execute(insert(JOBS).values(
                id=str(uuid4()), owner_id=alice_id,
                report_id=report["id"], session_digest="x" * 64,
                intent=str(uuid4()), kind="summary", status="failed",
                reason="provider_budget_breach",
                cancel_requested=False, created_at=epoch() - 60,
                finished_at=epoch() - 30, calls=1, in_flight=False,
                input_tokens=0, output_tokens=0, funding="byok"))
        refused = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.json()["error"],
                         "provider_budget_breach")
        # Operator lane unaffected by the BYOK cooldown.
        self.assertEqual(alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4())}).status_code, 202)

    def test_admin_cap_zero_with_usage_alerts(self):
        _, store, app = self.build()
        admin = self.admin(app)
        alice = self.member(app, admin)
        admin.request("PUT", "/admin/global-caps",
                      {"day_micro_usd": 0, "month_micro_usd": 0})
        state = admin.get("/admin").json()
        # Badge shows the stop; no cost alert until usage exists.
        self.assertEqual(state["global_caps"]["day"]["level"], 100)
        self.assertNotIn("cost_cap_day", {
            alert["event"]
            for alert in state["observability"]["alerts"]})
        alice_id = alice.get("/session").json()["account_id"]
        from hosted.jobs import periods
        day, month = periods(epoch())
        with store.transaction() as db:
            db.execute(insert(USAGE).values(
                job_id=str(uuid4()), owner_id=alice_id, kind="summary",
                day=day, month=month, held=100, spent=0,
                uncertain=False, held_tokens=0, funding="operator"))
        state = admin.get("/admin").json()
        self.assertEqual(state["global_caps"]["day"]["level"], 100)
        self.assertIn("cost_cap_day", {
            alert["event"]
            for alert in state["observability"]["alerts"]})


class Stage4RecheckFixTests(Stage4Base):
    """Re-inspection fixes: state-specific consent, sanitizer
    allowlists, inventory shape validation, settings/store
    mismatch, BYOK breach marker, funding/intent contract."""

    def encrypted_app(self, **overrides):
        spec = keyring_spec("k1")
        return self.build(encryption_keys=spec,
                          encryption_active_key="k1", **overrides)

    def test_encryption_state_flip_requires_reconsent_both_ways(self):
        _, store, app = self.build()  # plaintext wording consent
        admin = self.admin(app)
        alice = self.member(app, admin)
        report = self.report(alice)
        self.assertEqual(alice.get("/session").json()["state"],
                         "authenticated")

        # off -> transition: plaintext consent does not cover the
        # key-loss disclosure. Sign-in without the new token is
        # refused; the old (off) and bare tokens are refused too.
        spec = keyring_spec("k1")
        _, store2, app2 = self.reopen(
            encryption_keys=spec, encryption_active_key="k1")
        alice2 = Visitor(app2, "alice")
        profile = alice2.get("/session").json()
        self.assertEqual(profile["state"], "login")
        self.assertTrue(profile["consent_required"])
        self.assertEqual(profile["terms_version"],
                         consent_version("transition"))
        for body in ({}, {"consent_version": consent_version("off")},
                     {"consent_version": TERMS_VERSION}):
            refused = alice2.post("/session", body)
            self.assertEqual(
                (refused.status_code, refused.json()["error"]),
                (403, "consent_required"), body)
        # An uninvited identity reads the transition wording but
        # never the global plaintext-row count.
        stranger = Visitor(app2, "stranger")
        terms = stranger.get("/terms").json()
        self.assertEqual(terms["encryption_state"], "transition")
        self.assertNotIn("plaintext_remaining", terms)
        # Data rights stay open while re-consent is owed.
        self.assertEqual(alice2.post(
            "/session", {"data_rights": True}).status_code, 204)
        self.assertEqual(alice2.get("/session").json()["state"],
                         "consent")
        self.assertEqual(alice2.get("/reports").status_code, 403)
        self.assertEqual(alice2.post(
            "/account/export", {"confirm": True}).status_code, 200)
        self.assertEqual(alice2.post(
            "/consent", {"version": consent_version("off")}
        ).status_code, 403)
        self.assertEqual(alice2.post(
            "/consent", {"version": consent_token(alice2)}
        ).status_code, 204)
        self.assertEqual(alice2.get("/session").json()["state"],
                         "authenticated")

        # transition -> on: finishing reencrypt needs no second
        # consent (transition wording already disclosed key loss).
        with store2.transaction() as db:
            store2.reencrypt_all(db)
        self.assertEqual(alice2.get("/terms").json()
                         ["encryption_state"], "on")
        self.assertEqual(alice2.get("/session").json()["state"],
                         "authenticated")

        # A member who consented to "on" only is asked again if
        # plaintext rows reappear (on -> transition), while the
        # transition consenter above is still covered.
        admin2 = Visitor(app2, "owner")
        self.assertEqual(admin2.post(
            "/session",
            {"consent_version": consent_token(admin2)}).status_code,
            204)
        bob = self.member(app2, admin2, "bob")
        self.assertEqual(bob.get("/session").json()["state"],
                         "authenticated")
        with store2.transaction() as db:
            db.execute(update(REPORTS).where(
                REPORTS.c.id == report["id"]).values(
                basic={"as_of": "2025-02-01", "position_count": 2}))
        self.assertEqual(bob.get("/session").json()["state"],
                         "consent")
        self.assertEqual(alice2.get("/session").json()["state"],
                         "authenticated")
        self.assertEqual(bob.post(
            "/consent", {"version": consent_token(bob)}
        ).status_code, 204)
        with store2.transaction() as db:
            store2.reencrypt_all(db)
        self.assertEqual(bob.get("/session").json()["state"],
                         "authenticated")

        # on -> off (documented rollback): encrypted consent does
        # not cover plaintext storage; re-consent is required
        # again even though alice once consented to "off" -- only
        # the latest consented wording counts.
        with store2.transaction() as db:
            store2.decrypt_all(db)
        _, _, app3 = self.reopen()
        alice3 = Visitor(app3, "alice")
        profile = alice3.get("/session").json()
        self.assertTrue(profile["consent_required"])
        self.assertEqual(alice3.post("/session", {}).status_code, 403)
        self.assertEqual(alice3.post(
            "/session",
            {"consent_version": consent_version("on")}
        ).status_code, 403)
        self.assertEqual(alice3.post(
            "/session",
            {"consent_version": consent_token(alice3)}).status_code,
            204)
        self.assertEqual(alice3.get("/session").json()["state"],
                         "authenticated")
        self.assertEqual(
            alice3.get("/portfolio").json()["data"]["positions"][0]
            ["symbol"], "FAMALPHA")
        # Audit history keeps each state token consented to.
        with store2.transaction(read_only=True) as db:
            details = [row[0] for row in db.execute(
                select(AUDIT_LOG.c.detail).where(
                    AUDIT_LOG.c.event == "consent_recorded"))]
        self.assertIn(consent_version("off"), details)
        self.assertIn(consent_version("transition"), details)

    def test_sanitizer_reason_and_numeric_allowlists(self):
        clean = sanitize({
            "event": "http_error", "reason": "aapl",
            "count": 3.5, "queue_depth": 10 ** 12,
            "held_micro_usd": 10 ** 18, "http_status": 503.0,
            "threshold": 80.0, "ratio": 101, "value": 10 ** 15,
            "failure_rate": 0.5, "failures": 3})
        self.assertEqual(clean, {"event": "http_error",
                                 "failure_rate": 0.5, "failures": 3})
        clean = sanitize({
            "event": "http_error", "reason": "GET",
            "http_status": 503, "threshold": 80, "ratio": 1.2,
            "count": 3, "used_micro_usd": 10 ** 11})
        self.assertEqual(len(clean), 7)
        self.assertEqual(
            sanitize({"reason": "deadline"})["reason"], "deadline")
        self.assertNotIn("reason", sanitize({"reason": "alice"}))
        # The allowlist is exactly the codes this codebase produces:
        # HTTP methods (http_error), every job reason written by
        # cancel_jobs/finish/_terminal/StopWork handling (including
        # permission_revoked, ai_stopped, stage_incomplete,
        # analysis_interrupted and each summary_incomplete metric
        # subset), audit_write_failed, and the admin audit reason
        # codes (store.REASON_CODES). A new producer must extend
        # both lists deliberately; nothing else may pass.
        produced = {
            "GET", "POST", "PUT", "DELETE", "PATCH", "HEAD",
            "OPTIONS",
            "account_deleted", "ai_stopped", "analysis_interrupted",
            "analysis_unavailable", "audit_write_failed",
            "billing_unknown", "byok_key_deleted",
            "byok_key_required", "call_limit", "data_unavailable",
            "deadline", "deadline_partial", "input_limit",
            "lease_lost", "membership_revoked", "output_limit",
            "permission_revoked", "provider_budget_breach",
            "provider_not_configured", "quota_exhausted",
            "queue_expired", "report_deleted", "session_revoked",
            "stage_incomplete", "summary_only_provider",
            "tokenizer_unavailable", "unsupported_role",
            "usage_unconfirmed", "user_cancelled",
            "verification_failed", "worker_interrupted",
            "unspecified", "suspected_sharing", "cost_control",
            "security", "policy_violation", "owner_request",
            "summary_incomplete:position_count",
            "summary_incomplete:top_weight_pct",
            "summary_incomplete:top_three_weight_pct",
            "summary_incomplete:position_count,top_weight_pct",
            "summary_incomplete:position_count,top_three_weight_pct",
            "summary_incomplete:top_weight_pct,top_three_weight_pct",
            "summary_incomplete:position_count,top_weight_pct,"
            "top_three_weight_pct",
        }
        self.assertEqual(set(_REASON_VALUES), produced)
        for code in produced:
            self.assertEqual(sanitize({"reason": code}),
                             {"reason": code}, code)
        # Never produced, so still dropped: the bare summary prefix,
        # an out-of-order metric subset, and symbol-shaped text.
        for code in ("summary_incomplete",
                     "summary_incomplete:top_weight_pct,position_count",
                     "summary_incomplete:alice", "aapl"):
            self.assertNotIn("reason", sanitize({"reason": code}),
                             code)

    def test_inventory_shape_validation_and_alert(self):
        _, store, app = self.encrypted_app()
        admin = self.admin(app)
        alice = self.member(app, admin)
        report = self.report(alice)
        alice_id = alice.get("/session").json()["account_id"]
        good = store.keyring.encrypt_json(alice_id, "basic", {"a": 1})
        text = good["__enc__"]
        parts = text.split(":")
        unknown = {"__enc__": ":".join(
            ["v1", "k9", parts[2], parts[3]])}
        bad_nonce = {"__enc__": ":".join(
            ["v1", "k1", "AAAA", parts[3]])}
        bad_cipher = {"__enc__": ":".join(
            ["v1", "k1", parts[2], "AAAA"])}
        with store.transaction() as db:
            db.execute(update(REPORTS).where(
                REPORTS.c.id == report["id"]).values(
                snapshot=unknown, basic=bad_nonce,
                summary=bad_cipher, deep={"plain": True}))
            inventory = store.encryption_inventory(db)
        self.assertEqual(inventory["unknown_key"], 1)
        self.assertEqual(inventory["invalid"], 2)
        self.assertEqual(inventory["plaintext"], 1)
        self.assertNotIn("k9", inventory["encrypted"])
        # Undecryptable rows alert the admin (and would webhook).
        # (The tampering also flipped the terms state to
        # transition, so the admin re-consents first.)
        self.assertEqual(admin.post(
            "/consent", {"version": consent_token(admin)}
        ).status_code, 204)
        alerts = admin.get("/admin").json()["observability"]["alerts"]
        invalid = [alert for alert in alerts
                   if alert["event"] == "encryption_invalid_rows"]
        self.assertEqual(len(invalid), 1)
        self.assertEqual(invalid[0]["count"], 3)
        self.assertEqual(invalid[0]["level"], "error")
        # The terms state is transition, never "on", while such
        # rows exist.
        self.assertEqual(alice.get("/terms").json()
                         ["encryption_state"], "transition")

    def test_create_app_and_queue_settings_mismatch_refused(self):
        from dataclasses import replace as _replace
        settings, store, _ = self.build()
        spec = keyring_spec("k1")
        for overrides in (
                {"encryption_keys": spec,
                 "encryption_active_key": "k1"},
                {"provider": "disabled"},
                {"admin_emails": frozenset({"other@example.test"})},
                {"account_daily_jobs": 99}):
            bad = _replace(settings, **overrides)
            with self.assertRaises(ValueError, msg=str(overrides)):
                create_app(bad, store)
            with self.assertRaises(ValueError, msg=str(overrides)):
                Queue(store, bad)
        # An equal-but-distinct Settings object is the same
        # configuration and stays accepted.
        create_app(_replace(settings), store)
        Queue(store, _replace(settings))

    def test_byok_breach_marker_survives_worker_crash(self):
        _, store, app = self.encrypted_app(byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        report = self.report(alice)
        alice_id = alice.get("/session").json()["account_id"]
        admin.request(
            "PUT", f"/admin/members/{alice_id}/deep",
            {"enabled": True})
        admin.request("PUT", "/admin/ai", {"enabled": True})
        queued = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"}).json()
        queue = Queue(store)
        claimed = queue.claim()
        self.assertEqual(claimed[0], queued["id"])
        queue.begin_call(claimed[0], claimed[1], 10, 5, 100)
        with self.assertRaises(StopWork):
            # Actual charge beyond the reservation: breach.
            queue.record_call(claimed[0], claimed[1], 10, 5, 10 ** 9)
        # Worker crashes here: finish() never runs. The marker on
        # the job row alone must hold the cooldown.
        refused = alice.post("/jobs", {
            "kind": "deep", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(
            (refused.status_code, refused.json()["error"]),
            (429, "provider_budget_breach"))
        # Reap after lease expiry keeps the breach reason (not
        # worker_interrupted) and the cooldown window takes over.
        with store.transaction() as db:
            db.execute(update(JOBS).where(
                JOBS.c.id == queued["id"]).values(
                lease_until=epoch() - 1))
        queue.cleanup()
        with store.transaction(read_only=True) as db:
            row = db.execute(select(JOBS).where(
                JOBS.c.id == queued["id"])).mappings().one()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["reason"], "provider_budget_breach")
        refused = alice.post("/jobs", {
            "kind": "deep", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(refused.status_code, 429)
        # Operator lane is unaffected by the BYOK cooldown.
        self.assertEqual(alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4())}).status_code, 202)

    def test_cancelled_intent_creates_fresh_job_and_funding_order(self):
        _, store, app = self.encrypted_app(byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        report = self.report(alice)
        admin.request("PUT", "/admin/ai", {"enabled": True})
        intent = str(uuid4())
        first = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": intent, "funding": "byok"}).json()
        self.assertEqual(alice.request(
            "DELETE", f"/jobs/{first['id']}").status_code, 204)
        # Same intent, other funding: still a conflict, even
        # though the original job is cancelled.
        conflict = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": intent})
        self.assertEqual(
            (conflict.status_code, conflict.json()["error"]),
            (409, "intent_conflict"))
        # Same intent, same funding: a fresh job, not the
        # cancelled one handed back as if queued.
        second = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": intent, "funding": "byok"})
        self.assertEqual(second.status_code, 202, second.text)
        self.assertNotEqual(second.json()["id"], first["id"])
        self.assertEqual(second.json()["status"], "queued")
        # Funding conflict does not depend on lane open/closed:
        # with an uncertain operator charge closing that lane,
        # the operator request still gets funding_conflict (not
        # billing_unknown) and the same-lane request still
        # returns the active job.
        alice_id = alice.get("/session").json()["account_id"]
        with store.transaction() as db:
            db.execute(insert(USAGE).values(
                job_id=str(uuid4()), owner_id=alice_id, kind="summary",
                day="2026-12-20", month="2026-12", held=100, spent=0,
                uncertain=True, held_tokens=0, funding="operator"))
        conflict = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4())})
        self.assertEqual(
            (conflict.status_code, conflict.json()["error"]),
            (409, "funding_conflict"))
        again = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(again.json()["id"], second.json()["id"])

    def test_byok_reconcile_breach_starts_cooldown(self):
        _, store, app = self.encrypted_app(byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        report = self.report(alice)
        admin.request("PUT", "/admin/ai", {"enabled": True})
        alice_id = alice.get("/session").json()["account_id"]
        job_id = str(uuid4())
        with store.transaction() as db:
            db.execute(insert(JOBS).values(
                id=job_id, owner_id=alice_id, report_id=report["id"],
                session_digest="x" * 64, intent=str(uuid4()),
                kind="summary", status="failed",
                reason="billing_unknown", cancel_requested=False,
                created_at=epoch() - 60, finished_at=epoch() - 60,
                calls=1, in_flight=False, input_tokens=0,
                output_tokens=0, funding="byok"))
            db.execute(insert(USAGE).values(
                job_id=job_id, owner_id=alice_id, kind="summary",
                day="2026-12-20", month="2026-12", held=100, spent=0,
                uncertain=True, held_tokens=0, funding="byok"))
        Queue(store).reconcile_unknown(job_id, 101)
        refused = alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4()), "funding": "byok"})
        self.assertEqual(
            (refused.status_code, refused.json()["error"]),
            (429, "provider_budget_breach"))
        self.assertEqual(alice.post("/jobs", {
            "kind": "summary", "report_id": report["id"],
            "intent": str(uuid4())}).status_code, 202)


if __name__ == "__main__":
    unittest.main()


class ExportRoundTripTests(Stage4Base):
    """Inspection B P2-3: export size honesty + restore file."""

    def test_export_meta_headers_and_restore_file(self):
        from hosted.app import _export_payload
        # Oversized full export: never truncated, honestly labelled
        # unrestorable past the 12MB import ceiling.
        payload, headers = _export_payload(
            {"portfolio": None, "reports": [{"x": "y" * 12_100_000}],
             "jobs": []})
        self.assertFalse(payload["export_meta"]["restorable"])
        self.assertIn("12MB", payload["export_meta"]["warning"])
        self.assertEqual(headers["X-Export-Restorable"], "false")
        self.assertGreater(int(headers["X-Export-Bytes"]), 12_000_000)

        spec = keyring_spec("k1")
        _, store, app = self.build(
            encryption_keys=spec, encryption_active_key="k1",
            byok_enabled=True)
        admin = self.admin(app)
        alice = self.member(app, admin)
        self.report(alice)
        alice.request("PUT", "/byok", {"api_key": FAKE_BYOK})
        exported = alice.post("/account/export", {"confirm": True})
        self.assertEqual(exported.status_code, 200, exported.text)
        self.assertEqual(exported.headers["x-export-restorable"], "true")
        body = exported.json()
        self.assertTrue(body["export_meta"]["restorable"])
        # BYOK fingerprint never leaves in an export (P3).
        self.assertNotIn("fingerprint", json.dumps(body))
        self.assertTrue(body["byok"]["key_registered"])
        # Portfolio-only restore file: importable shape, no reports.
        restore = alice.post("/account/export/portfolio",
                             {"confirm": True})
        self.assertEqual(restore.status_code, 200, restore.text)
        restored = restore.json()
        self.assertTrue(restored["restore_only"])
        self.assertEqual(restored["reports"], [])
        self.assertIsNotNone(restored["portfolio"])
        self.assertTrue(restored["export_meta"]["restorable"])
        with store.transaction(read_only=True) as db:
            details = [row[0] for row in db.execute(select(
                AUDIT_LOG.c.detail).where(
                    AUDIT_LOG.c.event == "account_export"))]
        self.assertIn("portfolio_restore", details)


class OutboundPolicyTests(unittest.TestCase):
    """Inspection B P3: JWKS/webhook cannot reach internal hosts."""

    def test_private_endpoints_rejected_at_config_and_fetch(self):
        for overrides in (
                {"alert_webhook_url": "https://127.0.0.1/hook"},
                {"alert_webhook_url": "https://10.0.0.5/hook"},
                {"alert_webhook_url": "https://2130706433/hook"},
                {"oidc_enabled": True,
                 "oidc_issuer": "https://idp.example.test",
                 "oidc_audience": "equity",
                 "oidc_jwks_url": "https://169.254.169.254/jwks"}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    Settings("local", "sqlite+pysqlite://", ISSUER, KEY,
                             frozenset(), "mock",
                             **overrides).validate_gates()
        from hosted.identity import _fetch_jwks
        from hosted.observability import _https_transport
        with self.assertRaises(ValueError):
            _fetch_jwks("https://127.0.0.1/jwks")
        with self.assertRaises(ValueError):
            _https_transport("https://[::1]/hook", {"event": "alert"})
        with self.assertRaises(ValueError):
            _https_transport("http://hooks.example.test/a",
                             {"event": "alert"})
