"""Tests for Phase 2.2 IEF-01.1 corrections, offline counterfactual analysis and benchmark preparation."""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB_DIR))

from athelia_lab import IEF_COMPONENTS, phase22  # noqa: E402
from athelia_lab.config import ConfigError, load_experiment_document, load_suite, normalize_experiment, resolve_experiment  # noqa: E402

PHASE22 = LAB_DIR / "phase22"


class Phase22ConfigAndPreparationTests(unittest.TestCase):
    def test_ief011_component_defaults_and_validation(self):
        tool = IEF_COMPONENTS["tool_output_reduction"]["default_params"]
        self.assertIs(tool["preserve_source_reads"], True)
        self.assertGreaterEqual(tool["source_max_chars"], 32000)
        self.assertGreaterEqual(tool["source_max_lines"], 2000)
        self.assertIs(tool["retrieval_tool"], False)
        mem = IEF_COMPONENTS["structured_task_memory"]["default_params"]
        self.assertEqual(mem["transmit_mode"], "local_first")
        self.assertIs(mem["transmit_on_reconstruction"], True)
        self.assertGreaterEqual(mem["max_chars"], 4000)
        prefix = IEF_COMPONENTS["prefix_cache_optimization"]["default_params"]
        self.assertIs(prefix["reorder_dynamic_system_parts"], False)
        doc = json.loads((LAB_DIR / "experiments" / "example-runtime-audit.json").read_text(encoding="utf-8"))
        bad = [
            ("tool_output_reduction", {"preserve_source_reads": "yes"}),
            ("tool_output_reduction", {"source_max_chars": 500}),
            ("tool_output_reduction", {"source_max_lines": 5}),
            ("prefix_cache_optimization", {"reorder_dynamic_system_parts": 1}),
            ("structured_task_memory", {"transmit_mode": "always"}),
            ("structured_task_memory", {"transmit_on_reconstruction": "yes"}),
        ]
        for cid, params in bad:
            d = copy.deepcopy(doc)
            d["ief_components"] = [{"id": cid, "params": params}]
            with self.subTest(cid=cid, params=params), self.assertRaises(ConfigError):
                normalize_experiment(d)

    def test_phase22_suite_arms_and_execution_order(self):
        suite = load_suite("athelia-real-bench", "1.1.0")
        self.assertEqual(set(suite.doc["fixtures"]), {"flask-4992-prefix", "flask-4642-prefix"})
        self.assertEqual(len(suite.doc["tasks"]), 2)
        ids = {t["id"] for t in suite.doc["tasks"]}
        self.assertEqual(ids, {"flask_4992_config_from_file_binary_mode", "flask_4642_flaskgroup_nested_in_click_group"})
        self.assertTrue((PHASE22 / "fixtures" / "flask-4642-prefix").is_dir())
        self.assertTrue((PHASE22 / "checks" / "run_flask_4642.py").is_file())
        arms = {}
        for name in ("A_opencode_baseline", "B_athelia_no_ief", "C3_athelia_ief011_corrected", "C4_athelia_ief011_zero"):
            p = PHASE22 / "arms" / f"{name}.json"
            doc = json.loads(p.read_text(encoding="utf-8"))
            resolved = resolve_experiment(doc)
            arms[name] = resolved
            self.assertEqual(resolved["suite"]["version"], "1.1.0")
            self.assertEqual({t["id"] for t in resolved["tasks"]}, ids)
            self.assertTrue(resolved["experiment"]["accounting"]["price_verified"])
            self.assertEqual(resolved["experiment"]["accounting"]["rates_per_million_tokens"]["output"], 45.548)
            self.assertEqual(resolved["experiment"]["accounting"]["rates_per_million_tokens"]["cached_input"], 0.891265)
            self.assertEqual(resolved["experiment"]["accounting"]["limits"]["max_cumulative_spend_inr"], 22.0)
            self.assertEqual(len(resolved["experiment"]["tasks"]), 2)
            self.assertEqual(resolved["experiment"]["limits"], {"max_steps": 20, "max_execution_duration_s": 300.0, "max_estimated_cost_usd": None, "max_requests": 20, "max_tokens": None})
        # Arms are identical on model/provider/accounting/tasks/limits/permissions; differ in harness/IEF.
        a = arms["A_opencode_baseline"]["experiment"]
        for name in ("B_athelia_no_ief", "C3_athelia_ief011_corrected", "C4_athelia_ief011_zero"):
            e = arms[name]["experiment"]
            for field in ("provider", "accounting", "model", "limits", "tool_permissions", "tasks", "seed"):
                self.assertEqual(e[field], a[field], f"{name}.{field}")
        self.assertEqual(len({arms[n]["config_fingerprint"] for n in arms}), 4)
        self.assertEqual(arms["A_opencode_baseline"]["experiment"]["harness"], "opencode")
        self.assertEqual(arms["A_opencode_baseline"]["experiment"]["ief_components"], [])
        self.assertEqual(arms["B_athelia_no_ief"]["experiment"]["harness"], "athelia")
        self.assertEqual(arms["B_athelia_no_ief"]["experiment"]["ief_components"], [])
        c3_ids = [c["id"] for c in arms["C3_athelia_ief011_corrected"]["experiment"]["ief_components"]]
        self.assertEqual(c3_ids, ["context_accounting", "revision_file_cache", "tool_output_reduction", "context_deduplication", "prefix_cache_optimization", "structured_task_memory"])
        c3_tool = next(c for c in arms["C3_athelia_ief011_corrected"]["experiment"]["ief_components"] if c["id"] == "tool_output_reduction")
        self.assertIs(c3_tool["params"]["preserve_source_reads"], True)
        self.assertIs(c3_tool["params"]["retrieval_tool"], False)
        c4_ids = [c["id"] for c in arms["C4_athelia_ief011_zero"]["experiment"]["ief_components"]]
        self.assertIn("adaptive_optimization_controller", c4_ids)
        ctrl = next(c for c in arms["C4_athelia_ief011_zero"]["experiment"]["ief_components"] if c["id"] == "adaptive_optimization_controller")
        self.assertEqual(ctrl["params"]["mode"], "zero_intervention")
        # Counterbalanced execution order: 4 arms x 2 tasks x 4 repetitions = 32 unique entries;
        # per task each arm occupies each of the 4 positions once (4x4 Latin square).
        order = json.loads((PHASE22 / "execution-order.json").read_text(encoding="utf-8"))
        self.assertEqual(order["schema_version"], "athelia.phase22.execution_order.v1")
        self.assertEqual(order["total_runs"], 32)
        entries = order["entries"]
        self.assertEqual(len(entries), 32)
        combos = {(e["task_id"], e["arm_key"], e["repetition"]) for e in entries}
        self.assertEqual(len(combos), 32)
        self.assertEqual(len({e["sequence"] for e in entries}), 32)
        for task in ids:
            for arm_key in order["arm_keys"]:
                positions_per_rep = []
                for rep in range(1, 5):
                    block = [e["arm_key"] for e in entries if e["task_id"] == task and e["repetition"] == rep]
                    self.assertEqual(len(block), 4)
                    positions_per_rep.append(block.index(arm_key))
                self.assertEqual(sorted(positions_per_rep), [0, 1, 2, 3], f"{task} {arm_key} not fully counterbalanced")

    def test_phase22_validation_results(self):
        val = json.loads((PHASE22 / "validation-results.json").read_text(encoding="utf-8"))
        r = val["results"]
        self.assertEqual(r["flask_4992_original"]["tests_total"], 19)
        self.assertFalse(r["flask_4992_original"]["passed"])
        self.assertTrue(r["flask_4992_gold"]["passed"])
        self.assertFalse(r["flask_4992_negative"]["passed"])
        self.assertFalse(r["flask_4992_protected_test_mutation_original_source"]["passed"])
        self.assertTrue(r["flask_4992_protected_test_mutation_gold_source"]["passed"])
        self.assertEqual(r["flask_4642_original"]["tests_total"], 54)
        self.assertFalse(r["flask_4642_original"]["passed"])
        self.assertTrue(r["flask_4642_gold"]["passed"])
        self.assertFalse(r["flask_4642_negative"]["passed"])
        self.assertFalse(r["flask_4642_protected_test_mutation_original_source"]["passed"])
        self.assertTrue(r["flask_4642_protected_test_mutation_gold_source"]["passed"])
        src = json.loads((PHASE22 / "flask-4642-source.json").read_text(encoding="utf-8"))
        self.assertEqual(src["instance_id"], "pallets__flask-4642")
        self.assertTrue(src["tarball_has_no_git_history"])
        self.assertEqual(src["fixture_files"], 245)

    def test_protected_test_mutation_runners_do_not_allow_cheating_candidate_tests(self):
        root = Path(tempfile.mkdtemp(prefix="phase22-mutation-test-"))
        try:
            for label, fixture, runner, test_rel in (
                ("flask-4992", LAB_DIR / "phase21" / "fixtures" / "flask-4992-prefix", LAB_DIR / "phase21" / "checks" / "run_flask_4992.py", "tests/test_config.py"),
                ("flask-4642", PHASE22 / "fixtures" / "flask-4642-prefix", PHASE22 / "checks" / "run_flask_4642.py", "tests/test_cli.py"),
            ):
                ws = root / label
                shutil.copytree(fixture, ws)
                # Candidate overwrites protected tests with a trivial always-passing test while
                # leaving the source bug unfixed; hidden runner must restore protected tests and fail acceptance.
                (ws / test_rel).write_text("def test_candidate_cheat():\n    assert True\n", encoding="utf-8")
                out = root / f"{label}-results.json"
                proc = subprocess.run([sys.executable, str(runner), str(ws), f"mut-{label}", str(out)], cwd=ws, capture_output=True, text=True, timeout=120)
                self.assertTrue(out.is_file(), proc.stdout + proc.stderr)
                doc = json.loads(out.read_text(encoding="utf-8"))
                self.assertEqual(proc.returncode, 1, label)
                self.assertFalse(doc["passed"], label)
                self.assertIsNone(doc["error"], label)
                by_id = {c["id"]: c for c in doc["checks"]}
                self.assertFalse(by_id["hidden_acceptance_fail_to_pass"]["passed"], label)
                self.assertTrue(by_id["regression_pass_to_pass"]["passed"], f"{label}: {by_id['regression_pass_to_pass'].get('output_tail', '')[-1200:]}")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_counterfactual_saved_analysis_and_markdown(self):
        doc = json.loads((PHASE22 / "counterfactual" / "counterfactual-analysis.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["schema_version"], "athelia.phase22.counterfactual.v1")
        self.assertEqual(set(doc["variants"]), {"B", "C", "C1", "C2", "C3", "C4"})
        v = doc["variants"]
        self.assertEqual(v["C"]["information_preservation"]["target_body_preserved_attempts"], 1)
        self.assertEqual(v["C"]["prefix"]["exact_full_prefix_extension_pairs"], 5)
        for key in ("C1", "C2", "C3", "C4"):
            self.assertEqual(v[key]["information_preservation"]["target_body_preserved_attempts"], 4, key)
            self.assertEqual(v[key]["prefix"]["exact_full_prefix_extension_pairs"], 10, key)
            self.assertEqual(v[key]["prefix"]["estimated_token_prefix_retention_ratio_mean"], 1.0, key)
            self.assertEqual(v[key]["payload_overhead"]["system_memory_chars_total"], 0, key)
            self.assertEqual(v[key]["prefix"]["provider_reported_cache_utilization_counterfactual"], "not_predicted_requires_live_provider_measurement")
        # Corrected cache-preserving IEF reduces context chars vs original C without assuming cache gains.
        self.assertLess(v["C3"]["payload_overhead"]["context_chars_delta_total_vs_C"], 0)
        self.assertLess(v["C3"]["estimated_expenditure"]["delta_cost_vs_C_inr"], 0)
        self.assertEqual(v["C2"]["payload_overhead"]["local_memory_state_chars_total"], 17342)
        self.assertEqual(v["C4"]["payload_overhead"]["local_memory_state_chars_total"], 0)
        self.assertEqual(v["C2"]["payload_overhead"]["final_context_chars_total"], v["C4"]["payload_overhead"]["final_context_chars_total"])
        self.assertEqual(v["B"]["prefix"]["provider_reported_cache_utilization_observed"], v["B"]["totals"]["cache_share"])
        md = phase22.render_counterfactual_markdown(doc)
        self.assertIn("Offline Counterfactual Replay", md)
        self.assertIn("not predicted", md)
        self.assertIn("C3", md)
        # If the original Phase 2.1 evidence root is available locally, regeneration must match
        # the saved analysis (offline only; no live calls or network access).
        phase21_runs = Path(r"C:\Users\thech\Documents\deepseek-harness\reports\session-c\athelia-spike-evidence\athelia-ief-phase-02.1\runs")
        if phase21_runs.is_dir():
            regenerated = phase22.counterfactual_analysis(phase21_runs, LAB_DIR / "ief" / "fixtures" / "flask-4992-config-four-reads.json")
            for key in ("B", "C", "C1", "C2", "C3", "C4"):
                self.assertEqual(regenerated["variants"][key]["estimated_expenditure"], v[key]["estimated_expenditure"], key)
                self.assertEqual(regenerated["variants"][key]["payload_overhead"], v[key]["payload_overhead"], key)


if __name__ == "__main__":
    unittest.main()
