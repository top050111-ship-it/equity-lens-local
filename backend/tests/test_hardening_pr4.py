"""PR 4 regressions: CI, legacy removal, retention, cost guards.

Synthetic fixtures only; no network, no paid calls, no real keys.
"""
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import compare_models
import repair_saved_links
import retention
import site_worker

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
DAY = 86_400


def aged(path, days, now):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    stamp = now - days * DAY
    os.utime(path, (stamp, stamp))
    return path


class LegacyRemovalTests(TestCase):
    def test_streamlit_legacy_is_gone_and_not_shipped(self):
        self.assertFalse((ROOT / "app_web_legacy.py").exists())
        self.assertFalse((ROOT / "requirements-legacy.txt").exists())
        dockerignore = (REPO / "deployment/hosted/Dockerfile.dockerignore").read_text()
        self.assertIn("backend/app_web_legacy.py", dockerignore)
        for requirements in ROOT.glob("requirements*.txt"):
            self.assertNotIn("streamlit", requirements.read_text().lower(),
                             requirements.name)


class CiWorkflowTests(TestCase):
    def test_ci_covers_backend_hosted_frontend_and_builds(self):
        workflow = (REPO / ".github/workflows/ci.yml").read_text()
        for needle in ("pull_request:", "unittest discover -s tests",
                       "unittest discover -s hosted/tests",
                       "pnpm run typecheck", "tsconfig.hosted.json",
                       "test:contracts", "hosted-contracts.mjs",
                       "deployment/sites/tests.mjs",
                       "pnpm run build", "build:public", "build:hosted",
                       "dist-hosted/hosted.html",
                       "contents: read"):
            self.assertIn(needle, workflow)
        triage = (REPO / "docs/dependabot-triage.md").read_text()
        for needle in ("#29", "#28", "#18"):
            self.assertIn(needle, triage)


class RetentionTests(TestCase):
    def test_prune_caps_reports_diagnostics_and_caches(self):
        now = time.time()
        with TemporaryDirectory() as directory:
            data = Path(directory)
            for index in range(5):  # report pairs, newest = index 4
                aged(data / "reports" / f"r{index}.json", 5 - index, now)
                aged(data / "reports" / f"r{index}.md", 5 - index, now)
            for index in range(4):
                aged(data / "diagnostics" / f"calls{index}.jsonl", 4 - index, now)
            aged(data / "price_history_cache" / "old.json", 60, now)
            aged(data / "price_history_cache" / "new.json", 0, now)
            aged(data / "public_cache" / "old.json", 60, now)
            aged(data / "public_cache" / "new.json", 0, now)
            # Protected files must never be pruned.
            aged(data / "research_previous.json", 900, now)
            aged(data / "latest_report.md", 900, now)
            aged(data / "last_nonempty_portfolio.json", 900, now)
            settings = {"reports": 2, "report_days": 0, "diagnostics": 2,
                        "diagnostic_days": 0, "cache_days": 30, "cache_files": 0}
            removed = retention.prune_data_dir(data, settings=settings, now_epoch=now)
            self.assertEqual(len(removed["reports"]), 6)  # 3 pairs
            self.assertTrue((data / "reports/r4.json").exists())
            self.assertTrue((data / "reports/r4.md").exists())
            self.assertFalse((data / "reports/r0.json").exists())
            self.assertEqual(len(removed["diagnostics"]), 2)
            self.assertFalse((data / "price_history_cache/old.json").exists())
            self.assertTrue((data / "price_history_cache/new.json").exists())
            self.assertFalse((data / "public_cache/old.json").exists())
            for kept in ("research_previous.json", "latest_report.md",
                         "last_nonempty_portfolio.json"):
                self.assertTrue((data / kept).exists(), kept)

    def test_prune_never_deletes_the_newest_and_dry_run_deletes_nothing(self):
        now = time.time()
        with TemporaryDirectory() as directory:
            data = Path(directory)
            aged(data / "reports/only.json", 900, now)
            aged(data / "reports/only.md", 900, now)
            settings = {"reports": 1, "report_days": 1, "diagnostics": 1,
                        "diagnostic_days": 1, "cache_days": 1, "cache_files": 1}
            removed = retention.prune_data_dir(data, settings=settings,
                                               now_epoch=now, dry_run=True)
            self.assertEqual(removed["reports"], [])
            retention.prune_data_dir(data, settings=settings, now_epoch=now)
            self.assertTrue((data / "reports/only.json").exists())

    def test_strip_diagnostics_removes_unverified_material_only(self):
        report = {
            "complete": False, "partial_reasons": ["수집 부분"],
            "diagnostics": {"model_calls": [{"model": "fixture"}]},
            "research_v2": {"companies": [{
                "symbol": "FIX", "status": "ok",
                "diagnostic_draft": {"verified": False, "report": {"x": 1}},
                "insights": [{"claim": "검증된 주장"}]}]},
            "synthesis": {"diagnostic_draft": {"verified": False}},
        }
        stripped = retention.strip_diagnostics(report)
        self.assertNotIn("diagnostics", stripped)
        self.assertNotIn("diagnostic_draft", json.dumps(stripped))
        self.assertEqual(stripped["partial_reasons"], ["수집 부분"])
        self.assertEqual(
            stripped["research_v2"]["companies"][0]["insights"][0]["claim"],
            "검증된 주장")
        self.assertIn("diagnostics", report)  # original untouched

    def test_prune_reaches_nested_diagnostics_and_trims_append_log(self):
        now = time.time()
        with TemporaryDirectory() as directory:
            data = Path(directory)
            # Nested diagnostic directories are pruned by the same
            # count cap as the top level, newest kept across the tree.
            for index in range(4):
                aged(data / "diagnostics" / "worker" / f"calls{index}.jsonl",
                     4 - index, now)
            # A single append-only log is size-trimmed to its newest
            # whole lines instead of growing without bound.
            append_log = data / "diagnostics" / "worker_model_calls.jsonl"
            lines = [json.dumps({"seq": index, "pad": "x" * 40})
                     for index in range(100)]
            append_log.write_text("\n".join(lines) + "\n")
            stamp = now  # newest file: count/age caps keep it
            os.utime(append_log, (stamp, stamp))
            settings = {"reports": 0, "report_days": 0, "diagnostics": 2,
                        "diagnostic_days": 0, "cache_days": 0,
                        "cache_files": 0, "diagnostic_max_bytes": 1000}
            removed = retention.prune_data_dir(data, settings=settings,
                                               now_epoch=now)
            self.assertEqual(len(removed["diagnostics"]), 3)
            self.assertFalse(
                (data / "diagnostics/worker/calls0.jsonl").exists())
            self.assertIn(append_log, removed["diagnostics_trimmed"])
            kept = append_log.read_text().splitlines()
            self.assertLessEqual(append_log.stat().st_size, 1000)
            self.assertEqual(json.loads(kept[-1])["seq"], 99)
            self.assertTrue(all(json.loads(line) for line in kept))
            # Dry run reports the trim without touching the file.
            append_log.write_text("\n".join(lines) + "\n")
            os.utime(append_log, (stamp, stamp))
            removed = retention.prune_data_dir(data, settings=settings,
                                               now_epoch=now, dry_run=True)
            self.assertIn(append_log, removed["diagnostics_trimmed"])
            self.assertGreater(append_log.stat().st_size, 1000)

    def test_strip_diagnostics_removes_nested_diagnostics_blocks(self):
        report = {"research_v2": {"companies": [{
            "symbol": "FIX",
            "diagnostics": {"model_calls": [{"model": "fixture"}]},
            "insights": [{"claim": "검증된 주장",
                          "diagnostics": {"raw": "미검증"}}]}]},
            "synthesis": {"diagnostics": {"model_calls": []}}}
        stripped = retention.strip_diagnostics(report)
        self.assertNotIn("diagnostics", json.dumps(stripped))
        self.assertEqual(
            stripped["research_v2"]["companies"][0]["insights"][0]["claim"],
            "검증된 주장")

    def test_export_cli_excludes_diagnostics_by_default(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "report.json"
            source.write_text(json.dumps(
                {"complete": True, "diagnostics": {"model_calls": []}}))
            out = Path(directory) / "share.json"
            self.assertEqual(retention.main(
                ["export-report", str(source), str(out)]), 0)
            self.assertNotIn("diagnostics", json.loads(out.read_text()))
            self.assertEqual(retention.main(
                ["export-report", str(source), str(out),
                 "--include-diagnostics"]), 0)
            self.assertIn("diagnostics", json.loads(out.read_text()))


class CostGuardTests(TestCase):
    def test_compare_default_excludes_paid_backend(self):
        self.assertEqual(compare_models.resolve_providers(), ["ollama"])
        self.assertEqual(compare_models.resolve_providers(only="ollama"), ["ollama"])
        with self.assertRaises(ValueError):
            compare_models.resolve_providers(include_openai=True)
        with self.assertRaises(ValueError):
            compare_models.resolve_providers(only="openai")
        self.assertEqual(
            compare_models.resolve_providers(include_openai=True, confirm_paid=True),
            ["ollama", "openai"])
        self.assertEqual(
            compare_models.resolve_providers(only="openai", confirm_paid=True),
            ["openai"])

    def test_paid_call_cap_is_the_smaller_of_cli_and_env(self):
        cap = compare_models.effective_paid_call_cap
        self.assertEqual(cap(60, {}), 60)
        self.assertEqual(cap(60, {"EQUITY_BUDGET_MAX_CALLS": ""}), 60)
        # A smaller env cap wins; a larger one must not raise the CLI cap.
        self.assertEqual(cap(60, {"EQUITY_BUDGET_MAX_CALLS": "10"}), 10)
        self.assertEqual(cap(10, {"EQUITY_BUDGET_MAX_CALLS": "60"}), 10)
        for raw in ("0", "-5", "many"):
            with self.assertRaises(ValueError):
                cap(60, {"EQUITY_BUDGET_MAX_CALLS": raw})

    def test_repair_backend_never_comes_from_report_metadata(self):
        # Even with a paid-looking environment absent, the default is
        # local; a paid backend needs explicit confirmation.
        self.assertEqual(repair_saved_links.resolve_backend(environ={}),
                         ("ollama", "qwen3:4b"))
        with self.assertRaises(ValueError):
            repair_saved_links.resolve_backend(
                environ={"LLM_BACKEND": "codex", "LLM_MODEL": "fixture"})
        self.assertEqual(
            repair_saved_links.resolve_backend(
                environ={"LLM_BACKEND": "codex", "LLM_MODEL": "fixture"},
                confirm_paid=True),
            ("codex", "fixture"))
        self.assertEqual(
            repair_saved_links.resolve_backend(
                cli_backend="ollama", cli_model="qwen3:4b",
                environ={"LLM_BACKEND": "openai"}),
            ("ollama", "qwen3:4b"))


class SiteWorkerScheduleTests(TestCase):
    def test_restart_waits_for_the_persisted_interval(self):
        with TemporaryDirectory() as directory:
            output = Path(directory)
            # Never ran: first periodic run is one interval out, not now.
            due = site_worker.initial_next_report(
                output, 3600, now_epoch=1_000_000, monotonic=500.0)
            self.assertEqual(due, 500.0 + 3600)
            # Ran 10 minutes ago: restart waits the remaining 50.
            site_worker.record_report_start(output, 1_000_000 - 600)
            due = site_worker.initial_next_report(
                output, 3600, now_epoch=1_000_000, monotonic=500.0)
            self.assertEqual(due, 500.0 + 3000)
            # Long downtime: a short grace period, not an instant run.
            site_worker.record_report_start(output, 1_000_000 - 100_000)
            due = site_worker.initial_next_report(
                output, 3600, now_epoch=1_000_000, monotonic=500.0)
            self.assertEqual(due, 500.0 + 60)
            self.assertEqual(site_worker.load_last_report_at(output),
                             float(1_000_000 - 100_000))
            # A future timestamp (clock skew / restored state) is
            # clamped to one interval, not honoured in full.
            site_worker.record_report_start(output, 1_000_000 + 100_000)
            due = site_worker.initial_next_report(
                output, 3600, now_epoch=1_000_000, monotonic=500.0)
            self.assertEqual(due, 500.0 + 3600)

    def test_corrupt_state_is_treated_as_never_ran(self):
        with TemporaryDirectory() as directory:
            output = Path(directory)
            (output / site_worker.STATE_NAME).write_text("not json")
            self.assertIsNone(site_worker.load_last_report_at(output))
