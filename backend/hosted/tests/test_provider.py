"""Stage 2 real summary provider, exercised with synthetic transports.

No live provider call and no real key anywhere in this file: the
transport is a fake that echoes the metrics it was sent, and the
key is a synthetic string. Live-call behaviour stays unverified.
"""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
import unittest

from sqlalchemy import select, update

from hosted.analysis import Summary, SummaryIncomplete, execute, summarize
from hosted.app import create_app
from hosted.jobs import JOBS, USAGE, Queue, StopWork
from hosted.provider import BillingUncertain, OpenAIProvider
from hosted.settings import POLICIES, Settings
from hosted.store import CONTROL, Store
from hosted.terms import TERMS_VERSION, consent_version

from .test_hosted import ISSUER, KEY, SYNTH, Visitor

FAKE_KEY = "synthetic-operator-key-not-real"
BASE = {"position_count": 2, "top_weight_pct": 55.56,
        "top_symbol": "FAMBETA", "top_three_weight_pct": 100.0,
        "as_of": "2025-02-01T00:00:00+00:00"}
METRICS = {"metrics": [
    {"metric": "position_count", "value": 2, "unit": "positions",
     "as_of": "2025-02-01", "symbol": None, "source_id": "entered-portfolio"},
    {"metric": "top_weight_pct", "value": 55.56, "unit": "percent",
     "as_of": "2025-02-01", "symbol": "FAMBETA",
     "source_id": "entered-portfolio"},
    {"metric": "top_three_weight_pct", "value": 100.0, "unit": "percent",
     "as_of": "2025-02-01", "symbol": None, "source_id": "entered-portfolio"},
]}


def settings(**overrides):
    values = dict(provider="openai", provider_model="gpt-5.4-mini",
                  provider_api_key=FAKE_KEY)
    values.update(overrides)
    return Settings("local", "sqlite+pysqlite://", ISSUER, KEY,
                    frozenset({"owner@example.test"}), **values)


class WordEncoder:
    """Deterministic stand-in for the o200k_base tokenizer."""

    def encode(self, text):
        return text.split()


def echo_transport(calls, *, usage=None, mutate=None, status=200,
                   response_status="completed", model="gpt-5.4-mini",
                   tier="default"):
    def transport(url, headers, payload, seconds):
        calls.append((url, headers, payload, seconds))
        metrics = json.loads(payload["input"])["metrics"]
        if mutate:
            metrics = mutate([dict(row) for row in metrics])
        return status, {
            "status": response_status, "model": model,
            "service_tier": tier,
            "usage": usage if usage is not None else {
                "input_tokens": 300, "output_tokens": 80,
                "input_tokens_details": {"cached_tokens": 0}},
            "output": [{"type": "message", "content": [
                {"type": "output_text",
                 "text": json.dumps({"takeaways": metrics})}]}],
        }
    return transport


def provider(calls, transport=None, **overrides):
    return OpenAIProvider(settings(**overrides),
                          transport=transport or echo_transport(calls),
                          encoder=WordEncoder())


class ProviderUnitTests(unittest.TestCase):
    def test_request_shape_and_actual_usage_settlement(self):
        calls = []
        usage = {"input_tokens": 1000, "output_tokens": 100,
                 "input_tokens_details": {"cached_tokens": 400}}
        reply = provider(calls, echo_transport(calls, usage=usage)).complete(
            "summary", METRICS, Summary.model_json_schema(), 512, 20)
        url, headers, payload, _ = calls[0]
        self.assertEqual(url, "https://api.openai.com/v1/responses")
        self.assertEqual(headers, {"Authorization": "Bearer " + FAKE_KEY})
        self.assertFalse(payload["store"])
        self.assertEqual(payload["max_output_tokens"], 512)
        self.assertEqual(payload["model"], "gpt-5.4-mini")
        self.assertTrue(payload["text"]["format"]["strict"])
        # Minimum transmission: metrics only, no quantity/value/email.
        for private in ("quantity", "value_krw", "example.test", "account"):
            self.assertNotIn(private, payload["input"])
        self.assertEqual((reply.input_tokens, reply.output_tokens), (1000, 100))
        # 600 uncached x $0.75 + 400 cached x $0.075 + 100 x $4.50
        # per 1M tokens = 930 micro-USD.
        self.assertEqual(reply.micro_usd, 930)
        self.assertEqual(len(reply.data["takeaways"]), 3)

    def test_tokenizer_ceiling_refuses_before_any_request(self):
        calls = []

        class HugeEncoder:
            def encode(self, text):
                return [0] * 3000

        adapter = OpenAIProvider(settings(),
                                 transport=echo_transport(calls),
                                 encoder=HugeEncoder())
        with self.assertRaises(StopWork) as refused:
            adapter.quote("summary", METRICS, Summary.model_json_schema(), 512)
        self.assertEqual(refused.exception.args, ("input_limit",))
        with self.assertRaises(StopWork) as refused:
            adapter.complete("summary", METRICS,
                             Summary.model_json_schema(), 512, 20)
        self.assertEqual(refused.exception.args, ("input_limit",))
        self.assertEqual(calls, [])
        # The adapter itself enforces the 512 policy ceiling: a
        # direct caller cannot price or send a larger output.
        for limit in (513, 100_000, 0, -1, True, "512"):
            with self.assertRaises(StopWork) as refused:
                provider(calls).quote(
                    "summary", METRICS, Summary.model_json_schema(), limit)
            self.assertEqual(refused.exception.args, ("output_limit",))
            with self.assertRaises(StopWork) as refused:
                provider(calls).complete(
                    "summary", METRICS, Summary.model_json_schema(),
                    limit, 20)
            self.assertEqual(refused.exception.args, ("output_limit",))
        self.assertEqual(calls, [])
        # No tokenizer, no call, with its own label.
        no_tokenizer = OpenAIProvider(settings(),
                                      transport=echo_transport(calls))
        with patch.dict(sys.modules, {"tiktoken": None}):
            with self.assertRaises(StopWork) as refused:
                no_tokenizer.quote(
                    "summary", METRICS, Summary.model_json_schema(), 512)
        self.assertEqual(refused.exception.args, ("tokenizer_unavailable",))
        self.assertEqual(calls, [])
        # Quote stays inside the policy ceiling and reservation.
        ceiling, maximum = provider([]).quote(
            "summary", METRICS, Summary.model_json_schema(), 512)
        self.assertLessEqual(ceiling, POLICIES["summary"].input_tokens)
        self.assertLessEqual(maximum, POLICIES["summary"].maximum_micro_usd)

    def test_deep_roles_connected_and_unknown_role_refused(self):
        # Stage 3: issuer/macro/synthesis/review roles reach the
        # adapter with role instructions and per-role output caps;
        # unknown roles are refused before any request.
        calls = []

        def deep_transport(url, headers, payload, seconds):
            calls.append((url, headers, payload, seconds))
            return 200, {
                "status": "completed", "model": "gpt-5.4-mini",
                "service_tier": "default",
                "usage": {"input_tokens": 1000, "output_tokens": 200,
                          "input_tokens_details": {"cached_tokens": 0}},
                "output": [{"type": "message", "content": [
                    {"type": "output_text",
                     "text": json.dumps({"insights": []})}]}],
            }

        from deep_research import ResearchDraft
        reply = provider(calls, deep_transport).complete(
            "issuer", {"positions": [], "sources": []},
            ResearchDraft.model_json_schema(), 1800, 20)
        self.assertEqual(reply.data, {"insights": []})
        payload = calls[0][2]
        self.assertEqual(payload["max_output_tokens"], 1800)
        self.assertEqual(payload["text"]["format"]["name"], "issuer")
        self.assertIn("한국어", payload["instructions"])
        self.assertIn("비중이나 금액을 추정", payload["instructions"])
        self.assertFalse(payload["store"])
        # Per-role output ceiling is enforced by the adapter itself.
        with self.assertRaises(StopWork) as refused:
            provider(calls, deep_transport).complete(
                "issuer", {"positions": [], "sources": []},
                ResearchDraft.model_json_schema(), 1801, 20)
        self.assertEqual(refused.exception.args, ("output_limit",))
        # Unknown role: refused, no request, distinct label.
        with self.assertRaises(StopWork) as refused:
            provider(calls, deep_transport).complete(
                "trading", METRICS, Summary.model_json_schema(), 512, 20)
        self.assertEqual(refused.exception.args, ("unsupported_role",))
        self.assertEqual(len(calls), 1)
        # A summary-only adapter still fails deep distinctly via
        # execute(), not as a collapsed analysis_interrupted.
        finished = []

        class FakeQueue:
            def payload(self, job_id, lease):
                return "deep", {"positions": []}, {}

            def finish(self, job_id, lease, status, payload=None,
                       reason=None):
                finished.append((status, reason))

        class SummaryOnly:
            summary_only = True

        execute(FakeQueue(), "job", "lease",
                provider_factory=lambda mode: SummaryOnly())
        self.assertEqual(finished, [("failed", "summary_only_provider")])

    def test_unknowable_charges_stay_uncertain(self):
        cases = [
            echo_transport([], usage={}),
            echo_transport([], usage={"input_tokens": "300",
                                      "output_tokens": 80}),
            echo_transport([], status=500),
            echo_transport([], model="some-other-model"),
            echo_transport([], tier="priority"),
            echo_transport([], usage={
                "input_tokens": 300, "output_tokens": 80,
                "input_tokens_details": {"cached_tokens": 0,
                                         "cache_write_tokens": 10}}),
        ]
        for transport in cases:
            with self.assertRaises(BillingUncertain):
                provider([], transport).complete(
                    "summary", METRICS, Summary.model_json_schema(), 512, 20)

        def timeout(url, headers, payload, seconds):
            raise BillingUncertain("provider_transport_error")

        with self.assertRaises(BillingUncertain):
            provider([], timeout).complete(
                "summary", METRICS, Summary.model_json_schema(), 512, 20)

    def test_unusable_output_still_settles_actual_usage(self):
        for response_status in ("incomplete", "failed"):
            reply = provider([], echo_transport(
                [], response_status=response_status)).complete(
                "summary", METRICS, Summary.model_json_schema(), 512, 20)
            self.assertEqual(reply.data, {})
            self.assertEqual((reply.input_tokens, reply.output_tokens),
                             (300, 80))
            self.assertGreater(reply.micro_usd, 0)

    def test_regional_endpoint_prices_the_uplift(self):
        usage = {"input_tokens": 1000, "output_tokens": 100,
                 "input_tokens_details": {"cached_tokens": 0}}
        reply = provider([], echo_transport([], usage=usage),
                         provider_base_url="https://kr.api.openai.com",
                         ).complete("summary", METRICS,
                                    Summary.model_json_schema(), 512, 20)
        # (1000 x 0.75 + 100 x 4.50) x 1.10 = 1320 micro-USD.
        self.assertEqual(reply.micro_usd, 1320)

    def test_summary_numeric_contract_and_banned_phrase_filter(self):
        def call_with(rows):
            return lambda role, body, contract: Summary(takeaways=rows)

        good = [dict(row) for row in METRICS["metrics"]]
        result = summarize(BASE, call_with(good))
        self.assertEqual(result["takeaways"][0]["value"], 2)
        mutations = [
            [{**good[0], "value": 99}, *good[1:]],          # wrong value
            [good[0], good[0]],                             # duplicate
            [{**good[0], "unit": "percent"}, *good[1:]],    # wrong unit
            [{**good[0], "as_of": "2025-01-01"}, *good[1:]],
            [{**good[1], "symbol": "FAMALPHA"}, good[0]],   # wrong symbol
            [{**good[1], "symbol": "지금 매수해야 한다"}, good[0]],
        ]
        for rows in mutations:
            with self.assertRaises(ValueError):
                summarize(BASE, call_with(rows))
        # A proper subset of verified metrics must not pass as a
        # completed summary: verification fails and the missing
        # metric names are carried for the job reason.
        for rows, missing in ((good[:2], ("top_three_weight_pct",)),
                              (good[:1], ("top_weight_pct",
                                          "top_three_weight_pct")),
                              ([good[1]], ("position_count",
                                           "top_three_weight_pct"))):
            with self.assertRaises(SummaryIncomplete) as refused:
                summarize(BASE, call_with([dict(row) for row in rows]))
            self.assertEqual(refused.exception.missing, missing)
            self.assertEqual(
                str(refused.exception),
                "summary_incomplete:" + ",".join(missing))
        # Even a canonical symbol carrying a recommendation is refused
        # by the deterministic filter on the summary path.
        banned_base = {**BASE, "top_symbol": "지금 전량 매수해야 한다"}
        rows = [dict(row) for row in good]
        rows[1]["symbol"] = banned_base["top_symbol"]
        with self.assertRaises(ValueError):
            summarize(banned_base, call_with(rows))

    def test_settings_double_gate_configuration(self):
        env = {
            "EQUITY_HOSTED_ENV": "production",
            "EQUITY_HOSTED_DATABASE_URL":
                "postgresql+psycopg://localhost/equity?sslmode=verify-full",
            "EQUITY_SITES_BRIDGE_SECRET": KEY,
            "EQUITY_SITES_ISSUER": "https://synthetic.example.test",
            "EQUITY_HOSTED_PROVIDER": "openai",
            "EQUITY_HOSTED_PROVIDER_MODEL": "gpt-5.4-mini",
        }
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("EQUITY_HOSTED_PROVIDER_API_KEY", None)
            with self.assertRaisesRegex(ValueError, "not fully configured"):
                Settings.from_env()
            with patch.dict(os.environ,
                            {"EQUITY_HOSTED_PROVIDER_API_KEY": FAKE_KEY}):
                configured = Settings.from_env()
                self.assertTrue(configured.provider_configured)
                self.assertNotIn(FAKE_KEY, repr(configured))
            with patch.dict(os.environ, {
                    "EQUITY_HOSTED_PROVIDER_API_KEY": FAKE_KEY,
                    "EQUITY_HOSTED_PROVIDER_BASE_URL":
                        "https://unrelated.example.test"}):
                with self.assertRaisesRegex(ValueError, "not fully configured"):
                    Settings.from_env()
            # A stray key with the provider disabled is dropped.
            with patch.dict(os.environ, {
                    "EQUITY_HOSTED_PROVIDER": "disabled",
                    "EQUITY_HOSTED_PROVIDER_API_KEY": FAKE_KEY}):
                disabled = Settings.from_env()
                self.assertFalse(disabled.provider_configured)
                self.assertEqual(disabled.provider_api_key, "")
            with patch.dict(os.environ, {
                    "EQUITY_HOSTED_ENV": "local",
                    "EQUITY_SITES_ISSUER": ISSUER,
                    "EQUITY_HOSTED_PROVIDER_API_KEY": FAKE_KEY}):
                with self.assertRaisesRegex(ValueError, "synthetic mode"):
                    Settings.from_env()


class ProviderIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        url = "sqlite+pysqlite:///" + str(Path(temp.name) / "hosted.sqlite")
        self.settings = replace(settings(), database_url=url)
        self.store = Store(self.settings)
        self.addCleanup(self.store.engine.dispose)
        self.store.initialize()
        self.queue = Queue(self.store)
        self.app = create_app(self.settings, self.store)
        self.admin = Visitor(self.app, "owner")
        self.assertEqual(self.admin.post(
            "/session", {"consent_version": consent_version("off")}).status_code, 204)

    def member(self, name):
        invite = self.admin.post(
            "/admin/invites", {"email": name + "@example.test"}).json()
        member = Visitor(self.app, name)
        self.assertEqual(member.post("/session", {
            "code": invite["code"],
            "consent_version": consent_version("off")}).status_code, 204)
        saved = member.request("PUT", "/portfolio",
                               {"expected_revision": None, "data": SYNTH})
        report = member.post("/reports",
                             {"revision": saved.json()["revision"]})
        self.assertEqual(report.status_code, 201, report.text)
        return member, report.json()

    def enqueue(self, member, report, kind="summary"):
        return member.post("/jobs", {"kind": kind, "report_id": report["id"],
                                     "intent": str(uuid4())})

    def enable(self):
        self.assertEqual(self.admin.request(
            "PUT", "/admin/ai", {"enabled": True}).status_code, 204)

    def run_next(self, transport):
        claimed = self.queue.claim()
        self.assertIsNotNone(claimed)
        execute(self.queue, *claimed[:2],
                provider_factory=lambda mode: OpenAIProvider(
                    self.settings, transport=transport,
                    encoder=WordEncoder()))
        return claimed[0]

    def usage_row(self, job_id):
        with self.store.transaction() as db:
            return dict(db.execute(select(USAGE).where(
                USAGE.c.job_id == job_id)).mappings().one())

    def test_double_gate_summary_settlement_and_deep_gate_refusal(self):
        alice, report = self.member("alice")
        # Configured provider, owner switch off: AI stays off.
        state = self.admin.get("/admin").json()
        self.assertTrue(state["provider_configured"])
        self.assertEqual(state["provider_model"], "gpt-5.4-mini")
        self.assertFalse(state["ai_enabled"])
        self.assertEqual(self.enqueue(alice, report).status_code, 403)
        self.enable()
        # Deep is refused on the real provider while the operator
        # deep gate is off, even with the account permission.
        alice_id = alice.get("/session").json()["account_id"]
        self.admin.request("PUT", f"/admin/members/{alice_id}/deep",
                           {"enabled": True})
        self.assertEqual(self.enqueue(alice, report, "deep").status_code, 403)
        job = self.enqueue(alice, report)
        self.assertEqual(job.status_code, 202, job.text)
        calls = []
        job_id = self.run_next(echo_transport(calls))
        self.assertEqual(len(calls), 1)
        detail = alice.get(f"/jobs/{job_id}").json()
        self.assertEqual(detail["status"], "completed", detail)
        self.assertEqual((detail["input_tokens"], detail["output_tokens"]),
                         (300, 80))
        usage = self.usage_row(job_id)
        # 300 x $0.75 + 80 x $4.50 per 1M = 585 micro-USD, held freed.
        self.assertEqual((usage["spent"], usage["held"], usage["uncertain"]),
                         (585, 0, False))
        summary = alice.get(f"/reports/{report['id']}").json()["summary"]
        self.assertEqual(summary["takeaways"][0]["value"], 2)

    def test_wrong_numbers_fail_verification_but_settle(self):
        alice, report = self.member("alice")
        self.enable()
        self.assertEqual(self.enqueue(alice, report).status_code, 202)
        job_id = self.run_next(echo_transport(
            [], mutate=lambda rows: [{**rows[0], "value": 99}, *rows[1:]]))
        detail = alice.get(f"/jobs/{job_id}").json()
        self.assertEqual(detail["reason"], "verification_failed")
        self.assertIsNone(
            alice.get(f"/reports/{report['id']}").json()["summary"])
        usage = self.usage_row(job_id)
        self.assertEqual((usage["spent"], usage["uncertain"]), (585, False))
        # Dropping a metric: no partial summary is saved as
        # completed, the missing metric is recorded in the job
        # reason, and the real usage still settles.
        self.assertEqual(self.enqueue(alice, report).status_code, 202)
        job_id = self.run_next(echo_transport(
            [], mutate=lambda rows: rows[:2]))
        detail = alice.get(f"/jobs/{job_id}").json()
        self.assertEqual(detail["status"], "failed", detail)
        self.assertEqual(detail["reason"],
                         "summary_incomplete:top_three_weight_pct")
        self.assertIsNone(
            alice.get(f"/reports/{report['id']}").json()["summary"])
        usage = self.usage_row(job_id)
        self.assertEqual((usage["spent"], usage["uncertain"]), (585, False))
        # Input-ceiling and tokenizer refusals keep distinct job
        # reasons and never reach the transport or the ledger.
        class HugeEncoder:
            def encode(self, text):
                return [0] * 3000

        for encoder, reason in ((HugeEncoder(), "input_limit"),
                                (None, "tokenizer_unavailable")):
            self.assertEqual(self.enqueue(alice, report).status_code, 202)
            claimed = self.queue.claim()
            self.assertIsNotNone(claimed)
            calls = []
            factory = lambda mode, encoder=encoder, calls=calls: \
                OpenAIProvider(self.settings,
                               transport=echo_transport(calls),
                               encoder=encoder)
            if encoder is None:
                with patch.dict(sys.modules, {"tiktoken": None}):
                    execute(self.queue, *claimed[:2],
                            provider_factory=factory)
            else:
                execute(self.queue, *claimed[:2], provider_factory=factory)
            detail = alice.get(f"/jobs/{claimed[0]}").json()
            self.assertEqual(detail["status"], "failed", detail)
            self.assertEqual(detail["reason"], reason)
            self.assertEqual(calls, [])
            with self.store.transaction() as db:
                self.assertIsNone(db.execute(select(USAGE).where(
                    USAGE.c.job_id == claimed[0])).mappings().one_or_none())

    def test_uncertain_charge_blocks_replay_until_manual_settlement(self):
        alice, report = self.member("alice")
        self.enable()

        def fresh_report():
            current = alice.get("/portfolio").json()
            saved = alice.request("PUT", "/portfolio", {
                "expected_revision": current["revision"], "data": SYNTH})
            created = alice.post(
                "/reports", {"revision": saved.json()["revision"]})
            self.assertEqual(created.status_code, 201, created.text)
            return created.json()

        # A second job queued before the uncertain charge lands.
        report_b = fresh_report()
        self.assertEqual(self.enqueue(alice, report).status_code, 202)
        self.assertEqual(self.enqueue(alice, report_b).status_code, 202)

        def timeout(url, headers, payload, seconds):
            raise BillingUncertain("provider_transport_error")

        job_id = self.run_next(timeout)
        detail = alice.get(f"/jobs/{job_id}").json()
        self.assertEqual(detail["reason"], "billing_unknown")
        usage = self.usage_row(job_id)
        self.assertTrue(usage["uncertain"])
        self.assertEqual(usage["held"], POLICIES["summary"].maximum_micro_usd)
        # Account-wide hold: the already-queued job is not claimed,
        # and a brand-new report cannot bypass the block.
        self.assertIsNone(self.queue.claim())
        report_c = fresh_report()
        refused = self.enqueue(alice, report_c)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["error"], "billing_unknown")
        self.assertEqual(self.enqueue(alice, report).status_code, 409)
        # Manual settlement reopens the account: new work enqueues
        # and the held queued job can claim again.
        self.queue.reconcile_unknown(job_id, 123)
        usage = self.usage_row(job_id)
        self.assertEqual((usage["spent"], usage["held"], usage["uncertain"]),
                         (123, 0, False))
        self.assertEqual(self.enqueue(alice, report_c).status_code, 202)
        self.assertIsNotNone(self.queue.claim())

    def test_budget_breach_disables_ai_and_cancels_queued_work(self):
        alice, report_a = self.member("alice")
        bob, report_b = self.member("bob")
        self.enable()
        self.assertEqual(self.enqueue(alice, report_a).status_code, 202)
        claimed = self.queue.claim()
        self.assertIsNotNone(claimed)
        queued_b = self.enqueue(bob, report_b).json()
        # Usage beyond the reservation: 3000 in + 512 out prices to
        # 4554 micro-USD, over the 4500 hold.
        usage = {"input_tokens": 3000, "output_tokens": 512,
                 "input_tokens_details": {"cached_tokens": 0}}
        execute(self.queue, *claimed[:2],
                provider_factory=lambda mode: OpenAIProvider(
                    self.settings,
                    transport=echo_transport([], usage=usage),
                    encoder=WordEncoder()))
        job_id = claimed[0]
        detail = alice.get(f"/jobs/{job_id}")
        self.assertEqual(detail.json().get("status"), "failed", detail.text)
        with self.store.transaction() as db:
            self.assertFalse(db.scalar(select(CONTROL.c.ai_enabled)))
            other = db.execute(select(JOBS).where(
                JOBS.c.id == queued_b["id"])).mappings().one()
            self.assertEqual(other["status"], "cancelled")
            self.assertEqual(other["reason"], "provider_budget_breach")
        # New AI work is refused until the owner re-enables it.
        self.assertEqual(self.enqueue(bob, report_b).status_code, 403)

    def test_global_cap_and_owner_switch_stop_in_progress_work(self):
        alice, report_a = self.member("alice")
        bob, report_b = self.member("bob")
        self.enable()
        cap = POLICIES["summary"].maximum_micro_usd
        self.assertEqual(self.admin.request("PUT", "/admin/global-caps", {
            "day_micro_usd": cap, "month_micro_usd": None}).status_code, 204)
        self.assertEqual(self.enqueue(alice, report_a).status_code, 202)
        # The queued summary reserves the whole global day cap.
        refused = self.enqueue(bob, report_b)
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(refused.json()["error"], "quota_exhausted")
        # Owner switch off while the job is claimed: it cancels and
        # the provider is never called.
        claimed = self.queue.claim()
        self.assertIsNotNone(claimed)
        self.assertEqual(self.admin.request(
            "PUT", "/admin/ai", {"enabled": False}).status_code, 204)
        calls = []
        execute(self.queue, *claimed[:2],
                provider_factory=lambda mode: OpenAIProvider(
                    self.settings, transport=echo_transport(calls),
                    encoder=WordEncoder()))
        self.assertEqual(calls, [])
        detail = alice.get(f"/jobs/{claimed[0]}").json()
        self.assertEqual(detail["status"], "cancelled")
        self.assertIsNone(
            alice.get(f"/reports/{report_a['id']}").json()["summary"])

    def test_unconfigured_provider_cannot_be_switched_on(self):
        self.settings = replace(self.settings, provider_api_key="")
        self.store.settings = self.settings
        self.queue.settings = self.settings
        app = create_app(self.settings, self.store)
        admin = Visitor(app, "owner")
        self.assertEqual(admin.post(
            "/session", {"consent_version": consent_version("off")}).status_code, 204)
        refused = admin.request("PUT", "/admin/ai", {"enabled": True})
        self.assertEqual(refused.status_code, 403)
        state = admin.get("/admin").json()
        self.assertFalse(state["provider_configured"])
        self.assertFalse(state["ai_enabled"])


if __name__ == "__main__":
    unittest.main()
