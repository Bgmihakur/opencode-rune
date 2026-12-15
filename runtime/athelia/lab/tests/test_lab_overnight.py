"""Tests for ATH-ELIA-EXPERIMENT-01 integration: simulated offline provider routing and campaign configs."""
from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

LAB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB_DIR))

from athelia_lab import IEF_PLUGIN, SCRIPTED_MOCK, RUNTIME_PLUGIN, cli  # noqa: E402
from athelia_lab.config import (  # noqa: E402
    ConfigError,
    load_experiment_document,
    normalize_experiment,
    resolve_experiment,
)
from athelia_lab.ief_analysis import _routing_summary  # noqa: E402
from athelia_lab.overnight import (  # noqa: E402
    BENCH_IDS,
    ROUTING_CONFIG,
    RUN_IDS,
    build_configs,
    build_experiment_doc,
)
from athelia_lab.runner import run_experiment  # noqa: E402
from athelia_lab.storage import collect_trials, load_run  # noqa: E402
from athelia_lab.util import free_port, remove_tree  # noqa: E402
import plan_genuine_experiment as planner  # noqa: E402

INTEGRATION = os.environ.get("ATHELIA_LAB_SKIP_INTEGRATION") != "1"


def routed_doc() -> dict:
    _, doc = load_experiment_document("example-ief-routed-simulated")
    return copy.deepcopy(doc)


class RoutingConfigTests(unittest.TestCase):
    def test_example_routed_validates_and_normalizes(self):
        res = resolve_experiment(routed_doc())
        exp = res["experiment"]
        self.assertEqual(exp["provider"]["id"], "mock")
        self.assertIsNotNone(exp.get("provider_routing"))
        pr = exp["provider_routing"]
        self.assertEqual(pr["mode"], "simulated_offline")
        self.assertEqual(pr["policy"], "sticky_failover")
        self.assertTrue(pr["failover_on_http_error"])
        self.assertEqual([p["id"] for p in pr["providers"]], ["sim-alpha", "sim-beta"])
        self.assertIn("structured_task_memory", [c["id"] for c in exp["ief_components"]])

    def test_provider_routing_fail_closed_validation(self):
        mutations = [
            lambda d: d["provider_routing"].__setitem__("mode", "live_routing"),
            lambda d: d["provider_routing"].__setitem__("policy", "cheapest_magic"),
            lambda d: d["provider_routing"].__setitem__("failover_on_http_error", "yes"),
            lambda d: d["provider_routing"]["providers"].__setitem__(1, copy.deepcopy(d["provider_routing"]["providers"][0])),
            lambda d: d["provider_routing"].__setitem__("providers", d["provider_routing"]["providers"][:1]),
            lambda d: d["provider_routing"]["providers"][0].__setitem__("input_usd_per_million", -1),
            lambda d: d["provider_routing"]["providers"][0].__setitem__("id", "bad id!"),
            lambda d: d["provider_routing"].__setitem__("unexpected", True),
            lambda d: d.__setitem__("provider_routing", []),
        ]
        for i, mutate in enumerate(mutations):
            doc = routed_doc()
            mutate(doc)
            with self.subTest(i=i), self.assertRaises(ConfigError):
                normalize_experiment(doc)

    def test_live_provider_cannot_enable_simulated_routing(self):
        doc = routed_doc()
        doc["provider"] = {
            "id": "openai-compatible", "route": "openai-compatible-v1",
            "base_url": "https://example.invalid/v1", "api_key_env": "ATHELIA_TEST_ROUTE_API_KEY",
        }
        doc["model"]["id"] = "candidate-model"
        doc["model"]["cost"] = {"input_usd_per_million": 1.0, "output_usd_per_million": 2.0}
        with self.assertRaises(ConfigError) as cm:
            normalize_experiment(doc)
        self.assertIn("provider_routing", str(cm.exception))

    def test_offline_gate_unchanged_without_routing(self):
        doc = routed_doc()
        doc.pop("provider_routing")
        exp = normalize_experiment(doc)
        self.assertIsNone(exp["provider_routing"])


class ScriptedRoutingTests(unittest.TestCase):
    """Exercise the deterministic scripted mock's simulated routing over loopback only."""

    def _run_requests(self, policy: str, failover: bool, count: int = 3) -> list[dict]:
        root = Path(tempfile.mkdtemp(prefix="athelia-route-unit-"))
        proc = None
        try:
            script = {
                "steps": [
                    {"http_error": {"status": 429, "message": "simulated limit"}},
                    {"text": "first success"},
                    {"text": "second success"},
                    {"text": "third success"},
                ]
            }
            routing = {
                "mode": "simulated_offline", "policy": policy, "failover_on_http_error": failover,
                "providers": [
                    {"id": "sim-alpha", "input_usd_per_million": 1.0, "output_usd_per_million": 2.0},
                    {"id": "sim-beta", "input_usd_per_million": 0.6, "output_usd_per_million": 1.2},
                ],
            }
            sp = root / "script.json"
            rp = root / "routing.json"
            log = root / "mock.jsonl"
            sp.write_text(json.dumps(script), encoding="utf-8")
            rp.write_text(json.dumps(routing), encoding="utf-8")
            port = free_port()
            env = dict(os.environ)
            env.update({
                "MOCK_PORT": str(port), "MOCK_LOG": str(log), "SCRIPT_FILE": str(sp),
                "MOCK_PROVIDER_ROUTING_CONFIG": str(rp), "PYTHONUNBUFFERED": "1",
            })
            # Strip provider credential-like env vars defensively.
            for k in list(env):
                if any(tok in k.upper() for tok in ("API_KEY", "TOKEN", "SECRET")):
                    env.pop(k, None)
            proc = subprocess.Popen([sys.executable, str(SCRIPTED_MOCK)], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    creationflags=0x08000000 if os.name == "nt" else 0)
            deadline = time.time() + 15
            ready = False
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                        if r.status == 200:
                            ready = True
                            break
                except Exception:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.1)
            self.assertTrue(ready, "scripted mock did not start for routing unit test")
            body = json.dumps({
                "model": "mock-1", "stream": False,
                "messages": [{"role": "user", "content": "ping"}],
                "tools": [{"type": "function", "function": {"name": "noop", "parameters": {}}}],
            }).encode("utf-8")
            statuses = []
            for _ in range(count):
                req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=body,
                                             method="POST", headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        statuses.append(r.status)
                except urllib.error.HTTPError as e:  # type: ignore[attr-defined]
                    statuses.append(e.code)
            self.assertEqual(statuses[0], 429)
            self.assertTrue(all(s == 200 for s in statuses[1:]))
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(entries), count)
            self.assertTrue(all(e.get("routing_simulated") is True for e in entries))
            return entries
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            remove_tree(root)

    def test_sticky_failover_switches_provider_after_http_error(self):
        entries = self._run_requests("sticky_failover", True, 3)
        self.assertEqual([e["routed_provider_id"] for e in entries], ["sim-alpha", "sim-beta", "sim-beta"])
        self.assertEqual([e["routing_reason"] for e in entries], ["initial_sticky", "failover_after_http_error", "sticky_continue"])
        self.assertEqual([e["routing_outcome"] for e in entries], ["http_error", "success", "success"])
        self.assertIsNone(entries[0]["routing_estimated_cost_usd"])
        self.assertGreaterEqual(entries[1]["routing_estimated_cost_usd"], 0)

    def test_sticky_without_failover_keeps_provider(self):
        entries = self._run_requests("sticky", False, 2)
        self.assertEqual([e["routed_provider_id"] for e in entries], ["sim-alpha", "sim-alpha"])
        self.assertEqual(entries[1]["routing_reason"], "sticky_after_error_no_failover")

    def test_round_robin_alternates_providers(self):
        entries = self._run_requests("round_robin", False, 3)
        self.assertEqual([e["routed_provider_id"] for e in entries], ["sim-alpha", "sim-beta", "sim-alpha"])
        self.assertTrue(all(e["routing_reason"] == "round_robin" for e in entries))


class CampaignConfigTests(unittest.TestCase):
    def test_six_configs_cover_baseline_runtime_context_legacy_combined_routed(self):
        configs = build_configs()
        self.assertEqual(len(configs), 6)
        self.assertEqual([c["key"] for c in configs], list(RUN_IDS.keys()))
        self.assertEqual(len(set(RUN_IDS.values())), 6)
        self.assertTrue(all(len(x) == len(next(iter(RUN_IDS.values()))) for x in RUN_IDS.values()))
        self.assertEqual(len(set(BENCH_IDS.values())), 6)
        self.assertTrue(all(len(x) == len(next(iter(BENCH_IDS.values()))) for x in BENCH_IDS.values()))
        # Every campaign experiment normalizes; D is explicitly labelled not-IEF-02; F is simulated.
        for cfg in configs:
            exp = normalize_experiment(build_experiment_doc(cfg))
            self.assertEqual(exp["harness"], cfg["harness"])
            if cfg["key"] == "F_combined_routed_simulated":
                self.assertIsNotNone(exp["provider_routing"])
                self.assertEqual(exp["provider_routing"]["policy"], ROUTING_CONFIG["policy"])
            else:
                self.assertIsNone(exp["provider_routing"])
        by_key = {c["key"]: c for c in configs}
        self.assertEqual(len(by_key["A_baseline"]["components"]), 0)
        self.assertEqual(len(by_key["B_runtime_ief_disabled"]["components"]), 0)
        self.assertEqual(len(by_key["C_context_only"]["components"]), 6)
        self.assertEqual(len(by_key["D_execution_legacy_only"]["components"]), 4)
        self.assertEqual(by_key["D_execution_legacy_only"]["unavailable_assignment"], "ATH-ELIA-IEF-02")
        self.assertEqual(len(by_key["E_combined_implemented"]["components"]), 10)
        self.assertEqual(len(by_key["F_combined_routed_simulated"]["components"]), 10)
        self.assertIn("NOT real provider routing", by_key["F_combined_routed_simulated"]["note"])


class GenuinePlanCalculatorTests(unittest.TestCase):
    def test_default_plans_fit_budgets_and_are_marked_planning_only(self):
        plan = planner.build_plan(planner.DEFAULT_ASSUMPTIONS)
        self.assertEqual(plan["schema_version"], planner.SCHEMA)
        self.assertFalse(plan["live_execution_authorized"])
        self.assertEqual(plan["spend_usd"], 0.0)
        self.assertEqual(plan["data_classification"], "planning_only_no_live_execution")
        self.assertEqual([p["budget_ceiling_usd"] for p in plan["plans_by_budget"]], [1.0, 3.0, 5.0, 10.0])
        for p in plan["plans_by_budget"]:
            self.assertTrue(p["cost_calculation"]["fits_budget_under_medium_placeholder"], p)
            self.assertGreaterEqual(p["cost_calculation"]["remaining_usd"], 0.0)
            self.assertEqual(p["status"], "planning_only_not_authorized")

    def test_cost_formula_and_configurable_savings_are_consistent(self):
        base = planner.cost_per_task({"input_tokens": 1_000_000, "output_tokens": 1_000_000},
                                     {"input": 2.0, "cached_input": 0.5, "output": 8.0})
        self.assertAlmostEqual(base["total_cost_usd"], 10.0)
        cached = planner.cost_per_task({"input_tokens": 1_000_000, "output_tokens": 0},
                                       {"input": 2.0, "cached_input": 0.5, "output": 8.0}, cached_fraction=0.5)
        self.assertAlmostEqual(cached["total_cost_usd"], 1.25)
        saved = planner.cost_per_task({"input_tokens": 1_000_000, "output_tokens": 0},
                                      {"input": 2.0, "cached_input": 0.5, "output": 8.0}, savings_fraction=0.25)
        self.assertAlmostEqual(saved["total_cost_usd"], 1.5)
        self.assertEqual(planner.affordable_tasks(1.0, 0.25, 0.0445), 16)
        assumptions = copy.deepcopy(planner.DEFAULT_ASSUMPTIONS)
        assumptions["budget_ceilings_usd"] = [2]
        assumptions["pricing_scenarios_usd_per_million_tokens"]["medium_placeholder"]["input"] = 1.0
        plan = planner.build_plan(assumptions)
        self.assertEqual(len(plan["affordability_matrix"]), 3)
        self.assertIn("2", plan["savings_sensitivity_medium"]["0pct_ief_savings"]["affordable_tasks_by_budget_usd"])


class RoutingAnalysisTests(unittest.TestCase):
    def test_bench_run_cli_reads_provider_routing_file_and_validates_object(self):
        root = Path(tempfile.mkdtemp(prefix="athelia-cli-routing-"))
        try:
            rf = root / "routing.json"
            rf.write_text(json.dumps(ROUTING_CONFIG), encoding="utf-8")
            args = argparse.Namespace(
                profile="smoke", task=["A01"], harness="athelia", ief_component=["context_accounting"],
                provider_routing_file=str(rf), repetitions=1, seed=20261215, runs_dir=str(root / "runs"),
                bench_run_id="unit-bench-route", keep_workspaces=False, json=True, out=None,
            )
            fake_doc = {"summary": {"tasks": 1, "passed": 1, "failed": 0, "agent_failures": 0, "infrastructure_failures": 0,
                                    "pass_rate": 1.0, "by_category": {}, "by_language": {}, "by_expected_outcome": {}},
                        "task_results": [], "protected_files_unchanged": True}
            with mock.patch.object(cli, "run_benchmark", return_value=(root / "agg.json", fake_doc)) as rb:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = cli.cmd_bench_run(args)
            self.assertEqual(rc, 0)
            self.assertEqual(rb.call_args.kwargs["provider_routing"], ROUTING_CONFIG)
            # Non-object JSON fails closed before running.
            rf.write_text("[]", encoding="utf-8")
            with self.assertRaises(ConfigError):
                with contextlib.redirect_stdout(io.StringIO()):
                    cli.cmd_bench_run(args)
        finally:
            remove_tree(root)

    def test_routing_summary_marks_simulated_and_aggregates(self):
        reqs = [
            {"routing_simulated": True, "routed_provider_id": "sim-alpha", "routing_policy": "sticky_failover",
             "routing_reason": "initial_sticky", "routing_outcome": "http_error", "routing_estimated_cost_usd": None},
            {"routing_simulated": True, "routed_provider_id": "sim-beta", "routing_policy": "sticky_failover",
             "routing_reason": "failover_after_http_error", "routing_outcome": "success", "routing_estimated_cost_usd": 0.0025},
            {"seq": 3},
        ]
        s = _routing_summary(reqs)
        self.assertEqual(s["status"], "measured_simulated_offline_routing")
        self.assertTrue(s["simulated"])
        self.assertEqual(s["requests_routed"], 2)
        self.assertEqual(s["provider_request_counts"], {"sim-alpha": 1, "sim-beta": 1})
        self.assertEqual(s["failover_events"], 1)
        self.assertEqual(s["http_error_responses"], 1)
        self.assertAlmostEqual(s["simulated_routed_cost_usd_estimate_total"], 0.0025)
        self.assertEqual(_routing_summary([{"seq": 1}])["status"], "unavailable")


@unittest.skipUnless(INTEGRATION, "integration tests skipped")
class RoutedIntegrationTests(unittest.TestCase):
    def test_combined_legacy_and_new_reduction_precedence_real_offline_run(self):
        cfg = {c["key"]: c for c in build_configs()}["E_combined_implemented"]
        doc = build_experiment_doc(cfg)
        doc["tasks"] = ["pricing_audit"]
        root = Path(tempfile.mkdtemp(prefix="athelia-overnight-combined-int-"))
        try:
            rdir, _ = run_experiment(doc, runs_dir=root, run_id="integ-combined-e1",
                                     experiment_path="overnight-e", experiment_file_sha256="0" * 64)
            t = collect_trials(rdir, load_run(rdir))[0]
            self.assertEqual(t["classification"], "success", t.get("infra_error"))
            self.assertTrue(t["acceptance"]["passed"])
            ev = t["measurements"]["ief"]["events"]
            self.assertFalse([e for e in ev if e.get("event") == "ief.error"], [e for e in ev if e.get("event") == "ief.error"])
            summary = t["measurements"]["ief"]["summary"]
            self.assertGreaterEqual(summary["tool_reduction"]["events"], 1)
            self.assertTrue(summary["tool_reduction"]["evidence_refs"])
            for ref in summary["tool_reduction"]["evidence_refs"]:
                self.assertIn(ref, t["artifacts"]["files"])
            # Legacy adaptive_effort still ran, but legacy compaction did not pre-empt reduction.
            self.assertGreaterEqual(len([e for e in ev if e.get("event") == "adaptive_effort.selected"]), 1)
            self.assertEqual(sum(1 for e in ev if e.get("event") == "tool_output.compacted"), 0)
        finally:
            remove_tree(root)

    def test_routed_combined_offline_run_end_to_end(self):
        _, doc = load_experiment_document("example-ief-routed-simulated")
        doc = copy.deepcopy(doc)
        doc["tasks"] = ["pricing_audit"]
        root = Path(tempfile.mkdtemp(prefix="athelia-overnight-route-int-"))
        try:
            rdir, _ = run_experiment(doc, runs_dir=root, run_id="integ-route-a1",
                                     experiment_path="example-ief-routed-simulated", experiment_file_sha256="0" * 64)
            t = collect_trials(rdir, load_run(rdir))[0]
            self.assertEqual(t["classification"], "success", t.get("infra_error"))
            self.assertTrue(t["acceptance"]["passed"])
            self.assertEqual(t["verification"]["runtime_task_state"], "verified")
            self.assertEqual(t.get("provider_routing", {}).get("policy"), "sticky_failover")
            mr = t["measurements"]["mock_requests"]
            primary = [r for r in mr if r.get("primary") is not False]
            self.assertTrue(primary)
            self.assertTrue(all(r.get("routing_simulated") is True for r in primary))
            self.assertTrue(all(r.get("routed_provider_id") == "sim-alpha" for r in primary))
            self.assertTrue(all(r.get("routing_reason") in ("initial_sticky", "sticky_continue") for r in primary))
            self.assertIn("provider-routing.json", t["artifacts"]["files"])
        finally:
            remove_tree(root)


if __name__ == "__main__":
    unittest.main()
