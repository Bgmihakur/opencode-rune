"""Fast unit tests for the Athelia laboratory (no engine processes, no network)."""
from __future__ import annotations

import copy
import csv
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB_DIR))

from athelia_lab import COMPARISON_SCHEMA, LAB_VERSION, SUMMARY_SCHEMA, TRIAL_SCHEMA  # noqa: E402
from athelia_lab.config import (  # noqa: E402
    ConfigError,
    ensure_provider_authorized,
    list_experiments,
    list_tasks,
    load_experiment_document,
    load_suite,
    load_suite_file,
    normalize_experiment,
    resolve_experiment,
)
from athelia_lab.engine import build_provider_config  # noqa: E402
from athelia_lab.runner import run_experiment  # noqa: E402
from athelia_lab.grader import (  # noqa: E402
    changed_files_summary,
    evaluate_criteria,
    finalize_acceptance,
    run_acceptance,
    substitute_placeholders,
)
from athelia_lab.runner import (  # noqa: E402
    LabRunner,
    classify_trial,
    make_reproducibility_digest,
    sanitize_mock_requests,
    summarize_ief,
)
from athelia_lab.storage import (  # noqa: E402
    RunLock,
    StorageError,
    build_comparison,
    build_plan,
    build_summary,
    collect_trials,
    create_run,
    default_runs_dir,
    export_run,
    format_comparison_text,
    format_summary_text,
    load_run,
    load_trial_result,
    quarantine_trial_dir,
    resolve_run_dir,
    save_run,
    trial_dir,
    write_summary,
    write_trial_result,
)
from athelia_lab.util import (  # noqa: E402
    Redactor,
    snapshot_workspace,
    stable_json,
    tree_digest,
)

EXAMPLES = LAB_DIR / "experiments"


def example_doc(name: str) -> dict:
    path, doc = load_experiment_document(name)
    return copy.deepcopy(doc)


class ConfigTests(unittest.TestCase):
    def test_examples_validate_and_modes_are_distinct(self):
        exps = list_experiments()
        self.assertTrue(exps)
        self.assertTrue(all("error" not in e for e in exps), [e for e in exps if "error" in e])
        by_id = {e["id"]: e for e in exps}
        self.assertEqual(by_id["example-baseline-pricing"]["mode"], "baseline")
        self.assertEqual(by_id["example-runtime-pricing"]["mode"], "athelia_runtime")
        self.assertEqual(by_id["example-runtime-audit-compacted"]["mode"], "athelia_ief[tool_output_compaction]")
        self.assertIn("adaptive_effort", by_id["example-runtime-combined"]["ief_components"])
        # Baseline and runtime have identical tasks/model/suite; only harness differs.
        b = resolve_experiment(example_doc("example-baseline-pricing"))
        r = resolve_experiment(example_doc("example-runtime-pricing"))
        self.assertEqual([t["id"] for t in b["tasks"]], [t["id"] for t in r["tasks"]])
        self.assertEqual(b["experiment"]["model"], r["experiment"]["model"])
        self.assertEqual(b["suite_digest"], r["suite_digest"])
        self.assertNotEqual(b["config_fingerprint"], r["config_fingerprint"])
        # Same resolution is deterministic.
        r2 = resolve_experiment(example_doc("example-runtime-pricing"))
        self.assertEqual(r["config_fingerprint"], r2["config_fingerprint"])
        self.assertEqual(r["fixture_digest"], "sha256:976546331b5ed89a9691f239326a663614625eee1e332716b7785c4b918b176a")

    def test_task_filter_and_repetition_override(self):
        doc = example_doc("example-baseline-pricing")
        base = resolve_experiment(doc)
        filtered = resolve_experiment(doc, task_filter=["pricing_tax_wrong"])
        self.assertEqual([t["id"] for t in filtered["tasks"]], ["pricing_tax_wrong"])
        self.assertNotEqual(base["config_fingerprint"], filtered["config_fingerprint"])
        rep2 = resolve_experiment(doc, repetitions_override=2)
        self.assertEqual(rep2["experiment"]["repetitions"], 2)
        self.assertEqual(len(build_plan(rep2)), 6)
        self.assertNotEqual(base["config_fingerprint"], rep2["config_fingerprint"])
        with self.assertRaises(ConfigError):
            resolve_experiment(doc, task_filter=["pricing_audit"])  # not enabled in this experiment
        with self.assertRaises(ConfigError):
            resolve_experiment(doc, task_filter=["does_not_exist"])
        with self.assertRaises(ConfigError):
            resolve_experiment(doc, repetitions_override=0)

    def test_live_provider_refused(self):
        doc = example_doc("example-runtime-audit")
        doc["provider"]["id"] = "openai"
        with self.assertRaises(ConfigError) as cm:
            normalize_experiment(doc)
        self.assertIn("provider.id must be 'mock'", str(cm.exception))
        doc = example_doc("example-runtime-audit")
        doc["provider"]["route"] = "https://api.example.com/v1"
        with self.assertRaises(ConfigError):
            normalize_experiment(doc)

    def test_harness_and_ief_mode_rules(self):
        baseline = example_doc("example-baseline-pricing")
        baseline["ief_components"] = ["tool_output_compaction"]
        with self.assertRaises(ConfigError):
            normalize_experiment(baseline)
        doc = example_doc("example-runtime-audit-compacted")
        doc["harness"] = "opencode"
        with self.assertRaises(ConfigError):
            normalize_experiment(doc)
        doc = example_doc("example-runtime-audit")
        doc["ief_components"] = ["unknown_component"]
        with self.assertRaises(ConfigError):
            normalize_experiment(doc)
        doc = example_doc("example-runtime-audit")
        doc["ief_components"] = ["tool_output_compaction", "tool_output_compaction"]
        with self.assertRaises(ConfigError):
            normalize_experiment(doc)
        doc = example_doc("example-runtime-audit-compacted")
        doc["ief_components"][0]["params"]["max_chars"] = 10
        with self.assertRaises(ConfigError):
            normalize_experiment(doc)

    def test_bad_fields_rejected(self):
        mutations = [
            lambda d: d.__setitem__("harness_revision", "other-lab"),
            lambda d: d["model"].__setitem__("variant", "ultra"),
            lambda d: d["model"]["reasoning"].__setitem__("effort", "high"),
            lambda d: d["model"]["context"].__setitem__("instructions", ["../escape.txt"]),
            lambda d: d["limits"].__setitem__("max_steps", 0),
            lambda d: d["limits"].__setitem__("max_estimated_cost_usd", 0),
            lambda d: d.__setitem__("repository_fixture_revision", "other-fixture"),
            lambda d: d.__setitem__("task_suite_version", "9.9.9"),
            lambda d: d.__setitem__("tasks", ["nope"]),
            lambda d: d["evaluation"]["criteria"][0].__setitem__("type", "magic"),
            lambda d: d["tool_permissions"].__setitem__("require_approval", ["network"]),
            lambda d: d.__setitem__("seed", "not-an-int"),
            lambda d: d["retention"].__setitem__("max_string_chars", 10),
        ]
        for i, mutate in enumerate(mutations):
            doc = example_doc("example-runtime-audit")
            mutate(doc)
            with self.subTest(i=i), self.assertRaises(ConfigError):
                resolve_experiment(doc)

    def test_fixture_digest_pin_detects_tampering(self):
        suite = load_suite("pricing-suite", "1.0.0")
        self.assertEqual(len(suite.doc["tasks"]), 6)
        tmp = Path(tempfile.mkdtemp(prefix="athelia-lab-suite-"))
        try:
            doc = copy.deepcopy(suite.doc)
            doc["fixtures"]["pricing_repo-r1"]["digest"] = "sha256:" + "0" * 64
            p = tmp / "suite.json"
            p.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaises(ConfigError) as cm:
                load_suite_file(p)
            self.assertIn("digest mismatch", str(cm.exception))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _live_doc(self):
        doc = example_doc("example-runtime-audit")
        doc["provider"] = {
            "id": "openai-compatible", "route": "openai-compatible-v1",
            "base_url": "https://api.example.invalid/v1", "api_key_env": "ATHELIA_TEST_LIVE_API_KEY",
        }
        doc["model"]["id"] = "example-model-1"
        doc["model"]["cost"] = {
            "input_usd_per_million": 1.5, "output_usd_per_million": 3.0,
            "cache_read_usd_per_million": 0.15, "cache_write_usd_per_million": 1.2,
        }
        return doc

    def test_live_provider_schema_authorization_gate_and_env_placeholder(self):
        # Schema accepts an authorized-later openai-compatible provider definition.
        resolved = resolve_experiment(self._live_doc())
        exp = resolved["experiment"]
        self.assertEqual(exp["provider"]["id"], "openai-compatible")
        self.assertEqual(exp["provider"]["route"], "openai-compatible-v1")
        self.assertEqual(exp["model"]["cost"]["input_usd_per_million"], 1.5)
        self.assertEqual(exp["model"]["context"]["max_context_tokens"], 128000)
        # Default build refuses execution without the separate authorization gate and credentials.
        saved = {k: os.environ.pop(k, None) for k in ("ATHELIA_LAB_ALLOW_LIVE", "ATHELIA_TEST_LIVE_API_KEY")}
        try:
            with self.assertRaises(ConfigError) as cm:
                ensure_provider_authorized(exp)
            self.assertIn("separate authorization", str(cm.exception))
            tmp = Path(tempfile.mkdtemp(prefix="athelia-lab-live-refuse-"))
            try:
                with self.assertRaises(ConfigError):
                    run_experiment(self._live_doc(), runs_dir=tmp, run_id="must-not-run")
                self.assertFalse((tmp / "must-not-run").exists())
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            os.environ["ATHELIA_LAB_ALLOW_LIVE"] = "1"
            with self.assertRaises(ConfigError) as cm:
                ensure_provider_authorized(exp)
            self.assertIn("credentials missing", str(cm.exception))
            dummy_key = "live-dummy-secret-value-4711"
            os.environ["ATHELIA_TEST_LIVE_API_KEY"] = dummy_key
            ensure_provider_authorized(exp)  # authorized gate + credential present
            provider_id, entry = build_provider_config(exp, 9999)
            self.assertEqual(provider_id, "openai-compatible")
            self.assertEqual(entry["settings"]["baseURL"], "https://api.example.invalid/v1")
            self.assertEqual(entry["settings"]["apiKey"], "{env:ATHELIA_TEST_LIVE_API_KEY}")
            self.assertNotIn(dummy_key, json.dumps(entry))
            self.assertEqual(entry["models"]["example-model-1"]["cost"]["input"], 1.5)
            self.assertIn("example-model-1", entry["models"])
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        # Mock provider still builds loopback provider config with no env placeholder.
        mock_res = resolve_experiment(example_doc("example-runtime-audit"))
        pid, mock_entry = build_provider_config(mock_res["experiment"], 9999)
        self.assertEqual(pid, "mock")
        self.assertEqual(mock_entry["settings"]["apiKey"], "mock")
        self.assertEqual(mock_entry["settings"]["baseURL"], "http://127.0.0.1:9999/v1")

    def test_invalid_live_provider_configs_rejected(self):
        mutations = [
            lambda d: d["model"].pop("cost"),
            lambda d: d["provider"].__setitem__("base_url", "http://api.example.invalid/v1"),
            lambda d: d["provider"].__setitem__("api_key_env", "not lower case"),
            lambda d: d["provider"].__setitem__("api_key_env", "SOMETHING_ELSE"),
            lambda d: d["provider"].__setitem__("route", "wrong-route"),
            lambda d: d["model"]["cost"].__setitem__("input_usd_per_million", -1),
            lambda d: d["model"]["context"].__setitem__("max_context_tokens", 10),
        ]
        for i, mutate in enumerate(mutations):
            doc = self._live_doc()
            mutate(doc)
            with self.subTest(i=i), self.assertRaises(ConfigError):
                resolve_experiment(doc)

    def test_task_listing_and_loaded_suite(self):
        tasks = list_tasks()
        pricing = [t for t in tasks if t["suite"] == "pricing-suite"]
        ids = {t["id"] for t in pricing}
        self.assertEqual(ids, {"pricing_tax_fix", "pricing_tax_wrong", "pricing_audit", "long_running_check", "budget_drain_task", "failing_tool_task"})
        bench = [t for t in tasks if t["suite"] == "athelia-bench-suite"]
        self.assertEqual(len(bench), 30)
        for t in tasks:
            self.assertTrue(t["prompt"])
            self.assertTrue(t["acceptance_command"])
        # Placeholder substitution works recursively.
        out = substitute_placeholders({"a": ["x-{{TRIAL_ID}}"], "b": {"c": "{{TRIAL_ID}}"}}, {"TRIAL_ID": "t001"})
        self.assertEqual(out, {"a": ["x-t001"], "b": {"c": "t001"}})


class RedactionTests(unittest.TestCase):
    def test_redaction_patterns_fields_and_caps(self):
        secret = "lab-supersecret-918273"
        os.environ["ATHELIA_TEST_SECRET_LAB"] = secret
        try:
            r = Redactor(max_chars=120)
            s = r.string(f"value={secret} sk-abcdefghijklmnop q ghp_abcdefghijklmnopqrstuvwxyz Bearer abcdefghijklmnop")
            self.assertNotIn(secret, s)
            self.assertNotIn("sk-abcdefghijklmnop", s)
            self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz", s)
            self.assertNotIn("Bearer abcdefghijklmnop", s)
            v = r.value({"api_key": "raw-key", "password": "raw-pw", "tokens": {"input_tokens": 5}, "nested": [{"secret": "x"}, f"tok {secret}"]})
            self.assertEqual(v["api_key"], "[REDACTED]")
            self.assertEqual(v["password"], "[REDACTED]")
            self.assertEqual(v["tokens"], {"input_tokens": 5})
            self.assertEqual(v["nested"][0]["secret"], "[REDACTED]")
            self.assertNotIn(secret, json.dumps(v))
            long = r.string("x" * 500)
            self.assertLessEqual(len(long), 120)
            lines = r.redact_lines([f"line {secret} " + "y" * 100], max_bytes=40)
            self.assertIn("truncated", lines[-1])
            self.assertNotIn(secret, "\n".join(lines))
        finally:
            os.environ.pop("ATHELIA_TEST_SECRET_LAB", None)

    def test_mock_requests_never_store_raw_args(self):
        raw = [{"seq": 1, "primary": True, "step": 0, "kind": "tool", "tool": "write",
                "args": {"path": "secret.txt", "content": "SUPER SECRET FILE BODY"}, "usage": {"prompt_tokens": 10},
                "reasoning_effort": "low"}]
        clean = sanitize_mock_requests(raw)
        text = json.dumps(clean)
        self.assertNotIn("SUPER SECRET FILE BODY", text)
        self.assertNotIn("secret.txt", text)
        self.assertEqual(clean[0]["args_keys"], ["content", "path"])
        self.assertEqual(clean[0]["reasoning_effort"], "low")


class GraderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="athelia-lab-unit-"))
        self.fixture = self.tmp / "fixture"
        (self.fixture / "tests").mkdir(parents=True)
        (self.fixture / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.fixture / "unchanged.txt").write_text("same\n", encoding="utf-8")
        self.workspace = self.tmp / "work"
        shutil.copytree(self.fixture, self.workspace)
        self.redactor = Redactor()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _task(self, code: str, required=None, timeout=10):
        return {
            "id": "unit_task", "version": "1.0.0",
            "acceptance": {
                "command": [sys.executable, "-c", code],
                "expected_exit_code": 0, "timeout_s": timeout,
                "required_changed_paths": required or [],
            },
        }

    def test_workspace_snapshot_diff_and_acceptance(self):
        before = snapshot_workspace(self.workspace)
        (self.workspace / "calc.py").write_text("VALUE = 2\n", encoding="utf-8")
        (self.workspace / "new.txt").write_text("new file\n", encoding="utf-8")
        after = snapshot_workspace(self.workspace)
        changes = changed_files_summary(before, after, self.fixture, self.workspace, self.redactor)
        self.assertEqual(changes["modified"], ["calc.py"])
        self.assertEqual(changes["added"], ["new.txt"])
        self.assertEqual(changes["deleted"], [])
        self.assertIn("-VALUE = 1", changes["patch"])
        self.assertIn("+VALUE = 2", changes["patch"])
        self.assertIn("+new file", changes["patch"])
        task_ok = self._task("import pathlib,sys; sys.exit(0 if 'VALUE = 2' in pathlib.Path('calc.py').read_text() else 1)", required=["calc.py"])
        raw = run_acceptance(self.workspace, task_ok, self.redactor, "t000")
        acc = finalize_acceptance(raw, changes, task_ok)
        self.assertTrue(acc["passed"])
        self.assertEqual(acc["exit_code"], 0)
        task_fail = self._task("import sys; sys.exit(3)", required=["calc.py"])
        raw = run_acceptance(self.workspace, task_fail, self.redactor, "t000")
        acc_fail = finalize_acceptance(raw, changes, task_fail)
        self.assertFalse(acc_fail["passed"])
        self.assertEqual(acc_fail["exit_code"], 3)
        task_missing_path = self._task("import sys; sys.exit(0)", required=["settings.py"])
        raw = run_acceptance(self.workspace, task_missing_path, self.redactor, "t000")
        acc_missing = finalize_acceptance(raw, changes, task_missing_path)
        self.assertFalse(acc_missing["passed"])
        self.assertEqual(acc_missing["missing_required_changed_paths"], ["settings.py"])

    def test_acceptance_timeout_and_launch_error(self):
        changes = changed_files_summary(snapshot_workspace(self.workspace), snapshot_workspace(self.workspace), self.fixture, self.workspace, self.redactor)
        task_timeout = self._task("import time; time.sleep(5)", timeout=0.4)
        raw = run_acceptance(self.workspace, task_timeout, self.redactor, "t000")
        self.assertTrue(raw["timed_out"])
        acc = finalize_acceptance(raw, changes, task_timeout)
        self.assertFalse(acc["passed"])
        task_bad_bin = {"id": "bad", "version": "1.0.0", "acceptance": {"command": ["definitely-not-a-real-binary-xyz"], "expected_exit_code": 0, "timeout_s": 5, "required_changed_paths": []}}
        raw = run_acceptance(self.workspace, task_bad_bin, self.redactor, "t000")
        self.assertTrue(raw["launch_error"])
        acc = finalize_acceptance(raw, changes, task_bad_bin)
        self.assertFalse(acc["passed"])

    def test_criteria_evaluation(self):
        acc_pass = {"passed": True}
        acc_fail = {"passed": False}
        criteria = [
            {"id": "acc", "type": "task_acceptance", "required": True},
            {"id": "lim", "type": "limits_respected", "required": True},
            {"id": "infra", "type": "no_infrastructure_error", "required": True},
        ]
        ev = evaluate_criteria(criteria, "success", "none", acc_pass, None)
        self.assertTrue(ev["passed"])
        self.assertTrue(all(c["passed"] for c in ev["criteria"]))
        ev2 = evaluate_criteria(criteria, "failed_verification", "agent", acc_fail, None)
        self.assertFalse(ev2["passed"])
        self.assertFalse([c for c in ev2["criteria"] if c["id"] == "acc"][0]["passed"])
        ev3 = evaluate_criteria(criteria, "interrupted", "agent", acc_fail, "max_execution_duration")
        self.assertFalse([c for c in ev3["criteria"] if c["id"] == "lim"][0]["passed"])
        ev4 = evaluate_criteria(criteria, "infra_error", "infrastructure", acc_fail, None)
        self.assertFalse([c for c in ev4["criteria"] if c["id"] == "infra"][0]["passed"])
        ev5 = evaluate_criteria(criteria, "success", "none", acc_pass, None)
        self.assertTrue(ev5["passed"])


class ClassificationAndDigestTests(unittest.TestCase):
    def _raw(self, **overrides):
        base = {"limit_triggered": None, "interrupted_by_lab": False, "idle_outcome": "succeeded",
                "session_done": True, "engine_died": False, "runtime_budget_events": []}
        base.update(overrides)
        return base

    def test_classification_cases(self):
        acc_pass = {"passed": True}
        acc_fail = {"passed": False}
        self.assertEqual(classify_trial(self._raw(), acc_pass, [], "verified", [], []), ("success", None))
        self.assertEqual(classify_trial(self._raw(limit_triggered="max_execution_duration", interrupted_by_lab=True), acc_fail, [], "interrupted", [], []), ("interrupted", "max_execution_duration"))
        self.assertEqual(classify_trial(self._raw(limit_triggered="max_steps"), acc_fail, [], "blocked", [], []), ("budget_exhausted", "max_steps"))
        self.assertEqual(classify_trial(self._raw(), acc_fail, [], "blocked", [{"event": "budget.exceeded"}], [])[0], "budget_exhausted")
        self.assertEqual(classify_trial(self._raw(), acc_fail, [], "failed", [], []), ("failed_verification", None))
        self.assertEqual(classify_trial(self._raw(), acc_fail, [{"tool": "edit", "status": "error", "error": "bad anchor"}], "failed", [], []), ("tool_failure", None))
        self.assertEqual(classify_trial(self._raw(idle_outcome="failed"), acc_fail, [], None, [], []), ("agent_error", None))
        self.assertEqual(classify_trial(self._raw(session_done=False, idle_outcome=None), acc_fail, [], None, [], []), ("agent_error", "engine_incomplete"))
        # Recovered tool failure with passing acceptance is still success.
        self.assertEqual(classify_trial(self._raw(), acc_pass, [{"tool": "shell", "status": "error", "error": "x"}], "verified", [], []), ("success", None))

    def test_reproducibility_digest_ignores_volatile_fields(self):
        trial = {
            "task_id": "pricing_tax_fix", "task_version": "1.0.0", "fixture_revision": "pricing_repo-r1",
            "mode": "athelia_runtime", "config_fingerprint": "fp", "classification": "success",
            "acceptance": {"passed": True, "exit_code": 0, "timed_out": False, "required_changed_paths_ok": True},
            "evaluation": {"passed": True, "criteria": [{"id": "acceptance", "passed": True}]},
            "verification": {"runtime_task_state": "verified", "verification": {"ran": True, "passed": True, "exitCode": 0, "timedOut": False, "cancelled": False, "skipReason": None}},
            "workspace": {"final": {"tree_digest": "abc"}, "changes": {"added": [], "modified": ["pricing.py"], "deleted": []}},
            "measurements": {"tool_operations": [{"tool": "edit", "status": "completed", "exit_code": None, "args_sha256": "1"}],
                             "model_steps": [{"finish": "tool-calls", "tool_calls": [{"tool": "edit"}]}]},
        }
        d1 = make_reproducibility_digest(trial)
        t2 = copy.deepcopy(trial)
        t2["duration_ms"] = 999
        t2["workspace"]["path"] = "/different/path"
        d2 = make_reproducibility_digest(t2)
        self.assertEqual(d1, d2)
        t3 = copy.deepcopy(trial)
        t3["workspace"]["final"]["tree_digest"] = "def"
        self.assertNotEqual(d1, make_reproducibility_digest(t3))

    def test_ief_summary_aggregation(self):
        comps = [{"id": "tool_output_compaction", "params": {}}, {"id": "observation_dedup", "params": {}}]
        events = [
            {"event": "ief.ready"}, {"event": "tool_output.compacted", "savedChars": 100},
            {"event": "observation.dedup", "elidedChars": 50}, {"event": "adaptive_effort.selected", "requestIndex": 1, "effort": "high", "reason": "tool_failure"},
            {"event": "failure_hint.injected"},
        ]
        s = summarize_ief(comps, events)
        self.assertTrue(s["ready"])
        self.assertEqual(s["compaction_saved_chars"], 100)
        self.assertEqual(s["dedup_saved_chars"], 50)
        self.assertEqual(s["total_saved_chars"], 150)
        self.assertEqual(s["failure_hints_injected"], 1)
        self.assertEqual(len(s["effort_decisions"]), 1)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="athelia-lab-storage-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _resolved(self):
        return resolve_experiment(example_doc("example-baseline-pricing"), task_filter=["pricing_tax_fix", "pricing_tax_wrong"])

    def _trial(self, run_dir, run_doc, entry, classification, acceptance_passed, usage, digest):
        runner = LabRunner(run_dir, run_doc)
        task = runner.tasks_by_id[entry["task_id"]]
        t = runner._base_trial(entry, task, "2026-01-01T00:00:00.000Z", 0.0)
        t["completed_at"] = "2026-01-01T00:00:01.000Z"
        t["duration_ms"] = 1000
        t["classification"] = classification
        t["failure_category"] = "none" if classification == "success" else "agent"
        t["acceptance"]["passed"] = acceptance_passed
        t["acceptance"]["ran"] = True
        t["acceptance"]["exit_code"] = 0 if acceptance_passed else 1
        t["acceptance"]["required_changed_paths_ok"] = True
        t["evaluation"] = evaluate_criteria(run_doc["experiment"]["evaluation"]["criteria"], classification, t["failure_category"], t["acceptance"], None)
        t["verification"]["runtime_task_state"] = "verified" if (run_doc["experiment"]["harness"] == "athelia" and tax_passed(acceptance_passed)) else ("failed" if run_doc["experiment"]["harness"] == "athelia" else None)
        t["measurements"]["usage"] = usage
        t["measurements"]["model_steps"] = [{"index": 0, "finish": "stop", "usage": usage, "cost_usd": usage.get("cost_usd", 0.0), "tool_calls": []}]
        t["reproducibility_digest"] = digest
        write_trial_result(run_dir, t)
        return t

    def test_summary_compare_export_and_lock(self):
        rd = self.tmp / "runs"
        ra = create_run(self._resolved(), rd, run_id="run-a")
        rb = create_run(self._resolved(), rd, run_id="run-b")
        doc_a, doc_b = load_run(ra), load_run(rb)
        self.assertEqual(doc_a["status"], "running")
        plan_a = doc_a["plan"]
        self.assertEqual([p["trial_id"] for p in plan_a], ["t000-pricing_tax_fix-r1", "t001-pricing_tax_wrong-r1"])
        usage1 = {"input_tokens": 100, "output_tokens": 10, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 110, "cost_usd": 0.002}
        usage2 = {"input_tokens": 200, "output_tokens": 20, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 220, "cost_usd": 0.004}
        self._trial(ra, doc_a, plan_a[0], "success", True, usage1, "digest-1")
        self._trial(ra, doc_a, plan_a[1], "failed_verification", False, usage2, "digest-2")
        self._trial(rb, doc_b, plan_a[0], "success", True, usage1, "digest-1")
        self._trial(rb, doc_b, plan_a[1], "success", True, usage1, "digest-3")
        for d in (ra, rb):
            doc = load_run(d)
            trials = collect_trials(d, doc)
            self.assertEqual(len(trials), 2)
            doc["status"] = "completed"
            save_run(d, doc)
            s = build_summary(doc, trials)
            write_summary(d, s)
        sa = build_summary(load_run(ra), collect_trials(ra, load_run(ra)))
        sb = build_summary(load_run(rb), collect_trials(rb, load_run(rb)))
        self.assertEqual(sa["counts"]["success"], 1)
        self.assertEqual(sa["counts"]["failed_verification"], 1)
        self.assertEqual(sa["failures"], {"agent": 1, "infrastructure": 0})
        self.assertAlmostEqual(sa["totals"]["cost_usd"], 0.006)
        cmp = build_comparison(load_run(ra), sa, load_run(rb), sb)
        self.assertEqual(cmp["schema_version"], COMPARISON_SCHEMA)
        self.assertEqual(cmp["metrics"]["success"], 1)
        self.assertEqual(cmp["metrics_b"]["success"], 2)
        self.assertIn("success_rate", cmp["deltas"])
        self.assertIn("offline scripted mock", format_comparison_text(cmp).lower())
        self.assertIn("Evidence scope", format_summary_text(load_run(ra), sa))
        # Exports
        bundle = json.loads(export_run(ra, "json"))
        self.assertEqual(bundle["schema_version"], "athelia.lab.export.v1")
        self.assertEqual(bundle["summary"]["completed_trials"], 2)
        jsonl = export_run(ra, "jsonl").strip().splitlines()
        self.assertEqual(len(jsonl), 3)  # run header + 2 trials
        csv_rows = list(csv.DictReader(io.StringIO(export_run(ra, "csv"))))
        self.assertEqual(len(csv_rows), 2)
        self.assertEqual({r["classification"] for r in csv_rows}, {"success", "failed_verification"})
        out_path = self.tmp / "out.jsonl"
        self.assertIsNone(export_run(ra, "jsonl", str(out_path)))
        self.assertTrue(out_path.is_file())
        # Run lock: live pid blocks, stale pid is reclaimed.
        lock = RunLock(self.tmp / "locktest")
        lock.acquire()
        with self.assertRaises(StorageError):
            RunLock(self.tmp / "locktest").acquire()
        lock.release()
        lock_dir = self.tmp / "stale"
        lock_dir.mkdir()
        (lock_dir / "run.lock").write_text(json.dumps({"pid": 9999999}), encoding="utf-8")
        with RunLock(lock_dir):
            pass
        # Resolve by id and prefix
        self.assertEqual(resolve_run_dir("run-a", rd), ra.resolve())
        self.assertEqual(resolve_run_dir(str(ra), rd), ra.resolve())

    def test_corrupt_trial_rejected_and_quarantined(self):
        rd = self.tmp / "runs2"
        run_dir = create_run(self._resolved(), rd, run_id="run-c")
        doc = load_run(run_dir)
        tid = doc["plan"][0]["trial_id"]
        td = trial_dir(run_dir, tid)
        td.mkdir(parents=True, exist_ok=True)
        (td / "trial.json").write_text("{not valid json", encoding="utf-8")
        self.assertIsNone(load_trial_result(run_dir, tid, doc["trial_keys"][tid]))
        dest = quarantine_trial_dir(run_dir, tid)
        self.assertIsNotNone(dest)
        self.assertTrue(dest.exists())
        self.assertFalse((td / "trial.json").exists())


def tax_passed(acceptance_passed: bool) -> bool:
    return acceptance_passed


class CliNoEngineTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run([sys.executable, str(LAB_DIR / "lab.py"), *args], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    def test_cli_listing_validate_and_components(self):
        r = self._run("list-experiments", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        exps = json.loads(r.stdout)
        self.assertTrue(any(e["id"] == "example-runtime-combined" for e in exps))
        r = self._run("list-tasks", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        tasks = json.loads(r.stdout)
        self.assertEqual(len([t for t in tasks if t["suite"] == "pricing-suite"]), 6)
        self.assertEqual(len([t for t in tasks if t["suite"] == "athelia-bench-suite"]), 30)
        r = self._run("list-components", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any(c["id"] == "failure_hint" for c in json.loads(r.stdout)))
        r = self._run("validate", "example-runtime-combined", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "athelia_ief[tool_output_compaction+observation_dedup+adaptive_effort+failure_hint]")
        r = self._run("validate", "no-such-experiment")
        self.assertEqual(r.returncode, 2)
        self.assertIn("config error", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
