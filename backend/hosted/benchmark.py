"""Paired synthetic quality and latency check. This command cannot select a live model."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from statistics import mean, median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy import insert, select, update

from .analysis import SyntheticProvider, deep_report, execute, summarize
from .identity import Identity, digest
from .jobs import Queue
from .market import SyntheticMarket
from .portfolio import Portfolio, basic_report
from .settings import Settings
from .store import ACCOUNTS, CONTROL, JOBS, REPORTS, USAGE, Store, epoch, new_id

FIXTURE = {"as_of": "2025-02-01", "basis": "priced", "fx": "1400",
           "positions": [
               {"symbol": "FAMALPHA", "market": "NASDAQ", "currency": "USD", "quantity": "2", "price": "10"},
               {"symbol": "FAMBETA", "market": "NYSE", "currency": "USD", "quantity": "1", "price": "25"},
           ]}


def statistics(times, usage):
    return {"p50_ms": round(median(times), 2), "p95_ms": round(quantiles(times, n=20, method="inclusive")[18], 2),
            "mean_input_tokens": round(mean(value[0] for value in usage), 1),
            "mean_output_tokens": round(mean(value[1] for value in usage), 1),
            "mean_mock_cost_micro_usd": round(mean(value[2] for value in usage), 1)}


def deep_quality(result):
    stages = result["section_status"]
    source_ids = {source["id"] for source in result["sources"]}
    citations = [claim["evidence_ids"] for stage in ("macro", "portfolio", "synthesis")
                 for claim in result[stage]["report"]["findings"]]
    return {"complete": result["complete"], "stages": {key: stages[key]["status"] for key in
            ("macro", "companies", "synthesis", "technical_analysis")},
            "verified_companies": result["research_v2"]["quality"]["verified_companies"],
            "observed_claims": len(citations), "citations_in_source_set": all(set(ids) <= source_ids for ids in citations),
            "missing_items": len(result.get("partial_reasons", []))}


def benchmark(samples):
    at = datetime.now(timezone.utc).isoformat()
    snapshot = Portfolio.model_validate(FIXTURE).freeze()
    market = SyntheticMarket()
    basic = basic_report(snapshot, market, at)
    assert basic["total_krw"] == "63000" and basic["scenario"]["status"] == "completed"
    reference, candidate, quality = {}, {}, {}
    with TemporaryDirectory(prefix="equity-model-benchmark-") as directory:
        settings = Settings("local", "sqlite+pysqlite:///" + str(Path(directory) / "bench.sqlite"),
            "urn:equity-lens:synthetic", "synthetic-comparison-" + "x" * 32, frozenset({"benchmark@example.test"}), "mock",
            account_daily_jobs=100, account_monthly_jobs=100, account_daily_micro_usd=20_000_000,
            account_monthly_micro_usd=20_000_000, global_daily_micro_usd=20_000_000,
            global_monthly_micro_usd=20_000_000)
        store = Store(settings)
        store.initialize()
        queue = Queue(store)
        identity = Identity("benchmark", "benchmark@example.test")
        with store.transaction() as db:
            sid = digest(store.start_session(db, identity, None))
            db.execute(update(ACCOUNTS).values(deep_allowed=True))
            owner = store.account(db, identity)
            db.execute(update(CONTROL).values(ai_enabled=True))
        for mode in ("summary", "deep"):
            ref_times, ref_usage, queue_times, queue_usage = [], [], [], []
            for _ in range(samples):
                report = dict(id=new_id(), owner_id=owner["id"], revision=new_id(), created_at=epoch(),
                              snapshot=snapshot, basic=basic)
                mock = SyntheticProvider(mode)
                calls = []

                def direct(role, payload, contract):
                    reply = mock.complete(role, payload, contract.model_json_schema(), 1400, 20)
                    calls.append((reply.input_tokens, reply.output_tokens, reply.micro_usd))
                    return contract.model_validate(reply.data, strict=True)

                start = perf_counter()
                direct_result = summarize(basic, direct) if mode == "summary" else deep_report(snapshot, basic, market, direct)[1]["report"]
                ref_times.append((perf_counter() - start) * 1000)
                ref_usage.append(tuple(map(sum, zip(*calls))))
                start = perf_counter()
                with store.transaction() as db:
                    db.execute(insert(REPORTS).values(**report))
                    job = queue.enqueue(db, owner, sid, {"summary": None, "deep": None, **report}, mode, new_id())
                execute(queue, *queue.claim()[:2])
                queue_times.append((perf_counter() - start) * 1000)
                with store.transaction() as db:
                    saved = db.scalar(select(REPORTS.c[mode]).where(REPORTS.c.id == report["id"]))
                    job = db.execute(select(JOBS).where(JOBS.c.id == job["id"])).mappings().one()
                    usage = db.execute(select(USAGE).where(USAGE.c.job_id == job["id"])).mappings().one()
                assert job["status"] == "completed"
                queue_usage.append((job["input_tokens"], job["output_tokens"], usage["spent"]))
                if mode == "summary":
                    assert saved["takeaways"] == direct_result["takeaways"]
                    quality[mode] = {"schema_valid": True, "matching_metrics_unit_scope_and_sources": len(saved["takeaways"])}
                else:
                    assert deep_quality(saved["report"]) == deep_quality(direct_result)
                    quality[mode] = deep_quality(saved["report"])
            reference[mode] = statistics(ref_times, ref_usage)
            candidate[mode] = statistics(queue_times, queue_usage)
        store.engine.dispose()
    return {"fixture": "FAMALPHA and FAMBETA; deterministic synthetic filing, macro and price data",
            "samples_per_mode": samples, "reference_direct": reference, "candidate_durable_queue": candidate,
            "quality_agreement": quality, "paid_calls": 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, choices=range(3, 21), default=8)
    print(json.dumps(benchmark(parser.parse_args().samples), ensure_ascii=False, indent=2))
