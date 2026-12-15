"""End-to-end offline integration tests for the Athelia laboratory.

Uses the real local OpenCode 2.4.2 server, the Athelia runtime plugin (for Athelia modes),
the optional experimental IEF plugin (only for IEF modes), and the deterministic loopback
scripted mock. No live provider traffic and no spend.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

LAB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB_DIR))

from athelia_lab import LAB_ROOT  # noqa: E402
from athelia_lab.config import load_experiment_document, load_suite, resolve_experiment  # noqa: E402
from athelia_lab.runner import LabRunner, prepare_trial_workspace, resume_run, run_experiment  # noqa: E402
from athelia_lab.storage import (  # noqa: E402
    build_comparison,
    build_summary,
    collect_trials,
    export_run,
    load_run,
    load_trial_result,
    trial_dir,
)
from athelia_lab.util import kill_tree, remove_tree, sha256_file, tree_digest  # noqa: E402

INTEGRATION = os.environ.get("ATHELIA_LAB_SKIP_INTEGRATION") != "1"


def load_doc(name: str) -> dict:
    _, doc = load_experiment_document(name)
    return copy.deepcopy(doc)


@unittest.skipUnless(INTEGRATION, "integration tests disabled via ATHELIA_LAB_SKIP_INTEGRATION=1")
class LabIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="athelia-lab-it-"))
        cls.runs = cls.root / "runs"
        suite = load_suite("pricing-suite", "1.0.0")
        cls.fixture_expected = suite.fixture_digests["pricing_repo-r1"]
        cls.fixture_root = LAB_ROOT / "fixtures" / "pricing_repo-r1"

    @classmethod
    def tearDownClass(cls):
        remove_tree(cls.root)

    # ---- test 1: baseline vs runtime, success/failed verification/tool failure, compare ----
    def test_01_baseline_vs_runtime_and_compare(self):
        base = load_doc("example-baseline-pricing")
        rt = load_doc("example-runtime-pricing")
        ra, sa = run_experiment(base, runs_dir=self.runs, run_id="it-baseline")
        rb, sb = run_experiment(rt, runs_dir=self.runs, run_id="it-runtime")
        self.assertEqual(sa["completed_trials"], 3)
        self.assertEqual(sb["completed_trials"], 3)
        self.assertEqual(sa["counts"]["success"], 1)
        self.assertEqual(sa["counts"]["failed_verification"], 1)
        self.assertEqual(sa["counts"]["tool_failure"], 1)
        self.assertEqual(sa["failures"], {"agent": 2, "infrastructure": 0})
        self.assertEqual(sb["counts"], sa["counts"])
        self.assertEqual(sb["failures"], {"agent": 2, "infrastructure": 0})
        self.assertEqual(sb["runtime_verified_trials"], 1)

        doc_a, doc_b = load_run(ra), load_run(rb)
        trials_a = collect_trials(ra, doc_a)
        trials_b = collect_trials(rb, doc_b)
        by_a = {t["task_id"]: t for t in trials_a}
        by_b = {t["task_id"]: t for t in trials_b}
        self.assertEqual(by_a["pricing_tax_fix"]["classification"], "success")
        self.assertEqual(by_a["pricing_tax_wrong"]["classification"], "failed_verification")
        self.assertEqual(by_a["failing_tool_task"]["classification"], "tool_failure")
        self.assertEqual(by_b["pricing_tax_fix"]["classification"], "success")
        self.assertEqual(by_b["pricing_tax_wrong"]["classification"], "failed_verification")
        self.assertEqual(by_b["failing_tool_task"]["classification"], "tool_failure")
        # Runtime evidence
        self.assertEqual(by_b["pricing_tax_fix"]["verification"]["runtime_task_state"], "verified")
        self.assertTrue(by_b["pricing_tax_fix"]["verification"]["checksPassed"])
        self.assertEqual(by_b["pricing_tax_wrong"]["verification"]["runtime_task_state"], "failed")
        self.assertFalse(by_b["pricing_tax_wrong"]["verification"]["checksPassed"])
        self.assertEqual(by_b["pricing_tax_wrong"]["verification"]["acceptanceSatisfied"], False)
        self.assertTrue(by_a["pricing_tax_fix"]["acceptance"]["passed"])
        self.assertFalse(by_a["pricing_tax_wrong"]["acceptance"]["passed"])
        # Baseline has no runtime verification state
        self.assertIsNone(by_a["pricing_tax_fix"]["verification"]["runtime_task_state"])
        # Workspace changes/diff recorded; workspaces cleaned; fixture preserved
        fix_a = by_a["pricing_tax_fix"]
        self.assertEqual(fix_a["workspace"]["changes"]["modified"], ["pricing.py"])
        self.assertIn("DEFAULT_TAX_RATE", fix_a["workspace"]["changes"]["patch"])
        self.assertTrue(fix_a["workspace"]["final"]["tree_digest"])
        self.assertFalse(fix_a["workspace"]["kept"])
        self.assertFalse(by_b["pricing_tax_fix"]["workspace"]["kept"])
        self.assertFalse((ra / "workspaces" / fix_a["trial_id"]).exists())
        self.assertEqual(by_a["pricing_tax_wrong"]["workspace"]["changes"]["modified"], ["pricing.py"])
        self.assertEqual(by_b["failing_tool_task"]["measurements"]["tool_operations"][0]["status"], "error")
        self.assertEqual(tree_digest(self.fixture_root), self.fixture_expected.split(":", 1)[1])
        # Runtime artifacts sanitized + present
        art_files = by_b["pricing_tax_fix"]["artifacts"]["files"]
        for name in ("journal.jsonl", "recovery.json", "state.json", "mock-requests.jsonl"):
            self.assertIn(name, art_files)
        self.assertTrue((trial_dir(rb, by_b["pricing_tax_fix"]["trial_id"]) / "artifacts" / "journal.jsonl").is_file())
        self.assertEqual(by_a["pricing_tax_fix"]["artifacts"]["files"].keys() >= {"mock-requests.jsonl"}, True)
        # Every trial has model-step, tool-op and usage measurements with schema/provenance
        for t in trials_a + trials_b:
            self.assertTrue(t["measurements"]["model_steps"])
            self.assertTrue(t["measurements"]["usage"]["cost_usd"] > 0)
            self.assertTrue(t["reproducibility_digest"])
            self.assertEqual(t["acceptance"]["ran"], True)
        cmp = build_comparison(doc_a, sa, doc_b, sb)
        self.assertTrue(cmp["offline_mock_only"])
        self.assertEqual(cmp["metrics"]["success"], 1)
        self.assertEqual(cmp["metrics_b"]["success"], 1)
        self.assertEqual(cmp["metrics_b"]["runtime_verified_trials"], 1)
        self.assertEqual(cmp["metrics"]["runtime_verified_trials"], 0)
        self.assertEqual(set(cmp["per_task"].keys()), {"pricing_tax_fix", "pricing_tax_wrong", "failing_tool_task"})
        self.assertEqual(cmp["a"]["mode"], "baseline")
        self.assertEqual(cmp["b"]["mode"], "athelia_runtime")
        # Export works
        bundle = json.loads(export_run(rb, "json"))
        self.assertEqual(len(bundle["trials"]), 3)

    # ---- test 2: IEF modes, individual and combined components, measurable effect ----
    def test_02_ief_modes_and_combined_components(self):
        audit = load_doc("example-runtime-audit")
        compacted = load_doc("example-runtime-audit-compacted")
        combined = load_doc("example-runtime-combined")
        r_audit, s_audit = run_experiment(audit, runs_dir=self.runs, run_id="it-audit")
        r_comp, s_comp = run_experiment(compacted, runs_dir=self.runs, run_id="it-audit-compacted")
        t_audit = collect_trials(r_audit, load_run(r_audit))[0]
        t_comp = collect_trials(r_comp, load_run(r_comp))[0]
        self.assertEqual(t_audit["classification"], "success")
        self.assertEqual(t_comp["classification"], "success")
        self.assertEqual(t_audit["verification"]["runtime_task_state"], "verified")
        self.assertEqual(t_comp["verification"]["runtime_task_state"], "verified")
        self.assertEqual(t_audit["mode"], "athelia_runtime")
        self.assertEqual(t_comp["mode"], "athelia_ief[tool_output_compaction]")
        self.assertEqual(t_audit["measurements"]["ief"]["components"], [])
        self.assertEqual(t_audit["measurements"]["ief"]["events"], [])
        self.assertTrue(t_comp["measurements"]["ief"]["ready"])
        ief_sum = t_comp["measurements"]["ief"]["summary"]
        self.assertGreaterEqual(ief_sum["compaction_saved_chars"], 60000)
        self.assertGreaterEqual(ief_sum["event_counts"].get("tool_output.compacted", 0), 2)
        self.assertLess(t_comp["measurements"]["usage"]["input_tokens"], t_audit["measurements"]["usage"]["input_tokens"])
        cmp = build_comparison(load_run(r_audit), s_audit, load_run(r_comp), s_comp)
        self.assertLess(cmp["metrics_b"]["input_tokens"], cmp["metrics"]["input_tokens"])
        self.assertLess(cmp["deltas"]["input_tokens"]["delta"], 0)
        self.assertEqual(cmp["metrics_b"]["ief_compaction_saved_chars"], ief_sum["compaction_saved_chars"])
        # Combined components: compaction + dedup + adaptive effort (+ failure hint on failing task)
        r_comb, s_comb = run_experiment(combined, runs_dir=self.runs, run_id="it-combined")
        self.assertEqual(s_comb["completed_trials"], 2)
        self.assertEqual(s_comb["counts"]["success"], 1)
        self.assertEqual(s_comb["counts"]["tool_failure"], 1)
        t_by_task = {t["task_id"]: t for t in collect_trials(r_comb, load_run(r_comb))}
        audit_t = t_by_task["pricing_audit"]
        fail_t = t_by_task["failing_tool_task"]
        self.assertEqual(audit_t["classification"], "success")
        self.assertEqual(fail_t["classification"], "tool_failure")
        ief_audit = audit_t["measurements"]["ief"]
        events_audit = [e["event"] for e in ief_audit["events"]]
        self.assertIn("observation.dedup", events_audit)
        self.assertIn("adaptive_effort.selected", events_audit)
        self.assertGreaterEqual(ief_audit["summary"]["dedup_saved_chars"], 30000)
        self.assertGreaterEqual(ief_audit["summary"]["compaction_saved_chars"], 30000)
        self.assertEqual(ief_audit["summary"]["components"], ["tool_output_compaction", "observation_dedup", "adaptive_effort", "failure_hint"])
        efforts = [r.get("reasoning_effort") for r in audit_t["measurements"]["mock_requests"]]
        self.assertEqual(efforts[0], "low")
        self.assertIn("high", efforts)
        self.assertEqual(len(efforts), len(audit_t["measurements"]["model_steps"]))
        # Failing tool task: failure observed + hint injected + escalated effort on next request
        ief_fail = fail_t["measurements"]["ief"]
        ev_names = [e["event"] for e in ief_fail["events"]]
        self.assertIn("failure.observed", ev_names)
        self.assertIn("failure_hint.injected", ev_names)
        self.assertEqual(ief_fail["summary"]["failure_hints_injected"], 1)
        fail_efforts = [r.get("reasoning_effort") for r in fail_t["measurements"]["mock_requests"]]
        self.assertEqual(fail_efforts, ["low", "high"])
        # Artifacts include ief telemetry only where IEF enabled
        self.assertTrue((trial_dir(r_comb, audit_t["trial_id"]) / "artifacts" / "ief.jsonl").is_file())
        self.assertNotIn("ief.jsonl", t_audit["artifacts"]["files"])

    # ---- test 3: interrupted task and budget exhaustion ----
    def test_03_interrupted_and_budget_exhausted(self):
        doc = load_doc("example-interrupted")
        r_int, s_int = run_experiment(doc, runs_dir=self.runs, run_id="it-interrupted")
        t_int = collect_trials(r_int, load_run(r_int))[0]
        self.assertEqual(t_int["classification"], "interrupted")
        self.assertEqual(t_int["failure_category"], "agent")
        self.assertEqual(t_int["execution"]["limit_triggered"], "max_execution_duration")
        self.assertTrue(t_int["execution"]["interrupted_by_lab"])
        self.assertEqual(t_int["verification"]["runtime_task_state"], "interrupted")
        self.assertFalse(t_int["acceptance"]["passed"])
        self.assertFalse((self.runs / "it-interrupted" / "workspaces" / t_int["trial_id"]).exists())
        self.assertFalse(t_int["workspace"]["kept"])
        self.assertTrue(t_int["measurements"]["runtime_cancel_tree_killed"])
        self.assertEqual(t_int["measurements"]["runtime_cancel_tree_killed"][0]["event"], "cancel.tree_killed")
        # No orphaned long-check process with the trial marker remains.
        if os.name == "nt":
            ps = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -like '*athelia-lab-" + t_int["trial_id"] + "*' } | Select-Object -ExpandProperty ProcessId"],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(ps.stdout.strip(), "", f"orphaned long-check process: {ps.stdout!r}")
        self.assertEqual(s_int["failures"], {"agent": 1, "infrastructure": 0})

        doc_b = load_doc("example-budget-exhausted")
        r_b, s_b = run_experiment(doc_b, runs_dir=self.runs, run_id="it-budget")
        t_b = collect_trials(r_b, load_run(r_b))[0]
        self.assertEqual(t_b["classification"], "budget_exhausted")
        self.assertEqual(t_b["failure_category"], "agent")
        self.assertEqual(t_b["execution"]["limit_triggered"], "runtime_budget_exceeded")
        self.assertEqual(t_b["verification"]["runtime_task_state"], "blocked")
        self.assertTrue(t_b["measurements"]["runtime_budget_events"])
        self.assertGreaterEqual(t_b["measurements"]["runtime_journal_event_counts"].get("budget.exceeded", 0), 1)
        self.assertEqual(len(t_b["measurements"]["model_steps"]), 2)
        self.assertEqual(len(t_b["measurements"]["mock_requests"]), 2)
        acc_criteria = [c for c in t_b["evaluation"]["criteria"] if c["type"] == "limits_respected"][0]
        self.assertFalse(acc_criteria["passed"])
        self.assertFalse(t_b["acceptance"]["passed"])
        self.assertFalse((self.runs / "it-budget" / "workspaces" / t_b["trial_id"]).exists())

    # ---- test 4: reproducibility across repeated runs + safe resume after abrupt kill ----
    def test_04_reproducibility_and_safe_resume(self):
        doc = load_doc("example-reproducibility")
        r1, s1 = run_experiment(doc, runs_dir=self.runs, run_id="it-repro1")
        t1s = collect_trials(r1, load_run(r1))
        self.assertEqual(len(t1s), 2)
        self.assertEqual([t["classification"] for t in t1s], ["success", "success"])
        self.assertEqual(t1s[0]["reproducibility_digest"], t1s[1]["reproducibility_digest"])
        self.assertEqual(t1s[0]["workspace"]["final"]["tree_digest"], t1s[1]["workspace"]["final"]["tree_digest"])
        self.assertIs(s1["reproducibility"]["consistent"], True)
        r2, _ = run_experiment(doc, runs_dir=self.runs, run_id="it-repro2", repetitions_override=1)
        t2 = collect_trials(r2, load_run(r2))[0]
        self.assertEqual(t2["reproducibility_digest"], t1s[0]["reproducibility_digest"])
        self.assertEqual(t2["workspace"]["final"]["tree_digest"], t1s[0]["workspace"]["final"]["tree_digest"])
        self.assertEqual([t["classification"] for t in collect_trials(r2, load_run(r2))], ["success"])

        # Safe resume after abruptly killing the runner mid-experiment.
        resume_doc = load_doc("example-baseline-pricing")
        resume_doc["id"] = "it-resume-experiment"
        resume_doc["tasks"] = ["pricing_tax_fix", "pricing_audit"]
        resume_doc["repetitions"] = 1
        exp_path = self.root / "resume-experiment.json"
        exp_path.write_text(json.dumps(resume_doc, indent=2), encoding="utf-8")
        run_id = "it-resume"
        proc = subprocess.Popen(
            [sys.executable, str(LAB_DIR / "lab.py"), "run", str(exp_path), "--runs-dir", str(self.runs), "--run-id", run_id],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        run_dir = self.runs / run_id
        first_id = "t000-pricing_tax_fix-r1"
        second_id = "t001-pricing_audit-r1"
        deadline = time.time() + 60
        first_path = run_dir / "trials" / first_id / "trial.json"
        while time.time() < deadline and not first_path.is_file():
            time.sleep(0.05)
        self.assertTrue(first_path.is_file(), "first trial did not complete before timeout")
        # Kill the runner process tree while the second trial is in flight.
        kill_tree(proc.pid)
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        time.sleep(0.4)
        first_bytes = first_path.read_bytes()
        run_doc = load_run(run_dir)
        self.assertEqual(run_doc["status"], "running")
        self.assertEqual(len(collect_trials(run_dir, run_doc)), 1)
        # If a partial/corrupt second trial.json exists from the kill, keep it torn; ensure a torn file exists.
        second_trial = trial_dir(run_dir, second_id)
        second_trial.mkdir(parents=True, exist_ok=True)
        if not (second_trial / "trial.json").exists():
            (second_trial / "trial.json").write_text('{"trial_id": "t001-pricing_audit-r1", "partial": ', encoding="utf-8")
        self.assertIsNone(load_trial_result(run_dir, second_id, run_doc["trial_keys"][second_id]))
        resumed_dir, resumed_summary = resume_run(run_id, runs_dir=self.runs)
        self.assertEqual(resumed_dir.resolve(), run_dir.resolve())
        self.assertEqual(resumed_summary["status"], "completed")
        self.assertEqual(resumed_summary["completed_trials"], 2)
        self.assertEqual(resumed_summary["counts"]["success"], 2)
        self.assertEqual(first_path.read_bytes(), first_bytes, "completed first trial was modified/re-executed on resume")
        released = load_trial_result(run_dir, second_id, run_doc["trial_keys"][second_id])
        self.assertIsNotNone(released)
        self.assertEqual(released["classification"], "success")
        # Corrupt former trial dir was quarantined, not silently dropped.
        self.assertTrue(any(p.name.startswith(second_id + ".corrupt-") for p in (run_dir / "trials").iterdir()))
        self.assertFalse((run_dir / "run.lock").exists())
        self.assertFalse((run_dir / "workspaces" / first_id).exists())
        self.assertFalse((run_dir / "workspaces" / second_id).exists())
        # Trial order / keys remain stable and plan not edited
        self.assertEqual([p["trial_id"] for p in load_run(run_dir)["plan"]], [first_id, second_id])
        self.assertEqual(tree_digest(self.fixture_root), self.fixture_expected.split(":", 1)[1])

    # ---- test 5: infrastructure failure isolated from unrelated trials ----
    def test_05_infrastructure_failure_isolated(self):
        doc = load_doc("example-runtime-pricing")
        doc["tasks"] = ["pricing_tax_fix", "failing_tool_task"]
        real_prepare = prepare_trial_workspace

        def flaky_prepare(fixture_root, workspace, task):
            if task["id"] == "failing_tool_task":
                raise OSError("simulated workspace provisioning failure")
            return real_prepare(fixture_root, workspace, task)

        with mock.patch("athelia_lab.runner.prepare_trial_workspace", side_effect=flaky_prepare):
            run_dir, summary = run_experiment(doc, runs_dir=self.runs, run_id="it-infra")
        self.assertEqual(summary["status"], "completed_with_infrastructure_errors")
        self.assertEqual(summary["counts"]["success"], 1)
        self.assertEqual(summary["counts"]["infra_error"], 1)
        self.assertEqual(summary["failures"], {"agent": 0, "infrastructure": 1})
        trials = {t["task_id"]: t for t in collect_trials(run_dir, load_run(run_dir))}
        self.assertEqual(trials["pricing_tax_fix"]["classification"], "success")
        self.assertEqual(trials["pricing_tax_fix"]["failure_category"], "none")
        inf = trials["failing_tool_task"]
        self.assertEqual(inf["classification"], "infra_error")
        self.assertEqual(inf["failure_category"], "infrastructure")
        self.assertIn("simulated workspace provisioning failure", inf["infra_error"])
        self.assertFalse(inf["evaluation"]["passed"])
        self.assertIn("OSError", inf["infra_error"])
        # Infrastructure failure did not stop the unrelated trial or corrupt the fixture.
        self.assertEqual(tree_digest(self.fixture_root), self.fixture_expected.split(":", 1)[1])
        # Export records infra error separately.
        csv_text = export_run(run_dir, "csv")
        self.assertIn("infra_error", csv_text)
        self.assertIn("infrastructure", csv_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
