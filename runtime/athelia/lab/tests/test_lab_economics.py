"""Automated tests for ATH-ELIA-ECON-01 telemetry, pricing registry, statistics and simulator."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB_DIR))

from athelia_lab import cli  # noqa: E402
from athelia_lab.economics import (  # noqa: E402
    LAB_MOCK_REGISTRY_PATH,
    SYNTHETIC_SCENARIO_PATH,
    SYNTHETIC_TEST_REGISTRY_PATH,
)
from athelia_lab.economics.pricing import (  # noqa: E402
    PricingError,
    PricingRegistry,
    calculate_token_cost,
    normalize_token_usage,
)
from athelia_lab.economics.report import render_simulation_markdown  # noqa: E402
from athelia_lab.economics.simulator import (  # noqa: E402
    SimulatorError,
    apply_downside,
    load_scenario,
    mix_totals,
    run_simulation,
    simulate_plan,
    workload_token_fields,
)
from athelia_lab.economics.stats import (  # noqa: E402
    percentile,
    ratio_metric,
    summary_stats,
)
from athelia_lab.economics.telemetry import (  # noqa: E402
    TelemetryError,
    analyze_sources,
    render_markdown,
    write_exports,
)

INTEGRATION = os.environ.get("ATHELIA_LAB_SKIP_INTEGRATION") != "1"
TS0 = 1797360000000  # 2026-12-16-ish epoch ms, synthetic fixture only


def registries() -> PricingRegistry:
    return PricingRegistry.from_files([LAB_MOCK_REGISTRY_PATH, SYNTHETIC_TEST_REGISTRY_PATH])


def lab_registry() -> PricingRegistry:
    return PricingRegistry.from_files([LAB_MOCK_REGISTRY_PATH])


def mock_engine_cost(fresh: int, cached: int, cache_write: int, output: int, reasoning: int) -> float:
    return round((fresh * 1.0 + cached * 0.10 + cache_write * 1.25 + output * 2.0 + reasoning * 2.0) / 1_000_000.0, 9)


def completed_events(logical: str, attempt: int, ts: int, fresh: int, cached: int, cw: int, output: int, reasoning: int,
                     ttft: int = 20, total: int = 120, finish: str = "stop") -> list[dict]:
    pid = f"{logical}#attempt{attempt}"
    cost = mock_engine_cost(fresh, cached, cw, output, reasoning)
    gen_ms = max(1, total - ttft)
    throughput = (output + reasoning) / (gen_ms / 1000.0)
    base = {
        "ts": ts, "v": "0.2.0", "logicalStepId": logical, "physicalAttemptId": pid,
        "attemptNumber": attempt, "retryCount": attempt - 1, "sessionID": "ses_synth", "taskID": "task_synth",
        "agent": "build", "requestId": None, "model": {"id": "mock-1", "providerID": "mock", "variant": "low"},
        "provider": "mock", "route": "loopback-scripted-mock", "modelId": "mock-1", "modelRevision": "scripted-mock-v1",
        "reasoningConfig": {"enabled": True, "effort": "low"}, "harness": "athelia",
        "experimentId": "synthetic-experiment", "experimentVersion": "1.0.0", "telemetryContextAvailable": True,
    }
    started = {**base, "event": "inference.request.started", "startedAt": ts, "receivedAt": ts + 5, "status": "in_flight", "source": "engine.step.started"}
    first = {**base, "event": "inference.request.first_token", "ts": ts + ttft, "startedAt": ts, "firstTokenAt": ts + ttft, "ttftMs": ttft, "source": "engine.step.first-token"}
    comp = {
        **base, "event": "inference.request.completed", "ts": ts + total, "startedAt": ts, "receivedAt": ts + 5,
        "firstTokenAt": ts + ttft, "endedAt": ts + total, "ttftMs": ttft, "totalLatencyMs": total,
        "generationMs": gen_ms, "generationThroughputTokensPerSecond": throughput,
        "throughputBasis": "(outputTokens + reasoningTokens) / generationSeconds [firstToken..ended]",
        "status": "completed", "finish": finish, "rawFinish": finish.replace("-", "_"), "errorClassification": None,
        "tokens": {
            "raw": {"input": fresh, "output": output, "reasoning": reasoning, "cache": {"read": cached, "write": cw}},
            "freshInputTokens": fresh, "cachedInputTokens": cached, "cacheWriteTokens": cw,
            "outputTokens": output, "reasoningTokens": reasoning,
            "billableTokens": fresh + cached + cw + output + reasoning,
            "totalTokens": fresh + cached + output + reasoning,
        },
        "costEngineUsd": cost, "source": "engine.step.ended",
    }
    return [started, first, comp]


def failed_events(logical: str, attempt: int, ts: int, classification: str = "provider.rate-limit", status_code: int = 429,
                  retry: bool = True) -> list[dict]:
    pid = f"{logical}#attempt{attempt}"
    base = {
        "ts": ts, "v": "0.2.0", "logicalStepId": logical, "physicalAttemptId": pid,
        "attemptNumber": attempt, "retryCount": attempt - 1, "sessionID": "ses_synth", "taskID": "task_synth",
        "agent": "build", "requestId": None, "model": {"id": "mock-1", "providerID": "mock", "variant": "low"},
        "provider": "mock", "route": "loopback-scripted-mock", "modelId": "mock-1", "modelRevision": "scripted-mock-v1",
        "reasoningConfig": {"enabled": True, "effort": "low"}, "harness": "athelia",
        "experimentId": "synthetic-experiment", "experimentVersion": "1.0.0", "telemetryContextAvailable": True,
    }
    started = {**base, "event": "inference.request.started", "startedAt": ts, "status": "in_flight", "source": "engine.step.started"}
    failed = {
        **base, "event": "inference.request.failed", "ts": ts + 40, "startedAt": ts, "receivedAt": ts + 5,
        "firstTokenAt": None, "endedAt": ts + 40, "ttftMs": None, "totalLatencyMs": 40, "generationMs": None,
        "generationThroughputTokensPerSecond": None, "status": "failed", "finish": "error", "rawFinish": None,
        "errorClassification": classification, "errorType": classification, "errorStatus": status_code,
        "errorMessage": "rate limited (synthetic)", "errorReason": "retryable_provider_error",
        "retryDecision": {"retry": retry, "delay": 10} if retry else {"retry": False},
        "tokens": None, "tokensStatus": "unavailable", "costEngineUsd": None, "source": "runtime.inference.attempt.lifecycle",
    }
    return [started, failed]


def tool_op(index: int, tool: str, tool_class: str, *, status: str = "completed", duration_ms: int = 10,
            input_bytes: int = 20, output_chars: int = 40, files_accessed: list[str] | None = None,
            files_changed: list[str] | None = None, permission_interruption: bool = False,
            args_preview: dict | None = None, args_sha256: str | None = None, error: str | None = None,
            exit_code: int | None = None) -> dict:
    return {
        "index": index, "step_index": 0, "callID": f"call_{index}", "tool": tool, "tool_class": tool_class,
        "status": status, "exit_code": exit_code, "duration_ms": duration_ms, "error": error,
        "args_sha256": args_sha256 or f"sha_{index}", "args_preview": args_preview or {},
        "input_bytes": input_bytes, "input_chars": input_bytes, "output_chars": output_chars,
        "output_bytes": output_chars, "output_sha256": f"outsha_{index}",
        "files_accessed": files_accessed or [], "files_changed": files_changed or [],
        "permission_interruption": permission_interruption, "runtime": {"toolClass": tool_class},
    }


def make_trial(trial_id: str, task_id: str, *, classification: str = "success", acceptance_passed: bool = True,
               evaluation_passed: bool = True, runtime_state: str | None = "verified", runtime_enabled: bool = True,
               failure_category: str = "none", duration_ms: int = 1000, acceptance_ms: int | None = 100,
               permission_decisions: list[dict] | None = None, inference_telemetry: list[dict] | None = None,
               model_steps: list[dict] | None = None, tool_operations: list[dict] | None = None,
               usage: dict | None = None, suite: str = "synthetic-suite", task_class: str | None = None) -> dict:
    return {
        "schema_version": "athelia.lab.trial.v1",
        "trial_id": trial_id, "task_id": task_id, "task_version": "1.0.0", "task_title": task_id,
        "suite": {"name": suite, "version": "1.0.0"},
        "mode": "athelia_runtime", "harness": "athelia", "ief_components": [],
        "classification": classification, "failure_category": failure_category, "completed": True,
        "duration_ms": duration_ms, "started_at": "2026-12-16T12:00:00.000Z", "completed_at": "2026-12-16T12:00:01.000Z",
        "acceptance": {"passed": acceptance_passed, "ran": acceptance_ms is not None, "duration_ms": acceptance_ms},
        "evaluation": {"passed": evaluation_passed},
        "verification": {"runtime_enabled": runtime_enabled, "runtime_task_state": runtime_state},
        "execution": {"permission_decisions": permission_decisions or [], "idle_outcome": "succeeded"},
        "measurements": {
            "model_steps": model_steps or [], "tool_operations": tool_operations or [],
            "inference_telemetry": inference_telemetry or [], "usage": usage or {}, "runtime_usage": [],
        },
        "artifacts": {"files": {}},
        "task_class_override": task_class,
    }


def save_run(root: Path, run_id: str, trials: list[dict], *, experiment_id: str = "synthetic-experiment",
             experiment_version: str = "1.0.0", mode: str = "athelia_runtime") -> Path:
    rd = root / run_id
    (rd / "trials").mkdir(parents=True, exist_ok=True)
    run_doc = {
        "schema_version": "athelia.lab.run.v1", "run_id": run_id, "status": "completed",
        "mode": mode, "config_fingerprint": "f" * 64,
        "experiment": {
            "id": experiment_id, "version": experiment_version, "harness": "athelia", "ief_components": [],
            "provider": {"id": "mock", "route": "loopback-scripted-mock"},
            "model": {"id": "mock-1", "revision": "scripted-mock-v1", "variant": "low",
                      "reasoning": {"enabled": True, "effort": "low"}},
        },
        "plan": [{"trial_id": t["trial_id"]} for t in trials],
        "trial_keys": {},
    }
    (rd / "run.json").write_text(json.dumps(run_doc, indent=2), encoding="utf-8")
    for t in trials:
        td = rd / "trials" / t["trial_id"]
        (td / "artifacts").mkdir(parents=True, exist_ok=True)
        tc = {k: v for k, v in t.items() if k != "task_class_override"}
        (td / "trial.json").write_text(json.dumps(tc, indent=2), encoding="utf-8")
    return rd


class PricingRegistryTests(unittest.TestCase):
    def test_registries_load_and_unverified_entries_are_explicit(self):
        reg = registries()
        entries = {e["id"]: e for e in reg.list_entries()}
        self.assertIn("synthetic-mock-basic-v1", entries)
        self.assertIn("synthetic-basic-standard", entries)
        self.assertIn("synthetic-longcontext-tiered", entries)
        self.assertIn("synthetic-fees-promo-offpeak", entries)
        self.assertEqual(entries["synthetic-fees-promo-offpeak"]["status"], "unverified_assumption")
        self.assertTrue(all(e["verified"] is False for e in entries.values()))
        self.assertTrue(all(e["verified"] is False for e in reg.list_entries()))
        self.assertEqual(entries["synthetic-basic-standard"]["pricing_version"], "synthetic-test-v1")
        self.assertEqual(reg.version_for("synthetic-mock-basic-v1"), "lab-mock-synthetic-v1")

    def test_registry_validation_rejects_bad_documents(self):
        base = json.loads(SYNTHETIC_TEST_REGISTRY_PATH.read_text(encoding="utf-8"))
        tmp = Path(tempfile.mkdtemp(prefix="athelia-econ-pricing-"))
        try:
            def check(mutator, needle):
                doc = json.loads(json.dumps(base))
                mutator(doc)
                p = tmp / "bad.json"
                p.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(PricingError) as cm:
                    PricingRegistry.from_files([p])
                self.assertIn(needle, str(cm.exception))
            check(lambda d: d.update(schema_version="wrong"), "schema_version")
            check(lambda d: d["entries"][0]["base_rates"].pop("cached_input"), "missing field")
            check(lambda d: d["entries"][0].update(reasoning_billing={"mode": "magic"}), "reasoning_billing.mode")
            check(lambda d: d["entries"][1].update(tiered_rates=[{"id": "t", "from_tokens": 5, "to_tokens": None}]), "start at from_tokens=0")
            check(lambda d: d["entries"][0].update(status="totally_real"), "status must be one of")
            check(lambda d: d["entries"][1].update(discounts=[{"id": "x", "category": "discount", "type": "percent", "value": 5, "bogus": 1}]), "unknown field")
            check(lambda d: d["entries"].append(json.loads(json.dumps(d["entries"][0]))), "duplicate pricing entry id")
            p = tmp / "ok.json"
            p.write_text(json.dumps(base), encoding="utf-8")
            self.assertEqual(len(PricingRegistry.from_files([p]).entries), len(base["entries"]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_lookup_matching_ambiguity_dates_and_incomplete_keys(self):
        reg = registries()
        e, info = reg.lookup("mock", "loopback-scripted-mock", "mock-1", "scripted-mock-v1")
        self.assertEqual(e["id"], "synthetic-mock-basic-v1")
        self.assertEqual(info["status"], "matched")
        e, info = reg.lookup(None, "r", "m", "v")
        self.assertIsNone(e)
        self.assertEqual(info["status"], "unavailable")
        e, info = reg.lookup("unverified-provider", "unverified-route", "unverified-model", "r0", timestamp_utc="2025-01-01T00:00:00Z")
        self.assertIsNone(e)
        self.assertEqual(info["reason"], "no_matching_pricing_entry")
        e, info = reg.lookup("unverified-provider", "unverified-route", "unverified-model", "r0", timestamp_utc="2026-12-15T12:00:00Z")
        self.assertEqual(e["id"], "synthetic-fees-promo-offpeak")
        # ambiguity
        tmp = Path(tempfile.mkdtemp(prefix="athelia-econ-ambig-"))
        try:
            doc = json.loads(SYNTHETIC_TEST_REGISTRY_PATH.read_text(encoding="utf-8"))
            dup = json.loads(json.dumps(doc["entries"][0])); dup["id"] = "synthetic-basic-standard-2"
            doc["entries"].append(dup)
            p = tmp / "amb.json"; p.write_text(json.dumps(doc), encoding="utf-8")
            r2 = PricingRegistry.from_files([p])
            e, info = r2.lookup("synthetic-provider", "synthetic-route", "synthetic-model", "v1")
            self.assertIsNone(e)
            self.assertEqual(info["status"], "ambiguous")
            self.assertEqual(len(info["matching_ids"]), 2)
            # effective date selection disambiguates ambiguous entries when timestamps differ
            doc["entries"][-1]["effective_from"] = "2027-01-01T00:00:00Z"
            p.write_text(json.dumps(doc), encoding="utf-8")
            r3 = PricingRegistry.from_files([p])
            e, info = r3.lookup("synthetic-provider", "synthetic-route", "synthetic-model", "v1", timestamp_utc="2026-06-01T00:00:00Z")
            self.assertEqual(e["id"], "synthetic-basic-standard")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TokenNormalizationAndCostTests(unittest.TestCase):
    def test_canonical_tokens_exclude_cache_write_from_total_but_include_in_billable(self):
        raw = {"freshInputTokens": 100, "cachedInputTokens": 200, "cacheWriteTokens": 50, "outputTokens": 10,
               "reasoningTokens": 5, "totalTokens": 315, "billableTokens": 365}
        norm = normalize_token_usage(raw)
        self.assertEqual(norm["status"], "ok")
        self.assertEqual(norm["fresh_input_tokens"], 100)
        self.assertEqual(norm["computed_total_tokens"], 315)
        self.assertEqual(norm["billable_tokens"], 365)
        self.assertTrue(norm["reported_total_matches_computed"])
        # canonical fields are not double-subtracted even if explicit overlap flags are present
        norm2 = normalize_token_usage(raw, {"input_includes_cached": True, "output_includes_reasoning": True})
        self.assertEqual(norm2["fresh_input_tokens"], 100)
        self.assertEqual(norm2["output_tokens"], 10)

    def test_raw_overlap_semantics_subtract_cached_reasoning_and_cache_write(self):
        raw = {"input_tokens": 1_000_000, "cached_tokens": 400_000, "cache_creation_input_tokens": 100_000,
               "output_tokens": 100_000, "reasoning_tokens": 40_000}
        norm = normalize_token_usage(raw, {"input_includes_cached": True, "cache_write_included_in_input": True, "output_includes_reasoning": True})
        self.assertEqual(norm["fresh_input_tokens"], 500_000)
        self.assertEqual(norm["cached_input_tokens"], 400_000)
        self.assertEqual(norm["cache_write_tokens"], 100_000)
        self.assertEqual(norm["output_tokens"], 60_000)
        self.assertEqual(norm["reasoning_tokens"], 40_000)
        self.assertEqual(norm["computed_total_tokens"], 1_000_000)
        self.assertEqual(norm["billable_tokens"], 1_100_000)
        reg = registries()
        calc = reg.calculate("synthetic-basic-standard", norm, already_normalized=True)
        # 0.5M*2 + 0.4M*0.5 + 0.1M*2.5 + 0.06M*8 + 0.04M*8 = 1.0 + 0.2 + 0.25 + 0.48 + 0.32 = 2.25
        self.assertEqual(calc["status"], "ok")
        self.assertAlmostEqual(calc["calculated_cost_usd"], 2.25, places=9)
        self.assertEqual(calc["calculated_cost_decimal"], "2.25")
        self.assertEqual(calc["pricing_version"], "synthetic-test-v1")

    def test_missing_overlap_component_yields_partial_and_unavailable_cost(self):
        raw = {"input_tokens": 1000, "output_tokens": 100, "reasoning_tokens": 20}
        norm = normalize_token_usage(raw, {"input_includes_cached": True})
        self.assertEqual(norm["status"], "partial")
        self.assertIsNone(norm["fresh_input_tokens"])
        calc = registries().calculate("synthetic-basic-standard", norm, already_normalized=True)
        self.assertEqual(calc["status"], "unavailable")
        self.assertIsNone(calc["calculated_cost_usd"])
        self.assertIsNone(normalize_token_usage(None)["computed_total_tokens"])

    def test_reasoning_billing_modes(self):
        reg = registries()
        tokens = {"fresh_input_tokens": 1000, "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1000, "reasoning_tokens": 1_000_000}
        # baseline output_rate: reasoning at output rate 8/M -> $8; output 1000*8/M=0.008; fresh 0.002 -> 8.01
        c_out = reg.calculate("synthetic-basic-standard", tokens)
        self.assertAlmostEqual(c_out["calculated_cost_usd"], 8.01, places=9)
        self.assertEqual(c_out["reasoning_billing"]["mode"], "output_rate")
        c_sep = reg.calculate("synthetic-longcontext-tiered", {"fresh_input_tokens": 10, "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 10, "reasoning_tokens": 1_000_000})
        # long context threshold 1000 not triggered; reasoning separate rate 4/M -> $4
        self.assertAlmostEqual(c_sep["calculated_cost_usd"], 4.00005, places=9)
        self.assertEqual(c_sep["reasoning_billing"]["rate_per_million"], 4.0)
        c_free = reg.calculate("synthetic-reasoning-not-billed", {"fresh_input_tokens": 1000, "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1000, "reasoning_tokens": 1_000_000})
        self.assertAlmostEqual(c_free["calculated_cost_usd"], 0.001 + 0.005, places=9)
        self.assertEqual(c_free["reasoning_billing"]["mode"], "not_billed")
        # included_in_output billed at output rate (canonical reasoning kept separate, no double count)
        c_inc = reg.calculate("synthetic-fees-promo-offpeak", {"fresh_input_tokens": 0, "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "reasoning_tokens": 100_000},
                              billing_context={"timestamp_utc": "2026-12-15T12:00:00Z"})
        # 100k*6/M=0.6; discount 10% -> .54; promo fixed .005 -> .535; fee 5% .02675 + .02 + .001 = .04775 -> .58275
        self.assertAlmostEqual(c_inc["calculated_cost_usd"], 0.58275, places=9)
        self.assertEqual(c_inc["reasoning_billing"]["mode"], "included_in_output")

    def test_long_context_tiered_peak_offpeak_fees_discounts_and_currency(self):
        reg = registries()
        tokens = {"fresh_input_tokens": 1000, "cached_input_tokens": 500, "cache_write_tokens": 100, "output_tokens": 100, "reasoning_tokens": 50}
        base = reg.calculate("synthetic-longcontext-tiered", tokens)
        self.assertTrue(base["long_context_applied"])
        self.assertAlmostEqual(base["calculated_cost_usd"], 0.0036, places=9)
        self.assertEqual(base["tier"]["id"], "tier-1")
        tiered = reg.calculate("synthetic-longcontext-tiered", tokens, billing_context={"period_tokens_before": 1_000_000})
        self.assertEqual(tiered["tier"]["id"], "tier-2")
        self.assertAlmostEqual(tiered["multipliers"]["combined"], 0.9)
        self.assertAlmostEqual(tiered["calculated_cost_usd"], 0.00324, places=9)
        below = reg.calculate("synthetic-longcontext-tiered", {"fresh_input_tokens": 500, "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0})
        self.assertFalse(below["long_context_applied"])
        self.assertAlmostEqual(below["calculated_cost_usd"], 0.0005, places=9)

        tok2 = {"fresh_input_tokens": 100_000, "cached_input_tokens": 100_000, "cache_write_tokens": 0, "output_tokens": 10_000, "reasoning_tokens": 0}
        peak = reg.calculate("synthetic-fees-promo-offpeak", tok2, billing_context={"timestamp_utc": "2026-12-15T12:00:00Z"})
        self.assertEqual(peak["time_of_day"]["window"], "peak")
        self.assertAlmostEqual(peak["calculated_cost_usd"], 0.3843, places=9)
        off = reg.calculate("synthetic-fees-promo-offpeak", tok2, billing_context={"timestamp_utc": "2026-12-15T23:00:00Z"})
        self.assertEqual(off["time_of_day"]["window"], "off_peak")
        self.assertAlmostEqual(off["multipliers"]["time_of_day"], 0.5)
        self.assertAlmostEqual(off["calculated_cost_usd"], 0.200025, places=9)
        self.assertEqual([d["id"] for d in off["discounts_applied"]], ["synthetic-launch-discount", "synthetic-promo-credit"])
        missing_ts = reg.calculate("synthetic-fees-promo-offpeak", tok2)
        self.assertEqual(missing_ts["status"], "unavailable")
        self.assertIn("missing_timestamp", missing_ts["reason"])
        expired = reg.calculate("synthetic-fees-promo-offpeak", tok2, billing_context={"timestamp_utc": "2025-06-01T12:00:00Z"})
        self.assertEqual(expired["status"], "unavailable")
        cur = reg.calculate("synthetic-basic-standard", tokens, billing_context={"currency": "EUR"})
        self.assertEqual(cur["status"], "unavailable")
        self.assertEqual(cur["reason"], "currency_mismatch")
        # calculator data is loaded from JSON, not hardcoded in code path selection
        self.assertIsInstance(reg.entry("synthetic-basic-standard"), dict)


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="athelia-econ-telemetry-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_request_records_retry_failure_ttft_costs_and_unavailable_fields(self):
        logical = "msg_retry_1"
        events = failed_events(logical, 1, TS0) + completed_events(logical, 2, TS0 + 100, fresh=1000, cached=2000, cw=100, output=100, reasoning=50, ttft=20, total=120)
        usage = {"input_tokens": 1000, "output_tokens": 100, "reasoning_tokens": 50, "cache_read_tokens": 2000,
                 "cache_write_tokens": 100, "total_tokens": 3150, "cost_usd": mock_engine_cost(1000, 2000, 100, 100, 50)}
        trial = make_trial("t000-retry-r1", "retry_task", inference_telemetry=events, usage=usage, task_class="synthetic_class")
        rd = save_run(self.tmp, "retry-run", [trial])
        a = analyze_sources([str(rd)], registry=lab_registry())
        reqs = a["request_records"]
        self.assertEqual(len(reqs), 2)
        fail, ok = reqs
        self.assertEqual(fail["status"], "failed")
        self.assertEqual(fail["error_classification"], "provider.rate-limit")
        self.assertEqual(fail["error_detail"]["status_code"], 429)
        self.assertEqual(fail["physical_attempt_id"], f"{logical}#attempt1")
        self.assertEqual(fail["attempt_number"], 1)
        self.assertEqual(fail["retry_count"], 0)
        self.assertIsNone(fail["fresh_input_tokens"])
        self.assertEqual(fail["tokens_status"], "unavailable")
        self.assertIsNone(fail["independently_calculated_cost_usd"])
        self.assertEqual(fail["independently_calculated_cost"]["status"], "unavailable")
        self.assertEqual(fail["independently_calculated_cost"]["reason"], "token_usage_unavailable")
        self.assertIsNone(fail["provider_reported_cost_usd"])
        self.assertEqual(fail["provider_reported_cost"]["status"], "unavailable")
        self.assertIsNone(fail["provider_reported_cost"]["value"])
        self.assertIsNone(fail["request_id"])
        self.assertEqual(fail["request_id_status"]["status"], "unavailable")
        self.assertEqual(fail["retry"]["retry_observed"], False)

        self.assertEqual(ok["status"], "completed")
        self.assertEqual(ok["physical_attempt_id"], f"{logical}#attempt2")
        self.assertEqual(ok["attempt_number"], 2)
        self.assertEqual(ok["retry_count"], 1)
        self.assertTrue(ok["retry"]["retry_observed"])
        self.assertEqual(ok["logical_step_id"], logical)
        self.assertEqual((ok["provider"], ok["route"], ok["model"], ok["model_revision"]), ("mock", "loopback-scripted-mock", "mock-1", "scripted-mock-v1"))
        self.assertEqual(ok["reasoning_config"], {"enabled": True, "effort": "low"})
        self.assertEqual(ok["fresh_input_tokens"], 1000)
        self.assertEqual(ok["cached_input_tokens"], 2000)
        self.assertEqual(ok["cache_write_tokens"], 100)
        self.assertEqual(ok["output_tokens"], 100)
        self.assertEqual(ok["reasoning_tokens"], 50)
        self.assertEqual(ok["total_tokens"], 3150)
        self.assertEqual(ok["billable_tokens"], 3250)
        self.assertAlmostEqual(ok["ttft_ms"], 20.0)
        self.assertAlmostEqual(ok["total_latency_ms"], 120.0)
        self.assertAlmostEqual(ok["generation_throughput_tokens_per_second"], 150 / 0.1)
        self.assertEqual(ok["finish_reason"], "stop")
        self.assertEqual(ok["pricing_version"], "lab-mock-synthetic-v1")
        self.assertEqual(ok["pricing_status"], "synthetic_fixture")
        self.assertFalse(ok["price_verified"])
        self.assertAlmostEqual(ok["independently_calculated_cost_usd"], mock_engine_cost(1000, 2000, 100, 100, 50))
        self.assertEqual(ok["cost_reconciliation"]["status"], "reconciled")
        self.assertAlmostEqual((ok["cache"]["cache_hit_rate_of_input_tokens"]), 2000 / 3000)

        # Trial/task reconciliation & explicit partial expenditure for failed attempt without cost
        t = a["task_records"][0]
        self.assertEqual(t["requests"], 2)
        self.assertEqual(t["failed_requests"], 1)
        self.assertEqual(t["retried_requests"], 1)
        self.assertFalse(t["included_expenditure_complete"])
        self.assertEqual(t["unavailable_cost_requests"], 1)
        self.assertAlmostEqual(t["total_included_expenditure_usd"], mock_engine_cost(1000, 2000, 100, 100, 50))
        # usage ledger sum includes only completed attempt tokens; reconciliation reports partial due to failed attempt tokens unknown
        self.assertEqual(t["usage_reconciliation"]["status"], "unavailable")
        self.assertIn("total_tokens", t["usage_reconciliation"]["unavailable_comparison_fields"])

    def test_fallback_sources_model_steps_and_runtime_usage(self):
        steps = [
            {"index": 0, "assistant_message_id": "msg_a", "model": "mock/mock-1#low", "finish": "stop",
             "cost_usd": mock_engine_cost(500, 0, 0, 20, 0),
             "usage": {"input_tokens": 500, "output_tokens": 20, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 520}},
        ]
        usage = {"input_tokens": 500, "output_tokens": 20, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 520, "cost_usd": steps[0]["cost_usd"]}
        trial = make_trial("t000-fallback-r1", "fallback_task", model_steps=steps, usage=usage)
        rd = save_run(self.tmp, "fallback-run", [trial])
        a = analyze_sources([str(rd)], registry=lab_registry())
        self.assertEqual(len(a["request_records"]), 1)
        r = a["request_records"][0]
        self.assertEqual(r["telemetry_source"], "model_steps_fallback")
        self.assertIsNone(r["ttft_ms"])
        self.assertEqual(r["ttft_status"]["status"], "unavailable")
        self.assertIsNone(r["total_latency_ms"])
        self.assertIsNone(r["retry_count"])
        self.assertEqual(r["fresh_input_tokens"], 500)
        self.assertEqual(r["output_tokens"], 20)
        self.assertEqual(r["total_tokens"], 520)
        self.assertAlmostEqual(r["independently_calculated_cost_usd"], steps[0]["cost_usd"])
        self.assertEqual(r["cost_reconciliation"]["status"], "reconciled")
        self.assertEqual(a["task_records"][0]["usage_reconciliation"]["status"], "reconciled")
        self.assertEqual(a["availability"]["request_fallback_records"], 1)
        self.assertEqual(a["availability"]["request_ttft_available"], 0)

        # CLI-style synthetic retry flow without cleanup start
        self.assertTrue(a["evidence_scope"].startswith("All telemetry records are measured within the offline"))

    def test_tool_telemetry_repeated_reads_searches_failures_permission_and_verification(self):
        ops = [
            tool_op(0, "read", "file_read", files_accessed=["pricing.py"], output_chars=400, duration_ms=10),
            tool_op(1, "read", "file_read", files_accessed=["pricing.py"], output_chars=400, duration_ms=12),
            tool_op(2, "grep", "search", args_sha256="same_search", args_preview={"pattern": "tax"}, duration_ms=5),
            tool_op(3, "grep", "search", args_sha256="same_search", args_preview={"pattern": "tax"}, duration_ms=6),
            tool_op(4, "shell", "shell", status="error", error="exit 1", exit_code=1, args_preview={"command": "python -m unittest discover -s tests -v"}, output_chars=200, duration_ms=50),
            tool_op(5, "shell", "shell", status="error", error="exit 1", exit_code=1, args_preview={"command": "python -m unittest discover -s tests -v"}, output_chars=200, duration_ms=55),
            tool_op(6, "edit", "file_mutation", files_accessed=["pricing.py"], files_changed=["pricing.py"], input_bytes=120, output_chars=30, duration_ms=8),
            tool_op(7, "webfetch", "network", status="blocked", permission_interruption=True, args_preview={"url": "http://localhost/x"}),
        ]
        usage = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110, "cost_usd": mock_engine_cost(100, 0, 0, 10, 0), "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
        trial = make_trial("t000-tools-r1", "tool_task", tool_operations=ops, inference_telemetry=completed_events("msg_t", 1, TS0, 100, 0, 0, 10, 0), usage=usage)
        rd = save_run(self.tmp, "tools-run", [trial])
        a = analyze_sources([str(rd)], registry=lab_registry())
        tools = a["tool_records"]
        self.assertEqual(len(tools), 8)
        self.assertFalse(tools[0]["repeated_read"])
        self.assertTrue(tools[1]["repeated_read"])
        self.assertEqual(tools[1]["repeated_read_of"], ["call_0"])
        self.assertFalse(tools[2]["duplicate_search"])
        self.assertTrue(tools[3]["duplicate_search"])
        self.assertTrue(tools[4]["failed"])
        self.assertFalse(tools[4]["repeated_failure"])
        self.assertTrue(tools[5]["failed"])
        self.assertTrue(tools[5]["repeated_failure"])
        self.assertEqual(tools[5]["prior_failure_count_for_tool_or_args"], 1)
        self.assertEqual(tools[4]["prior_failure_count_for_tool_or_args"], 0)
        self.assertTrue(tools[4]["verification_operation"])
        self.assertTrue(tools[5]["verification_operation"])
        self.assertFalse(tools[6]["verification_operation"])
        self.assertEqual(tools[6]["files_changed"], ["pricing.py"])
        self.assertTrue(tools[7]["permission_interruption"])
        self.assertEqual(tools[1]["context_contribution_tokens_estimate"], 100)  # ceil(400/4)
        self.assertEqual(tools[7]["context_contribution_tokens_estimate"], 10)   # ceil(40/4)
        for t in tools:
            self.assertTrue(t["local_execution_vs_inference"]["local_execution_recorded"])
            self.assertIsNone(t["local_execution_vs_inference"]["inference_cost_attributed_to_tool_usd"])
            self.assertEqual(t["local_execution_vs_inference"]["external_tool_billing_status"], "unavailable_offline_mock_no_external_billing")
        ts = a["tool_summary"]
        self.assertEqual(ts["total_operations"], 8)
        self.assertEqual(ts["repeated_reads"], 1)
        self.assertEqual(ts["duplicate_searches"], 1)
        self.assertEqual(ts["failed_operations"], 2)
        self.assertEqual(ts["repeated_failures"], 1)
        self.assertEqual(ts["permission_interruptions"], 1)
        self.assertEqual(ts["verification_operations"], 2)
        self.assertEqual(ts["files_accessed_unique"], ["pricing.py"])
        self.assertEqual(ts["files_changed_unique"], ["pricing.py"])
        self.assertEqual(ts["total_duration_ms"], 10 + 12 + 5 + 6 + 50 + 55 + 8 + 10)
        self.assertEqual(ts["local_tool_execution_vs_inference_cost"]["inference_cost_included_here_usd"], 0.0)
        # task inference cost is unaffected by local tool duration
        task = a["task_records"][0]
        self.assertAlmostEqual(task["total_included_expenditure_usd"], mock_engine_cost(100, 0, 0, 10, 0))
        self.assertEqual(task["tool_verification_operations"], 2)
        self.assertEqual(task["tool_repeated_reads"], 1)
        self.assertEqual(task["tool_duplicate_searches"], 1)
        self.assertEqual(task["tool_repeated_failures"], 1)
        self.assertTrue(task["failure_encountered"])
        self.assertTrue(task["recovered_from_encountered_failure"])

    def test_task_metrics_recovery_human_intervention_and_zero_success_undefined(self):
        def usage_for(events):
            return {"input_tokens": 1000, "output_tokens": 100, "reasoning_tokens": 0, "cache_read_tokens": 500,
                    "cache_write_tokens": 0, "total_tokens": 1600, "cost_usd": mock_engine_cost(1000, 500, 0, 100, 0)}
        e1 = completed_events("m1", 1, TS0, 1000, 500, 0, 100, 0)
        t1 = make_trial("t000-alpha-r1", "alpha", inference_telemetry=e1, usage=usage_for(e1),
                        tool_operations=[tool_op(0, "shell", "shell", status="error", exit_code=1, error="failed")])
        e2 = completed_events("m2", 1, TS0, 1000, 500, 0, 100, 0)
        t2 = make_trial("t001-beta-r1", "beta", classification="failed_verification", acceptance_passed=False,
                        evaluation_passed=False, runtime_state="failed", failure_category="verification",
                        inference_telemetry=e2, usage=usage_for(e2))
        e3 = completed_events("m3", 1, TS0, 1000, 500, 0, 100, 0)
        t3 = make_trial("t002-alpha-r2", "alpha", inference_telemetry=e3, usage=usage_for(e3),
                        permission_decisions=[{"requestID": "p1", "action": "edit", "decision": "ask", "status": "pending", "automated": False}])
        t4 = make_trial("t003-alpha-r3", "alpha", inference_telemetry=completed_events("m4", 1, TS0, 1000, 500, 0, 100, 0),
                        usage=usage_for(e3),
                        permission_decisions=[{"requestID": "p2", "action": "edit", "decision": "allow", "status": "approved",
                                               "automated": True, "automationSource": "athelia-lab-scripted-policy"}])
        rd = save_run(self.tmp, "tasks-run", [t1, t2, t3, t4])
        a = analyze_sources([str(rd)], registry=lab_registry())
        ov = a["overall_task_economics"]
        per_cost = mock_engine_cost(1000, 500, 0, 100, 0)
        self.assertEqual(ov["submitted_tasks"], 4)
        self.assertEqual(ov["attempted_tasks"], 4)
        self.assertEqual(ov["independently_verified_successes"], 3)
        self.assertAlmostEqual(ov["total_included_expenditure_usd"], per_cost * 4)
        self.assertTrue(ov["included_expenditure_complete"])
        # cost per verified outcome = 4*per_cost / 3
        self.assertEqual(ov["cost_per_verified_outcome"]["status"], "defined")
        self.assertAlmostEqual(ov["cost_per_verified_outcome"]["value"], per_cost * 4 / 3)
        self.assertEqual(ov["cost_per_verified_outcome_status"], "defined")
        self.assertAlmostEqual(ov["cost_per_submitted_task_usd"]["value"], per_cost)
        # recovery: only t1 had encountered failure (failed tool op) and it recovered -> 1/1
        self.assertEqual(ov["failure_recovery"]["trials_with_failure_encountered"], 1)
        self.assertEqual(ov["failure_recovery"]["trials_recovered_to_verified_success"], 1)
        self.assertAlmostEqual(ov["failure_recovery"]["recovery_rate"]["value"], 1.0)
        # human intervention: only non-automated decision counts -> 1/4
        self.assertEqual(ov["human_intervention"]["trials_requiring_human_intervention"], 1)
        self.assertAlmostEqual(ov["human_intervention"]["human_intervention_rate"]["value"], 0.25)
        self.assertAlmostEqual(ov["effective_cache_hit_rate"], 500 / 1500)
        self.assertAlmostEqual(ov["tokens"]["total_tokens_per_submitted_task"], 1600)
        self.assertAlmostEqual(ov["tokens"]["fresh_input_tokens_per_submitted_task"], 1000)
        self.assertAlmostEqual(ov["tokens"]["cached_input_tokens_per_submitted_task"], 500)
        self.assertAlmostEqual(ov["tokens"]["output_tokens_per_submitted_task"], 100)
        self.assertAlmostEqual(ov["requests_per_submitted_task"], 1.0)
        # per-task: alpha 2/2 verified, beta 0/1 verified -> cost_per_verified_outcome undefined for beta
        alpha = a["per_task"]["alpha"]
        beta = a["per_task"]["beta"]
        self.assertEqual(alpha["cost_per_verified_outcome"]["status"], "defined")
        self.assertAlmostEqual(alpha["cost_per_verified_outcome"]["value"], per_cost)
        self.assertEqual(beta["cost_per_verified_outcome"]["status"], "undefined")
        self.assertIsNone(beta["cost_per_verified_outcome"]["value"])
        self.assertEqual(beta["cost_per_verified_outcome"]["reason"], "zero_verified_successes")
        self.assertIsNone(beta["cost_per_verified_outcome_usd"])
        self.assertEqual(beta["cost_per_verified_outcome_status"], "undefined")
        self.assertAlmostEqual(beta["cost_per_submitted_task_usd"]["value"], per_cost)
        self.assertEqual(beta["failure_recovery"]["recovery_rate"]["status"], "undefined")

        # zero-success run: only failed verification trial with failure encountered
        e5 = completed_events("m5", 1, TS0, 1000, 500, 0, 100, 0)
        t5 = make_trial("t000-beta-r1", "beta", classification="failed_verification", acceptance_passed=False,
                        evaluation_passed=False, runtime_state="failed", failure_category="verification",
                        inference_telemetry=e5, usage=usage_for(e5),
                        tool_operations=[tool_op(0, "shell", "shell", status="error", exit_code=1, error="failed")])
        rd2 = save_run(self.tmp, "zero-success-run", [t5])
        a2 = analyze_sources([str(rd2)], registry=lab_registry())
        ov2 = a2["overall_task_economics"]
        self.assertEqual(ov2["independently_verified_successes"], 0)
        self.assertEqual(ov2["cost_per_verified_outcome"]["status"], "undefined")
        self.assertIsNone(ov2["cost_per_verified_outcome"]["value"])
        self.assertIsNone(ov2["cost_per_verified_outcome_usd"])
        self.assertAlmostEqual(ov2["cost_per_submitted_task_usd"]["value"], per_cost)
        self.assertAlmostEqual(ov2["cost_per_attempted_task_usd"]["value"], per_cost)
        self.assertEqual(ov2["failure_recovery"]["recovery_rate"]["status"], "defined")
        self.assertAlmostEqual(ov2["failure_recovery"]["recovery_rate"]["value"], 0.0)

        # acceptance passed but runtime verification not verified -> not independently verified
        e6 = completed_events("m6", 1, TS0, 1000, 500, 0, 100, 0)
        t6 = make_trial("t000-gamma-r1", "gamma", classification="success", acceptance_passed=True,
                        evaluation_passed=True, runtime_state="pending", failure_category="none",
                        inference_telemetry=e6, usage=usage_for(e6))
        rd3 = save_run(self.tmp, "unverified-runtime-run", [t6])
        a3 = analyze_sources([str(rd3)], registry=lab_registry())
        self.assertEqual(a3["overall_task_economics"]["independently_verified_successes"], 0)
        self.assertFalse(a3["task_records"][0]["independently_verified_success"])

    def test_group_comparisons_and_benchmark_aggregate_fallback(self):
        # two sources with different architectures/versions
        ev = completed_events("m1", 1, TS0, 1000, 0, 0, 100, 0)
        usage = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": mock_engine_cost(1000, 0, 0, 100, 0)}
        t1 = make_trial("t000-a-r1", "task_a", inference_telemetry=ev, usage=usage)
        t2 = make_trial("t001-b-r1", "task_b", classification="failed_verification", acceptance_passed=False,
                        evaluation_passed=False, runtime_state="failed", failure_category="verification",
                        inference_telemetry=completed_events("m2", 1, TS0, 1000, 0, 0, 100, 0), usage=usage)
        rd1 = save_run(self.tmp, "run-a", [t1, t2], experiment_id="exp-a", experiment_version="1.0.0", mode="athelia_runtime")
        t3 = make_trial("t000-a-r1", "task_a", inference_telemetry=completed_events("m3", 1, TS0, 1000, 0, 0, 100, 0), usage=usage)
        rd2 = save_run(self.tmp, "run-b", [t3], experiment_id="exp-b", experiment_version="2.0.0", mode="baseline")
        a = analyze_sources([str(rd1), str(rd2)], registry=lab_registry())
        self.assertEqual(len(a["task_records"]), 3)
        self.assertIn("by_task_class", a["groups"])
        for dim in ("by_task_class", "by_provider", "by_model", "by_architecture", "by_experiment_version"):
            d = a["groups"][dim]
            self.assertIn("groups", d)
            self.assertIn("comparisons", d)
            for g in d["groups"].values():
                self.assertIn("n_trials", g)
                self.assertIn("verified_success_rate_interval", g)
                self.assertIn("cost_per_verified_outcome", g)
        arch = a["groups"]["by_architecture"]["groups"]
        self.assertEqual(arch["athelia_runtime"]["n_trials"], 2)
        self.assertEqual(arch["baseline"]["n_trials"], 1)
        comps = a["groups"]["by_architecture"]["comparisons"]
        self.assertEqual(len(comps), 1)
        self.assertEqual(comps[0]["sample_counts"], {"a": 2, "b": 1})
        # n=1 group -> insufficient samples for interval but diff mean still reported
        self.assertEqual(comps[0]["verified_success_rate"]["status"], "insufficient_samples_for_interval")
        self.assertAlmostEqual(comps[0]["verified_success_rate"]["diff_mean"], 1.0 - 0.5)

        # benchmark aggregate without lab run dirs -> explicit unavailable request/tool telemetry
        bench = {
            "schema_version": "athelia.bench.run.v1", "run_id": "bench-synth", "profile": "smoke",
            "config": {"harness": "athelia", "provider": "mock", "route": "loopback-scripted-mock"},
            "summary": {"tasks": 1, "passed": 1},
            "task_results": [{
                "task_id": "A01_synthetic", "category": "A_simple_bug_fixes", "trial_id": "t000-A01_synthetic-r1",
                "benchmark_passed": True, "lab_classification": "success", "lab_acceptance_passed": True,
                "lab_evaluation_passed": True, "lab_failure_category": "none", "cost_usd": 0.0123, "duration_ms": 5000,
                "lab_run_dir": str(self.tmp / "does-not-exist"),
            }],
        }
        bp = self.tmp / "bench.json"
        bp.write_text(json.dumps(bench), encoding="utf-8")
        ab = analyze_sources([str(bp)], registry=lab_registry())
        self.assertEqual(len(ab["task_records"]), 1)
        self.assertEqual(len(ab["request_records"]), 0)
        self.assertEqual(ab["availability"]["trial_request_telemetry_unavailable"], 1)
        tb = ab["task_records"][0]
        self.assertEqual(tb["task_class"], "A_simple_bug_fixes")
        self.assertTrue(tb["independently_verified_success"])
        self.assertAlmostEqual(tb["total_included_expenditure_usd"], 0.0123)
        self.assertEqual(tb["request_telemetry_source"], "unavailable")
        self.assertIsNone(tb["total_tokens"])
        self.assertEqual(ab["overall_task_economics"]["cost_per_verified_outcome"]["status"], "defined")
        self.assertAlmostEqual(ab["overall_task_economics"]["cost_per_verified_outcome"]["value"], 0.0123)

    def test_exports_jsonl_csv_and_markdown(self):
        ev = completed_events("m1", 1, TS0, 1000, 0, 0, 100, 0)
        usage = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": mock_engine_cost(1000, 0, 0, 100, 0)}
        t = make_trial("t000-a-r1", "task_a", inference_telemetry=ev, usage=usage,
                       tool_operations=[tool_op(0, "read", "file_read", files_accessed=["a.py"])])
        rd = save_run(self.tmp, "export-run", [t])
        a = analyze_sources([str(rd)], registry=lab_registry())
        out_json = self.tmp / "out" / "analysis.json"
        out_jsonl = self.tmp / "out" / "analysis.jsonl"
        out_csv = self.tmp / "out" / "csv"
        out_md = self.tmp / "out" / "report.md"
        written = write_exports(a, out_json=out_json, out_jsonl=out_jsonl, out_csv_dir=out_csv, out_md=out_md)
        self.assertEqual(set(written), {"json", "jsonl", "csv_dir", "markdown"})
        self.assertEqual(json.loads(out_json.read_text(encoding="utf-8"))["schema_version"], "athelia.econ.analysis.v1")
        lines = [json.loads(l) for l in out_jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(lines[0]["record_type"], "analysis_meta")
        types = [x["record_type"] for x in lines[1:]]
        self.assertEqual(types, ["task", "request", "tool"])
        for name, header in (("requests.csv", "independently_calculated_cost_usd"), ("tools.csv", "repeated_read"), ("tasks.csv", "independently_verified_success")):
            with open(out_csv / name, newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertIn(header, rows[0])
        md = out_md.read_text(encoding="utf-8")
        self.assertIn("Cost per verified outcome", md)
        self.assertIn("measured_offline_mock", md)
        self.assertIn("Availability and explicit unknowns", md)
        self.assertEqual(render_markdown(a), md)


class StatisticsTests(unittest.TestCase):
    def test_summary_stats_percentiles_and_ci(self):
        vals = [1, 2, 3, 4, 100]
        s = summary_stats(vals)
        self.assertEqual(s["count"], 5)
        self.assertAlmostEqual(s["mean"], 22.0)
        self.assertAlmostEqual(s["median"], 3.0)
        self.assertAlmostEqual(s["p75"], 4.0)
        self.assertAlmostEqual(s["p90"], 61.6)
        self.assertAlmostEqual(s["p95"], 80.8)
        self.assertAlmostEqual(s["max"], 100.0)
        self.assertAlmostEqual(s["min"], 1.0)
        self.assertIsNotNone(s["stdev"])
        self.assertLessEqual(s["ci95_low"], s["mean"])
        self.assertGreaterEqual(s["ci95_high"], s["mean"])
        s_again = summary_stats(vals)
        self.assertEqual(s, s_again)  # deterministic bootstrap seed
        self.assertEqual(s["uncertainty"]["resamples"], 1000)
        self.assertEqual(s["uncertainty"]["seed"], 20261216)
        s_one = summary_stats([5])
        self.assertEqual(s_one["count"], 1)
        self.assertIsNone(s_one["ci95_low"])
        self.assertEqual(s_one["uncertainty"]["status"], "unavailable")
        s_empty = summary_stats([None, float("nan")])
        self.assertEqual(s_empty["status"], "unavailable")
        self.assertEqual(s_empty["count"], 0)
        self.assertIsNone(s_empty["mean"])
        self.assertEqual(percentile([10, 20, 30, 40], 0.5), 25.0)
        self.assertIsNone(percentile([], 0.5))

    def test_ratio_metric_undefined_on_zero_denominator(self):
        u = ratio_metric(10.0, 0, name="cost_per_verified_outcome", zero_reason="zero_verified_successes")
        self.assertEqual(u["status"], "undefined")
        self.assertIsNone(u["value"])
        self.assertEqual(u["reason"], "zero_verified_successes")
        d = ratio_metric(10.0, 4)
        self.assertEqual(d["status"], "defined")
        self.assertAlmostEqual(d["value"], 2.5)
        na = ratio_metric(None, 4)
        self.assertEqual(na["status"], "unavailable")


class SimulatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = registries()
        cls.scenario = load_scenario(SYNTHETIC_SCENARIO_PATH)
        cls.sim = run_simulation(cls.scenario, registry=cls.reg)

    def test_scenario_structure_allocations_savings_and_classification(self):
        s = self.scenario
        self.assertEqual([p["name"] for p in s["plans"]], ["Student", "Pro", "Developer", "Max"])
        self.assertEqual(s["allocation_scenarios"], [0.60, 0.70])
        self.assertEqual(s["ief_savings_scenarios_pct"], [0, 10, 20, 30, 40, 50, 60, 70, 80])
        sim = self.sim
        self.assertEqual(sim["schema_version"], "athelia.econ.simulation.v1")
        self.assertEqual(sim["data_classification"], "synthetic_projection")
        self.assertEqual(sim["pricing"]["entry_status"], "synthetic_fixture")
        self.assertFalse(sim["pricing"]["price_verified"])
        self.assertEqual(len(sim["base_scenarios"]), 4 * 2 * 3 * 9)
        self.assertEqual(len(sim["downside_scenarios"]), 4 * 2 * 3 * 4)
        self.assertEqual(len(sim["aspirational_12b_feasibility"]), 2 * 3 * 9)
        self.assertEqual({r["allocation_label"] for r in sim["base_scenarios"]}, {"60pct", "70pct"})
        self.assertEqual(sorted({r["ief_savings_pct"] for r in sim["base_scenarios"]}), [float(x) for x in range(0, 90, 10)])
        self.assertTrue(all(r["data_classification"] == "synthetic_projection" for r in sim["base_scenarios"]))
        self.assertTrue(all(r["never_assumed_achievable"] is True for r in sim["aspirational_12b_feasibility"]))
        self.assertTrue(all(r["data_classification"] == "synthetic_feasibility_projection" for r in sim["aspirational_12b_feasibility"]))

    def test_plan_math_budgets_break_even_and_ief_savings_applied_once(self):
        plan = self.scenario["plans"][0]  # Student
        alloc = 0.60
        mix = self.scenario["workload_mixes"][0]  # coding_balanced
        entry = self.reg.entry("synthetic-basic-standard")
        r0 = simulate_plan(plan, alloc, mix, entry, self.reg, ief_savings_pct=0.0, billing_context={"timestamp_utc": "2026-12-16T12:00:00Z"})
        rb = r0["revenue_and_budget"]
        # 8.00 - 8*0.08 tax - (8*0.029 + 0.30) fee
        self.assertAlmostEqual(rb["gross_monthly_price"], 8.0)
        self.assertAlmostEqual(rb["tax_amount"], 0.64)
        self.assertAlmostEqual(rb["payment_fee"], 8 * 0.029 + 0.30)
        net = 8.0 - 0.64 - (8 * 0.029 + 0.30)
        self.assertAlmostEqual(rb["net_revenue"], net)
        self.assertAlmostEqual(rb["inference_allocation_budget"], net * 0.60)
        self.assertAlmostEqual(rb["reserve_amount"], net * 0.05)
        self.assertAlmostEqual(rb["max_inference_spend_for_target_margin"], max(0.0, net - plan["infrastructure_overhead_monthly"] - net * 0.05 - net * 0.30))
        binding = min(rb["inference_allocation_budget"], rb["max_inference_spend_for_target_margin"])
        self.assertAlmostEqual(rb["binding_inference_budget"], binding)
        # base cost: fresh 8000*2 + cached 32000*0.5 + cw 4000*2.5 + out 2000*8 + reas 1000*8 = 60000/M = 0.06? compute: 16000+16000+10000+16000+8000=66000 /1e6=0.066
        self.assertAlmostEqual(r0["effective_inference_cost_usd_per_task"], 0.066)
        self.assertAlmostEqual(r0["tokens_per_task"]["total_tokens"], 43000)
        self.assertAlmostEqual(r0["tokens_per_task"]["billable_tokens_for_pricing"], 47000)
        self.assertAlmostEqual(r0["supported_metrics"]["supported_task_volume_per_month"], binding / 0.066)
        self.assertAlmostEqual(r0["supported_metrics"]["supported_token_volume_per_month"], binding / 0.066 * 43000)
        self.assertAlmostEqual(r0["supported_metrics"]["supported_requests_per_month"], binding / 0.066 * 8)
        self.assertAlmostEqual(r0["break_even"]["zero_margin_break_even_tasks"], rb["max_inference_spend_zero_margin"] / 0.066)
        self.assertAlmostEqual(r0["break_even"]["target_margin_break_even_tasks"], rb["max_inference_spend_for_target_margin"] / 0.066)
        self.assertAlmostEqual(r0["break_even"]["zero_margin_break_even_tokens"], rb["max_inference_spend_zero_margin"] / 0.066 * 43000)

        # 60% vs 70% scenarios are distinct
        r70 = simulate_plan(plan, 0.70, mix, entry, self.reg, ief_savings_pct=0.0, billing_context={"timestamp_utc": "2026-12-16T12:00:00Z"})
        self.assertAlmostEqual(r70["revenue_and_budget"]["inference_allocation_budget"], net * 0.70)
        self.assertNotAlmostEqual(r70["supported_metrics"]["supported_task_volume_per_month"], r0["supported_metrics"]["supported_task_volume_per_month"])
        self.assertEqual(r70["allocation_label"], "70pct")

        # savings sweep applied exactly once: effective cost scales by (1-s), supported volume scales 1/(1-s), tokens per task unchanged
        r80 = simulate_plan(plan, alloc, mix, entry, self.reg, ief_savings_pct=80.0, billing_context={"timestamp_utc": "2026-12-16T12:00:00Z"})
        self.assertTrue(r80["ief_savings_applied_once"])
        self.assertAlmostEqual(r80["effective_inference_cost_usd_per_task"], 0.066 * 0.20)
        self.assertAlmostEqual(r80["supported_metrics"]["supported_task_volume_per_month"] / r0["supported_metrics"]["supported_task_volume_per_month"], 5.0, places=9)
        self.assertAlmostEqual(r80["supported_metrics"]["supported_token_volume_per_month"] / r0["supported_metrics"]["supported_token_volume_per_month"], 5.0, places=9)
        self.assertEqual(r80["tokens_per_task"]["total_tokens"], r0["tokens_per_task"]["total_tokens"])
        self.assertAlmostEqual(r80["pricing_calculation"]["base_cost_usd_per_task_before_ief_and_downside_multiplier"], 0.066)
        for s in (0, 10, 20, 30, 40, 50, 60, 70, 80):
            rs = simulate_plan(plan, alloc, mix, entry, self.reg, ief_savings_pct=float(s), billing_context={"timestamp_utc": "2026-12-16T12:00:00Z"})
            self.assertAlmostEqual(rs["effective_inference_cost_usd_per_task"], 0.066 * (1 - s / 100.0), places=12)
            self.assertAlmostEqual(rs["supported_metrics"]["supported_task_volume_per_month"], binding / (0.066 * (1 - s / 100.0)), places=6)

    def test_downside_cases(self):
        mix = self.scenario["workload_mixes"][0]
        toks = workload_token_fields(mix)
        tot_before = mix_totals(toks)
        cases = {d["id"]: d for d in self.scenario["downside_cases"]}
        # cache degradation halves cached tokens and shifts balance to fresh, holding input total constant
        t_deg, applied = apply_downside(mix, cases["cache_degradation"])
        self.assertEqual(t_deg["cached_input_tokens"], 16000)
        self.assertEqual(t_deg["fresh_input_tokens"], 24000)
        self.assertEqual(t_deg["fresh_input_tokens"] + t_deg["cached_input_tokens"], 40000)
        self.assertEqual(t_deg["output_tokens"], toks["output_tokens"])
        self.assertEqual(applied["cache_hit_multiplier"], 0.5)
        # token inflation 1.5x; combined stress applies all three factors once
        t_inf, _ = apply_downside(mix, cases["token_inflation"])
        self.assertEqual(t_inf["fresh_input_tokens"], 12000)
        self.assertEqual(t_inf["output_tokens"], 3000)
        t_comb, applied_comb = apply_downside(mix, cases["combined_stress"])
        # cache hit multiplier 0.5 then volume multiplier 1.25 applied once each
        self.assertEqual(t_comb["cached_input_tokens"], 20000)
        self.assertEqual(t_comb["fresh_input_tokens"], 30000)
        self.assertEqual(t_comb["output_tokens"], round(2000 * 1.25))
        downs = {r["downside"]["downside_id"]: r for r in self.sim["downside_scenarios"]
                 if r["plan"] == "Student" and r["allocation_label"] == "60pct" and r["workload_mix"] == "coding_balanced"}
        self.assertEqual(set(downs), set(cases))
        base = next(r for r in self.sim["base_scenarios"] if r["plan"] == "Student" and r["allocation_label"] == "60pct"
                    and r["workload_mix"] == "coding_balanced" and r["ief_savings_pct"] == 0)
        # cache degradation increases effective per-task cost (same token counts, less cached input)
        self.assertGreater(downs["cache_degradation"]["effective_inference_cost_usd_per_task"], base["effective_inference_cost_usd_per_task"])
        self.assertLess(downs["cache_degradation"]["supported_metrics"]["supported_task_volume_per_month"], base["supported_metrics"]["supported_task_volume_per_month"])
        # token inflation scales tokens and lowers tasks proportionally (cost per task scales 1.5x)
        self.assertAlmostEqual(downs["token_inflation"]["effective_inference_cost_usd_per_task"], base["effective_inference_cost_usd_per_task"] * 1.5, places=9)
        self.assertEqual(downs["token_inflation"]["tokens_per_task"]["total_tokens"], round(tot_before["total_tokens"] * 1.5))
        # combined stress multiplies effective cost with all factors applied once: 0.066 * 1.10 * token effect (1.25)
        recomb = simulate_plan(self.scenario["plans"][0], 0.60, mix, self.reg.entry("synthetic-basic-standard"), self.reg,
                               ief_savings_pct=0.0, downside=cases["combined_stress"], billing_context={"timestamp_utc": "2026-12-16T12:00:00Z"})
        expected = (30000 * 2 + 20000 * 0.5 + round(4000 * 1.25) * 2.5 + round(2000 * 1.25) * 8 + round(1000 * 1.25) * 8) / 1e6
        self.assertAlmostEqual(recomb["effective_inference_cost_usd_per_task"], expected * 1.10, places=9)
        self.assertEqual(recomb["ief_savings_applied_once"], True)

    def test_aspirational_12b_feasibility_required_price_and_cache_distribution(self):
        feas = self.sim["aspirational_12b_feasibility"]
        self.assertEqual(len(feas), 54)
        target = self.scenario["aspirational_target"]["monthly_tokens"]
        self.assertEqual(target, 12_000_000_000)
        # manual portfolio binding budget at Student/Pro/Developer/Max subscriber counts
        port = {r["plan"]: r["subscribers"] for r in self.scenario["aspirational_target"]["subscriber_portfolio"]}
        plans = {p["name"]: p for p in self.scenario["plans"]}
        entry = self.reg.entry("synthetic-basic-standard")
        ctx = {"timestamp_utc": "2026-12-16T12:00:00Z", "period_tokens_before": 0, "currency": "USD"}
        for alloc in (0.60, 0.70):
            budget = 0.0
            for name, n in port.items():
                mix = self.scenario["workload_mixes"][0]
                one = simulate_plan(plans[name], alloc, mix, entry, self.reg, ief_savings_pct=0.0, billing_context=ctx)
                budget += n * one["revenue_and_budget"]["binding_inference_budget"]
            rec = next(r for r in feas if r["allocation_scenario"] == alloc and r["workload_mix"] == "coding_balanced" and r["ief_savings_pct"] == 0)
            self.assertAlmostEqual(rec["portfolio_monthly_binding_inference_budget_usd"], budget, places=5)
            self.assertAlmostEqual(rec["required_effective_blended_price_usd_per_million_tokens"], budget / (target / 1e6), places=6)
            self.assertAlmostEqual(rec["required_provider_blended_price_before_ief_savings_usd_per_million_tokens"],
                                   rec["required_effective_blended_price_usd_per_million_tokens"], places=6)
            # savings applied once: at s=80 required provider price = required effective / 0.2
            rec80 = next(r for r in feas if r["allocation_scenario"] == alloc and r["workload_mix"] == "coding_balanced" and r["ief_savings_pct"] == 80)
            self.assertAlmostEqual(rec80["required_provider_blended_price_before_ief_savings_usd_per_million_tokens"],
                                   rec80["required_effective_blended_price_usd_per_million_tokens"] / 0.20, places=5)
        # reference mix requirement: coding_balanced 60% at 0% IEF requires ~95.7% cache hit share; feasible at reference price card
        rec = next(r for r in feas if r["allocation_scenario"] == 0.60 and r["workload_mix"] == "coding_balanced" and r["ief_savings_pct"] == 0)
        self.assertTrue(rec["feasible_at_reference_prices"])
        self.assertEqual(rec["status"], "feasible_at_reference_prices_with_required_cache_distribution")
        self.assertAlmostEqual(rec["required_cache_hit_rate_of_input_tokens"], 0.95723575, places=5)
        self.assertAlmostEqual(rec["reference_provider_blended_price_usd_per_million_tokens_at_workload_mix"], 0.066 / 43000 * 1e6, places=5)
        self.assertFalse(rec["reference_workload_mix_meets_target"])
        self.assertGreater(rec["additional_cache_hit_rate_above_reference_needed"], 0.15)
        # debug_heavy 60% 0% IEF is not feasible under reference pricing (required cache > 1)
        bad = next(r for r in feas if r["allocation_scenario"] == 0.60 and r["workload_mix"] == "debug_heavy" and r["ief_savings_pct"] == 0)
        self.assertFalse(bad["feasible_at_reference_prices"])
        self.assertEqual(bad["status"], "not_feasible_under_reference_pricing")
        self.assertGreater(bad["required_cache_hit_rate_of_input_tokens"], 1.0)
        # at 80% IEF savings debug_heavy becomes feasible at reference pricing? verify status is consistent with solver
        for r in feas:
            if r.get("feasible_at_reference_prices"):
                self.assertGreaterEqual(r["required_cache_hit_rate_of_input_tokens"], 0.0)
                self.assertLessEqual(r["required_cache_hit_rate_of_input_tokens"], 1.0)
            elif r.get("status") == "not_feasible_under_reference_pricing":
                f = r["required_cache_hit_rate_of_input_tokens"]
                self.assertTrue(f is None or f > 1.0 or r.get("required_provider_blended_price_before_ief_savings_usd_per_million_tokens", 0) > 0)
        # portfolio scenarios exist and mark data classification
        self.assertEqual(len(self.sim["portfolio_scenarios"]), 2 * 3 * 9)
        p0 = self.sim["portfolio_scenarios"][0]
        self.assertEqual(p0["data_classification"], "synthetic_portfolio_projection")
        self.assertGreater(p0["portfolio_supported_token_volume_per_month"], 0)

    def test_simulator_error_handling_and_markdown(self):
        s = json.loads(json.dumps(self.scenario))
        with self.assertRaises(SimulatorError):
            run_simulation({**s, "schema_version": "bad"}, registry=self.reg)
        bad = json.loads(json.dumps(s))
        bad["plans"] = [p for p in bad["plans"] if p["name"] != "Max"]
        with self.assertRaises(SimulatorError) as cm:
            run_simulation(bad, registry=self.reg)
        self.assertIn("Max", str(cm.exception))
        bad2 = json.loads(json.dumps(s))
        bad2["ief_savings_scenarios_pct"] = [0, 20, 20]
        with self.assertRaises(SimulatorError):
            run_simulation(bad2, registry=self.reg)
        plan = self.scenario["plans"][0]
        with self.assertRaises(SimulatorError):
            simulate_plan(plan, 0.6, self.scenario["workload_mixes"][0], self.reg.entry("synthetic-basic-standard"),
                          self.reg, ief_savings_pct=120)
        md = render_simulation_markdown(self.sim)
        self.assertIn("SYNTHETIC", md.upper())
        self.assertIn("IEF savings sweep", md)
        self.assertIn("Aspirational 12B monthly token target", md)
        self.assertIn("synthetic_fixture", md)
        self.assertIn("never assumed achievable", md)


class CliEconomicsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="athelia-econ-cli-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_pricing_cli_commands(self):
        code, out, err = self.run_cli(["econ-pricing-list", "--json"])
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual(len(doc["entries"]), 5)
        self.assertTrue(all(e["verified"] is False for e in doc["entries"]))
        code, out, err = self.run_cli(["econ-pricing-show", "synthetic-basic-standard", "--json"])
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc["entry"]["id"], "synthetic-basic-standard")
        self.assertEqual(doc["registry_version"], "synthetic-test-v1")
        self.assertEqual(doc["entry"]["status"], "synthetic_fixture")
        tokens = json.dumps({"fresh_input_tokens": 1_000_000, "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0})
        code, out, err = self.run_cli(["econ-pricing-calculate", "synthetic-basic-standard", "--tokens", tokens])
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc["calculation"]["calculated_cost_usd"], 2.0)
        self.assertFalse(doc["price_verified"])
        code, out, err = self.run_cli(["econ-pricing-list"])
        self.assertEqual(code, 0)
        self.assertIn("UNVERIFIED/SYNTHETIC", out)
        code, out, err = self.run_cli(["econ-pricing-show", "no-such-entry"])
        self.assertEqual(code, 2)
        self.assertIn("pricing entry not found", err)

    def test_econ_analyze_and_simulate_cli_exports(self):
        ev = completed_events("m1", 1, TS0, 1000, 0, 0, 100, 0)
        usage = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": mock_engine_cost(1000, 0, 0, 100, 0)}
        t = make_trial("t000-a-r1", "task_a", inference_telemetry=ev, usage=usage)
        rd = save_run(self.tmp, "cli-run", [t])
        outd = self.tmp / "exports"
        code, out, err = self.run_cli([
            "econ-analyze", str(rd), "--pricing-registry", str(LAB_MOCK_REGISTRY_PATH),
            "--out-json", str(outd / "a.json"), "--out-jsonl", str(outd / "a.jsonl"),
            "--out-csv", str(outd / "csv"), "--out-md", str(outd / "a.md"),
        ])
        self.assertEqual(code, 0, err)
        self.assertIn("Cost/verified outcome", out)
        self.assertTrue((outd / "a.json").is_file())
        self.assertTrue((outd / "a.jsonl").is_file())
        self.assertTrue((outd / "csv" / "requests.csv").is_file())
        self.assertTrue((outd / "a.md").is_file())
        # --json output path
        code, out, err = self.run_cli(["econ-analyze", str(rd), "--pricing-registry", str(LAB_MOCK_REGISTRY_PATH), "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["overall_task_economics"]["independently_verified_successes"], 1)
        # econ-simulate writes JSON/Doc and md
        sim_out = outd / "sim.json"
        sim_md = outd / "sim.md"
        code, out, err = self.run_cli(["econ-simulate", "--out-json", str(sim_out), "--out-md", str(sim_md)])
        self.assertEqual(code, 0, err)
        self.assertIn("12B aspirational feasibility", out)
        sim_doc = json.loads(sim_out.read_text(encoding="utf-8"))
        self.assertEqual(sim_doc["schema_version"], "athelia.econ.simulation.v1")
        self.assertEqual(len(sim_doc["base_scenarios"]), 216)
        self.assertIn("Aspirational 12B", sim_md.read_text(encoding="utf-8"))
        code, out, err = self.run_cli(["econ-simulate", str(self.tmp / "nope.json")])
        self.assertEqual(code, 2)
        self.assertIn("scenario file not found", err)
        code, out, err = self.run_cli(["econ-analyze", str(self.tmp / "missing-run")])
        self.assertEqual(code, 2)
        self.assertIn("input not found", err)


@unittest.skipUnless(INTEGRATION, "integration tests skipped (ATHELIA_LAB_SKIP_INTEGRATION=1)")
class EconomicsLabIntegrationTests(unittest.TestCase):
    def test_real_offline_lab_run_telemetry_analysis(self):
        from athelia_lab.runner import run_experiment
        runs = Path(tempfile.mkdtemp(prefix="athelia-econ-integ-"))
        try:
            path, doc = __import__("athelia_lab.config", fromlist=["load_experiment_document"]).load_experiment_document("example-runtime-pricing")
            run_dir, summary = run_experiment(
                doc, runs_dir=runs, run_id="econ-integration-run", task_filter=["pricing_tax_fix"],
                repetitions_override=1, experiment_path=str(path), experiment_file_sha256="0" * 64,
            )
            self.assertEqual(summary["completed_trials"], 1)
            a = analyze_sources([str(run_dir)], registry=lab_registry())
            self.assertEqual(len(a["task_records"]), 1)
            task = a["task_records"][0]
            self.assertTrue(task["independently_verified_success"])
            self.assertEqual(task["request_telemetry_source"], "inference_events_v0.2.0")
            self.assertGreater(len(a["request_records"]), 0)
            for r in a["request_records"]:
                self.assertEqual(r["telemetry_source"], "inference_events_v0.2.0")
                self.assertEqual(r["provider"], "mock")
                self.assertEqual(r["model"], "mock-1")
                self.assertEqual(r["model_revision"], "scripted-mock-v1")
                self.assertEqual(r["pricing_version"], "lab-mock-synthetic-v1")
                self.assertEqual(r["tokens_status"], "measured")
                self.assertIsNotNone(r["independently_calculated_cost_usd"])
                self.assertEqual(r["cost_reconciliation"]["status"], "reconciled")
                self.assertIsNone(r["provider_reported_cost_usd"])
                if r["status"] == "completed":
                    self.assertIsNotNone(r["ttft_ms"])
                    self.assertIsNotNone(r["total_latency_ms"])
                    self.assertIsNotNone(r["generation_throughput_tokens_per_second"])
                    self.assertEqual(r["attempt_number"], 1)
                    self.assertEqual(r["retry_count"], 0)
            self.assertTrue(any(_is_num(r["ttft_ms"]) for r in a["request_records"]))
            self.assertEqual(task["usage_reconciliation"]["status"], "reconciled")
            self.assertTrue(task["included_expenditure_complete"])
            ov = a["overall_task_economics"]
            self.assertEqual(ov["cost_per_verified_outcome"]["status"], "defined")
            self.assertAlmostEqual(ov["cost_per_verified_outcome"]["value"], ov["total_included_expenditure_usd"])
            self.assertGreater(a["tool_summary"]["verification_operations"], 0)
            self.assertGreaterEqual(len(a["tool_summary"]["files_changed_unique"]), 1)
            self.assertIn("pricing.py", a["tool_summary"]["files_changed_unique"])
            self.assertEqual(a["availability"]["request_provider_reported_cost_available"], 0)
            self.assertEqual(a["availability"]["request_provider_reported_cost_unavailable"], len(a["request_records"]))
        finally:
            shutil.rmtree(runs, ignore_errors=True)


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


if __name__ == "__main__":
    unittest.main()
