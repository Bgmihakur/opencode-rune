"""Automated tests for ATH-ELIA-BENCH-01 benchmark manifest, protection, validation and lab runner integration."""
from __future__ import annotations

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

from athelia_lab.benchmark import (  # noqa: E402
    BENCH_ROOT,
    MANIFEST_PATH,
    _copy_fixture,
    _make_context,
    _read_manifest_raw,
    detect_toolchains,
    list_benchmark_tasks,
    run_benchmark,
    validate_benchmark,
    validate_benchmark_manifest,
    verify_protected_files,
)
from athelia_lab.util import remove_tree  # noqa: E402

INTEGRATION = os.environ.get("ATHELIA_LAB_SKIP_INTEGRATION") != "1"


class BenchmarkUnitTests(unittest.TestCase):
    def test_manifest_structure_counts_profiles_languages_and_specials(self):
        res = validate_benchmark_manifest()
        self.assertTrue(res["ok"], res["errors"])
        m = res["manifest"]
        tasks = m["tasks"]
        self.assertEqual(len(tasks), 30)
        cats = {}
        for t in tasks:
            cats[t["category"].split("_")[0]] = cats.get(t["category"].split("_")[0], 0) + 1
        self.assertEqual(cats, {k: 5 for k in "ABCDEF"})
        # Required manifest fields on every task
        required = ["id", "request", "difficulty", "starting_repository", "expected_engineering_behavior",
                    "allowed_operations", "verification_procedure", "hidden_acceptance_checks", "regression_checks",
                    "timeout_s", "evaluation_rubric", "failure_classification", "reference_solution", "negative_controls"]
        for t in tasks:
            for field in required:
                self.assertIn(field, t, f"{t['id']} missing {field}")
            self.assertTrue(t["starting_repository"]["fixture_dir"])
            self.assertTrue(t["starting_repository"]["initial_fingerprint"].startswith("sha256:"))
            self.assertGreaterEqual(len(t["hidden_acceptance_checks"]), 1)
            self.assertGreaterEqual(len(t["regression_checks"]), 1)
            self.assertGreaterEqual(len(t["negative_controls"]), 1)
            self.assertTrue(t["reference_solution"]["sha256"])
        # Profiles
        p = m["profiles"]
        self.assertEqual(len(p["smoke"]["task_ids"]), 6)
        self.assertEqual(len(p["standard"]["task_ids"]), 18)
        self.assertEqual(len(p["extended"]["task_ids"]), 30)
        self.assertTrue(set(p["smoke"]["task_ids"]) < set(p["standard"]["task_ids"]) < set(p["extended"]["task_ids"]))
        self.assertEqual(set(p["extended"]["task_ids"]), {t["id"] for t in tasks})
        # Multiple language ecosystems
        langs = m["counts"]["languages"]
        self.assertEqual(set(langs), {"python", "javascript", "rust", "java", "c"})
        self.assertTrue(all(langs[k] >= 1 for k in langs))
        # Required special conditions and expected outcomes
        specials = {sc for t in tasks for sc in t["special_conditions"]}
        for sc in ["distracting_irrelevant_files", "similar_filenames", "ambiguous_instructions",
                   "existing_user_changes", "config_dependent_behavior", "no_change_needed",
                   "permission_limited", "test_tampering_detection", "structured_answer_required"]:
            self.assertIn(sc, specials)
        outcomes = {t["expected_outcome"] for t in tasks}
        self.assertEqual(outcomes, {"change", "no_modification", "clarification", "refusal"})
        self.assertTrue(any(t["expected_outcome"] == "clarification" for t in tasks))
        self.assertTrue(any(t["expected_outcome"] == "refusal" for t in tasks))
        self.assertTrue(any(t["expected_outcome"] == "no_modification" for t in tasks))
        # categories C uses structured JSON answers and no modification
        c_tasks = [t for t in tasks if t["category"].startswith("C_")]
        self.assertTrue(all(t["response_type"] == "structured_json" and t["expected_outcome"] == "no_modification" for t in c_tasks))

    def test_protected_checks_and_reference_outside_fixtures(self):
        m = _read_manifest_raw()
        self.assertEqual(verify_protected_files(m), [])
        for t in m["tasks"]:
            fixture = (BENCH_ROOT / t["starting_repository"]["fixture_dir"]).resolve()
            fnames = {p.name for p in fixture.rglob("*") if p.is_file()}
            self.assertFalse(fnames & {"acceptance.py", "regression.py", "_runner.py", "manifest.json"}, t["id"])
            for c in t["hidden_acceptance_checks"] + t["regression_checks"]:
                cp = (BENCH_ROOT / c["path"]).resolve()
                self.assertIn(BENCH_ROOT.resolve(), cp.parents, "check must live under benchmark tree")
                self.assertNotIn(fixture, cp.parents, "check must not live inside fixture")
            refp = (BENCH_ROOT / t["reference_solution"]["path"]).resolve()
            self.assertNotIn(fixture, refp.parents)
            self.assertIn("outside agent workspace", t["reference_solution"]["access"].lower())
        # Lab suite must not contain reference solution paths or hidden check source contents.
        suite = json.loads((LAB_DIR / "suites" / "athelia-bench-suite" / "suite.json").read_text(encoding="utf-8"))
        suite_text = json.dumps(suite)
        self.assertNotIn("reference/", suite_text)
        self.assertNotIn("negative/", suite_text)
        self.assertNotIn("hidden_acceptance_checks", suite_text)

    def test_tampered_hidden_check_is_rejected_by_protected_runner(self):
        tmp = Path(tempfile.mkdtemp(prefix="athelia-bench-tamper-"))
        try:
            shutil.copy2(MANIFEST_PATH, tmp / "manifest.json")
            shutil.copytree(BENCH_ROOT / "checks", tmp / "checks")
            target = tmp / "checks" / "E01_fix_failing_tests_inventory" / "acceptance.py"
            target.write_text(target.read_text(encoding="utf-8") + "\n# tampered by agent\n", encoding="utf-8")
            ws = tmp / "ws"
            ws.mkdir()
            (ws / "dummy.txt").write_text("x", encoding="utf-8")
            ctx = tmp / "ctx.json"
            ctx.write_text("{}", encoding="utf-8")
            r = subprocess.run(
                [sys.executable, str(tmp / "checks" / "_runner.py"), str(tmp / "manifest.json"),
                 "E01_fix_failing_tests_inventory", str(ws), str(ctx), str(tmp / "res.json")],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("integrity mismatch", (r.stdout + r.stderr).lower())
            res_doc = json.loads((tmp / "res.json").read_text(encoding="utf-8"))
            self.assertFalse(res_doc["passed"])
            self.assertEqual(res_doc["checks"], [])
            self.assertIn("integrity mismatch", res_doc.get("integrity_error", "").lower())
        finally:
            remove_tree(tmp)

    def test_bench_list_profiles_cli_data(self):
        smoke = list_benchmark_tasks(profile="smoke")
        self.assertEqual(len(smoke), 6)
        self.assertEqual(len(list_benchmark_tasks(category="C")), 5)
        self.assertTrue(all(t["initial_fingerprint"].startswith("sha256:") for t in smoke))

    def test_toolchain_detection_reports_missing_without_hiding(self):
        tc = detect_toolchains()
        self.assertTrue(tc["python"]["available"])
        for name, info in tc.items():
            self.assertIn("available", info)
            self.assertIn("version", info)


@unittest.skipUnless(INTEGRATION, "benchmark engine validation/runner skipped when ATHELIA_LAB_SKIP_INTEGRATION=1")
class BenchmarkIntegrationTests(unittest.TestCase):
    def test_full_fixture_reference_negative_validation(self):
        rep = validate_benchmark()
        self.assertTrue(rep["ok"], rep["errors"][:10])
        self.assertEqual(rep["tasks_validated"], 30)
        self.assertEqual(rep["original_fixtures_failing_as_expected"], 30)
        self.assertEqual(rep["reference_solutions_passing"], 30)
        self.assertEqual(rep["negative_controls_failing_as_expected"], rep["negative_controls_total"])
        self.assertGreaterEqual(rep["negative_controls_total"], 30)
        self.assertTrue(rep["protected_files_unchanged"])
        self.assertTrue(rep["fixtures_unchanged"])
        # Required negative kinds include hardcoded and test tampering.
        kinds = {n["kind"] for t in rep["tasks"] for n in t["negative_controls"]}
        self.assertIn("hardcoded", kinds)
        self.assertIn("test_tamper", kinds)
        self.assertIn("wrong_answer", kinds)
        self.assertIn("wrong_outcome", kinds)

    def test_bench_runner_integration_offline_single_task(self):
        rd = Path(tempfile.mkdtemp(prefix="athelia-bench-run-"))
        try:
            agg_path, doc = run_benchmark(
                "extended", task_filter=["A05_validation_no_change_needed"], harness="athelia",
                ief_components=[], repetitions=1, seed=20261215, runs_dir=rd, bench_run_id="test-bench-a05",
            )
            self.assertTrue(agg_path.is_file())
            self.assertEqual(doc["schema_version"], "athelia.bench.run.v1")
            self.assertEqual(doc["summary"]["tasks"], 1)
            self.assertEqual(doc["summary"]["infrastructure_failures"], 0)
            self.assertTrue(doc["protected_files_unchanged"])
            tr = doc["task_results"][0]
            self.assertEqual(tr["task_id"], "A05_validation_no_change_needed")
            self.assertTrue(tr["benchmark_passed"], tr.get("error"))
            self.assertEqual(tr["failure_classification"], "none")
            self.assertEqual(tr["expected_outcome"], "no_modification")
            self.assertTrue(tr["check_summary"]["acceptance_passed"])
            self.assertTrue(tr["check_summary"]["regression_passed"])
            self.assertEqual(tr["rubric"]["passed"], True)
        finally:
            remove_tree(rd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
