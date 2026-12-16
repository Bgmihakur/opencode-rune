"""Tests for ATH-ELIA-IEF-01 context intelligence components, comparison analysis and real offline lab integration."""
from __future__ import annotations

import contextlib
import copy
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB_DIR))

from athelia_lab import IEF_COMPONENTS, cli  # noqa: E402
from athelia_lab import config as cfg  # noqa: E402
from athelia_lab.config import (  # noqa: E402
    ConfigError,
    list_experiments,
    load_experiment_document,
    normalize_experiment,
    resolve_experiment,
)
from athelia_lab.ief_analysis import (  # noqa: E402
    IefAnalysisError,
    format_analysis_text,
    render_markdown,
    retrieve_trial_evidence,
    run_analysis,
    write_analysis_exports,
)
from athelia_lab.runner import run_experiment  # noqa: E402
from athelia_lab.storage import collect_trials, load_run  # noqa: E402
from athelia_lab.util import remove_tree  # noqa: E402

INTEGRATION = os.environ.get("ATHELIA_LAB_SKIP_INTEGRATION") != "1"
NEW_COMPONENTS = ["context_accounting", "revision_file_cache", "tool_output_reduction", "context_deduplication", "prefix_cache_optimization", "structured_task_memory"]


def example_doc(name: str) -> dict:
    _, doc = load_experiment_document(name)
    return copy.deepcopy(doc)


def make_run_dir(root: Path, run_id: str, *, mode: str, components: list[str], trials: list[dict], experiment_id: str = "ief-unit-exp") -> Path:
    rd = root / run_id
    (rd / "trials").mkdir(parents=True, exist_ok=True)
    run_doc = {
        "schema_version": "athelia.lab.run.v1", "run_id": run_id, "status": "completed", "mode": mode,
        "config_fingerprint": "f" * 64,
        "experiment": {
            "id": experiment_id, "version": "1.0.0", "harness": "athelia", "ief_components": [{"id": c, "params": {}} for c in components],
            "provider": {"id": "mock", "route": "loopback-scripted-mock"},
            "model": {"id": "mock-1", "revision": "scripted-mock-v1", "variant": "low"},
        },
        "plan": [{"trial_id": t["trial_id"]} for t in trials],
    }
    (rd / "run.json").write_text(json.dumps(run_doc, indent=2), encoding="utf-8")
    for t in trials:
        td = rd / "trials" / t["trial_id"]
        (td / "artifacts").mkdir(parents=True, exist_ok=True)
        (td / "trial.json").write_text(json.dumps(t, indent=2), encoding="utf-8")
    return rd


def make_trial(trial_id: str, task_id: str, *, ief_events: list[dict], mock_requests: list[dict], accepted: bool = True,
               verified: bool = True, classification: str = "success", duration_ms: int = 1000,
               artifacts: dict | None = None, tool_operations: list[dict] | None = None) -> dict:
    return {
        "schema_version": "athelia.lab.trial.v1", "trial_id": trial_id, "task_id": task_id,
        "classification": classification, "failure_category": "none" if classification == "success" else "agent",
        "completed": True, "duration_ms": duration_ms,
        "acceptance": {"passed": accepted, "ran": True},
        "evaluation": {"passed": accepted},
        "verification": {"runtime_enabled": True, "runtime_task_state": "verified" if verified else "failed"},
        "measurements": {
            "ief": {"components": [], "ready": True, "events": ief_events},
            "mock_requests": mock_requests,
            "tool_operations": tool_operations or [],
            "usage": {"cost_usd": 0.01, "input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
        },
        "artifacts": artifacts or {"files": {}},
        "workspace": {},
    }


def mock_req(seq: int, context_chars: int, *, static_hash: str = "static1", message_hashes: list[str] | None = None,
             message_sizes: list[int] | None = None, prompt_tokens: int | None = None) -> dict:
    mh = message_hashes if message_hashes is not None else [f"m{i}" for i in range(1, seq + 1)]
    ms = message_sizes if message_sizes is not None else [100] * len(mh)
    return {
        "seq": seq, "primary": True, "context_chars": context_chars, "system_chars": 1000, "tools_chars": 500,
        "messages_chars": context_chars - 1500, "static_prefix_chars": 1500, "request_chars": context_chars + 30,
        "message_count": len(mh), "system_sha256": "sys1", "tools_sha256": "tools1",
        "static_prefix_sha256": static_hash, "messages_sha256": f"msg{seq}", "request_sha256": f"req{seq}",
        "message_hashes": mh, "message_sizes": ms,
        "usage": {"prompt_tokens": prompt_tokens if prompt_tokens is not None else max(1, context_chars // 10), "completion_tokens": 5, "total_tokens": 500,
                  "prompt_tokens_details": {"cached_tokens": 0}},
    }


class IefConfigTests(unittest.TestCase):
    def test_component_registry_and_examples(self):
        for cid in NEW_COMPONENTS:
            self.assertIn(cid, IEF_COMPONENTS)
            self.assertIn("description", IEF_COMPONENTS[cid])
            self.assertIsInstance(IEF_COMPONENTS[cid]["default_params"], dict)
        exps = list_experiments()
        self.assertTrue(all("error" not in e for e in exps), [e for e in exps if "error" in e])
        by_id = {e["id"]: e for e in exps}
        for name in ("example-ief-accounting", "example-ief-file-cache", "example-ief-tool-reduction", "example-ief-dedup", "example-ief-prefix", "example-ief-task-memory", "example-ief-combined"):
            self.assertIn(name, by_id)
        comb = resolve_experiment(example_doc("example-ief-combined"))
        self.assertEqual([c["id"] for c in comb["experiment"]["ief_components"]], NEW_COMPONENTS)
        self.assertEqual(comb["experiment"]["ief_feature_flags"], {"structured_task_memory": True})
        self.assertEqual(comb["mode"], "athelia_ief[" + "+".join(NEW_COMPONENTS) + "]")
        self.assertTrue(all(c["params"] for c in comb["experiment"]["ief_components"]))

    def test_defaults_validation_and_feature_flags(self):
        doc = example_doc("example-ief-accounting")
        exp = normalize_experiment(doc)
        self.assertEqual(exp["ief_components"][0]["params"], {"tokenizer": "auto"})
        self.assertEqual(exp["ief_feature_flags"], {})
        # Feature flags enable defaults independently; explicit components keep custom params.
        doc = example_doc("example-runtime-audit")
        doc["ief_feature_flags"] = {"context_accounting": True, "tool_output_reduction": False, "revision_file_cache": True}
        exp = normalize_experiment(doc)
        self.assertEqual([c["id"] for c in exp["ief_components"]], ["context_accounting", "revision_file_cache"])
        self.assertEqual(exp["ief_components"][0]["params"]["tokenizer"], "auto")
        self.assertEqual(exp["ief_feature_flags"], {"context_accounting": True, "tool_output_reduction": False, "revision_file_cache": True})
        # Explicit + flag true allowed; explicit + flag false conflict.
        doc = example_doc("example-ief-tool-reduction")
        doc["ief_feature_flags"] = {"tool_output_reduction": True}
        exp = normalize_experiment(doc)
        self.assertEqual(exp["ief_components"][0]["params"]["max_chars"], 1200)
        doc = example_doc("example-ief-tool-reduction")
        doc["ief_feature_flags"] = {"tool_output_reduction": False}
        with self.assertRaises(ConfigError) as cm:
            normalize_experiment(doc)
        self.assertIn("feature flag conflict", str(cm.exception))
        # Unknown flag / non-boolean / baseline with flag enabled rejected.
        doc = example_doc("example-runtime-audit")
        doc["ief_feature_flags"] = {"no_such_component": True}
        with self.assertRaises(ConfigError):
            normalize_experiment(doc)
        doc = example_doc("example-runtime-audit")
        doc["ief_feature_flags"] = {"context_accounting": "yes"}
        with self.assertRaises(ConfigError):
            normalize_experiment(doc)
        doc = example_doc("example-baseline-pricing")
        doc["ief_feature_flags"] = {"context_accounting": True}
        with self.assertRaises(ConfigError):
            normalize_experiment(doc)
        # Invalid params fail closed.
        bad_params = [
            ("context_accounting", {"tokenizer": "magic"}),
            ("revision_file_cache", {"max_entries": 2}),
            ("tool_output_reduction", {"max_chars": 50}),
            ("tool_output_reduction", {"head_lines": 0}),
            ("tool_output_reduction", {"evidence": "yes"}),
            ("context_deduplication", {"min_chars": 10}),
            ("prefix_cache_optimization", {"canonical_tools_order": 1}),
            ("structured_task_memory", {"max_chars": 100}),
            ("tool_output_reduction", {"unknown": 1}),
        ]
        for cid, params in bad_params:
            doc = example_doc("example-runtime-audit")
            doc["ief_components"] = [{"id": cid, "params": params}]
            with self.subTest(cid=cid, params=params), self.assertRaises(ConfigError):
                normalize_experiment(doc)

    def test_cli_list_components_includes_new_components(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["list-components", "--json"])
        self.assertEqual(code, 0, err.getvalue())
        rows = json.loads(out.getvalue())
        ids = {r["id"] for r in rows}
        for cid in NEW_COMPONENTS:
            self.assertIn(cid, ids)
        self.assertIn("tool_output_compaction", ids)


class IefSelftestTests(unittest.TestCase):
    def test_node_component_and_adversarial_selftests(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for experimental IEF plugin component tests")
        selftest = LAB_DIR / "ief" / "ief_selftest.mjs"
        plugin = LAB_DIR / "ief" / "athelia-ief.js"
        proc = subprocess.run([node, str(selftest), str(plugin), "--json"], capture_output=True, text=True, encoding="utf-8", timeout=90)
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"], [t for t in doc["tests"] if not t["passed"]])
        self.assertGreaterEqual(doc["passed"], 15)
        self.assertEqual(doc["failed"], 0)


class IefAnalysisUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="athelia-ief-analysis-"))
        # Baseline: 2 requests, static prefix stable, messages append, large context, repeated read manual-like.
        base_trials = [make_trial(
            "t000-audit-r1", "pricing_audit",
            ief_events=[],
            mock_requests=[mock_req(1, 10000, prompt_tokens=1000), mock_req(2, 30000, prompt_tokens=3000)],
            tool_operations=[
                {"tool": "read", "status": "completed", "callID": "c1", "files_accessed": ["manual.md"], "args_preview": {"path": "manual.md"}},
                {"tool": "read", "status": "completed", "callID": "c2", "files_accessed": ["manual.md"], "args_preview": {"path": "manual.md"}},
            ],
        )]
        self.base = make_run_dir(self.tmp, "base", mode="athelia_runtime", components=[], trials=base_trials, experiment_id="exp-base")
        # Variant: reduced context; complete accounting/cache/reduction/dedup/prefix/task memory events + artifacts.
        ev = [
            {"event": "file_cache.read", "tool": "read", "callID": "c1", "status": "miss", "reason": "first_read", "originalChars": 20000, "markerApplied": False},
            {"event": "tool_reduction.applied", "tool": "read", "callID": "c1", "strategy": "file_content", "originalChars": 20000, "reducedChars": 1500, "savedChars": 18500,
             "preservedErrorLines": 0, "preservedErrorLinesTotal": 0, "preservedExitCode": None, "preservedLocations": 0,
             "evidenceRef": "ief-evidence/c1.txt", "evidenceSha256": "abc", "evidenceBytes": 20000, "evidenceAvailable": True},
            {"event": "file_cache.read", "tool": "read", "callID": "c2", "status": "hit", "originalChars": 20000, "markerApplied": True, "elidedChars": 19700, "path": "manual.md"},
            {"event": "context.dedup", "requestIndex": 3, "tool": "shell", "callID": "dup2", "duplicateOf": "dup1", "originalChars": 500, "markerChars": 200, "elidedChars": 300,
             "checks": {"same_tool": True, "same_canonical_inputs": True, "same_exact_output": True, "earlier_result_still_present": True}},
            {"event": "context.dedup", "requestIndex": 4, "tool": "shell", "callID": "dup2", "duplicateOf": "dup1", "originalChars": 500, "markerChars": 200, "elidedChars": 300,
             "checks": {"same_tool": True, "same_canonical_inputs": True, "same_exact_output": True, "earlier_result_still_present": True}},
            {"event": "context.dedup.skipped", "requestIndex": 4, "tool": "shell", "callID": "verify2", "duplicateOf": "verify1", "reason": "verification_evidence_preserved"},
            {"event": "context.accounting", "requestIndex": 3, "token_kind": "estimated_not_provider_confirmed", "estimate_method": "heuristic_ceil_chars_div_4",
             "provider_confirmed_tokens": {"status": "unavailable_in_context_hook", "tokens": None},
             "raw": {"total_chars": 20000, "total_tokens_estimated": 5000, "categories": {}}, "final": {"total_chars": 12000, "total_tokens_estimated": 3000, "categories": {c: {"tokens_estimated": 100, "chars": 400} for c in (
                 "system_instructions", "tool_definitions", "user_requests", "conversation_history", "file_content", "search_results", "shell_output", "patches", "verification_evidence", "generated_summaries", "other_metadata")}},
             "saved_chars_estimated": 8000, "saved_tokens_estimated": 2000},
            {"event": "prefix.stats", "requestIndex": 1, "first_request": True, "provider_cache_hit": {"status": "unavailable", "value": None}},
            {"event": "prefix.stats", "requestIndex": 2, "first_request": False, "stable_system_byte_identical_to_previous": True, "tools_byte_identical_to_previous": True,
             "stable_prefix_byte_identical_to_previous": True, "messages_prefix_byte_identical_to_previous": True, "message_prefix_identical_chars": 100, "previous_messages_chars": 100,
             "message_prefix_retention_ratio": 1.0, "provider_cache_hit": {"status": "unavailable", "value": None}},
            {"event": "task_memory.snapshot", "requestIndex": 2, "injected": True, "memoryChars": 500, "compactionCount": 0, "observed_vs_inferred_separated": True,
             "observedCounts": {"user_constraints": 1, "relevant_files": 1, "established_facts": 1, "applied_changes": 0, "unresolved_failures": 0, "evidence_refs": 1, "model_interpretations": 1},
             "verification_status": "not_run",
             "snapshot": {
                 "objective": {"text": "Fix pricing", "observed": True, "source": "observed_user_request"},
                 "user_constraints": [{"text": "must keep behavior", "observed": True, "source": "observed_user_request"}],
                 "relevant_files": [{"path": "pricing.py", "observed": True, "source": "observed_tool_read"}],
                 "established_facts": [{"text": "read pricing.py", "observed": True, "source": "observed_tool_result"}],
                 "applied_changes": [], "unresolved_failures": [], "evidence_refs": [{"ref": "ief-evidence/c1.txt", "observed": True, "source": "observed_tool_result"}],
                 "model_interpretations": [{"text": "I think X", "observed": False, "source": "model_generated", "interpretation": True}],
             }},
            {"event": "context.applied", "requestIndex": 2, "rawContextChars": 20000, "finalContextChars": 12000, "processingMs": 1.5, "memory": {"rssBytes": 1000000, "heapUsedBytes": 500000}},
            {"event": "tool.processed", "tool": "read", "callID": "c1", "originalChars": 20000, "finalChars": 1500, "modified": True, "processingMs": 2.5, "memory": {"rssBytes": 1000000, "heapUsedBytes": 500000}},
            {"event": "evidence.retrieved", "ref": "ief-evidence/c1.txt", "startLine": 1, "endLine": 2, "totalLines": 10, "chars": 50, "truncated": False},
        ]
        var_trials = [make_trial(
            "t000-audit-r1", "pricing_audit", ief_events=ev,
            mock_requests=[
                {"seq": 1, "primary": True, "context_chars": 6000, "system_chars": 1000, "tools_chars": 500, "messages_chars": 4500, "static_prefix_chars": 1500, "request_chars": 6030,
                 "message_count": 1, "system_sha256": "sys1", "tools_sha256": "tools1", "static_prefix_sha256": "static1", "messages_sha256": "msg1", "request_sha256": "r1",
                 "message_hashes": ["m1"], "message_sizes": [100], "usage": {"prompt_tokens": 600, "completion_tokens": 5, "total_tokens": 605, "prompt_tokens_details": {"cached_tokens": 0}}},
                {"seq": 2, "primary": True, "context_chars": 18000, "system_chars": 1000, "tools_chars": 500, "messages_chars": 16500, "static_prefix_chars": 1500, "request_chars": 18030,
                 "message_count": 2, "system_sha256": "sys1", "tools_sha256": "tools1", "static_prefix_sha256": "static1", "messages_sha256": "msg2", "request_sha256": "r2",
                 "message_hashes": ["m1", "m2"], "message_sizes": [100, 200], "usage": {"prompt_tokens": 1800, "completion_tokens": 5, "total_tokens": 1805, "prompt_tokens_details": {"cached_tokens": 0}}},
            ],
            tool_operations=[
                {"tool": "read", "status": "completed", "callID": "c1", "files_accessed": ["manual.md"], "args_preview": {"path": "manual.md"}},
                {"tool": "read", "status": "completed", "callID": "c2", "files_accessed": ["manual.md"], "args_preview": {"path": "manual.md"}},
            ],
            artifacts={"files": {"ief-evidence/c1.txt": {"bytes": 20000, "sha256": "abc"}, "ief.jsonl": {"bytes": 5000, "sha256": "def"}}},
        )]
        self.var = make_run_dir(self.tmp, "variant", mode="athelia_ief[context_deduplication+prefix_cache_optimization]", components=["context_deduplication", "prefix_cache_optimization"], trials=var_trials, experiment_id="exp-var")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_analysis_metrics_comparison_and_exports(self):
        analysis = run_analysis([str(self.base), str(self.var)])
        self.assertEqual(analysis["schema_version"], "athelia.ief.analysis.v1")
        self.assertEqual(analysis["data_classification"], "measured_offline_scripted_mock")
        base, var = analysis["comparison"]["rows"]
        self.assertEqual(base["run_id"], "base")
        self.assertEqual(var["run_id"], "variant")
        # Context wire metrics and deltas
        self.assertEqual(base["context"]["wire"]["context_chars_total"], 40000)
        self.assertEqual(var["context"]["wire"]["context_chars_total"], 24000)
        d = var["deltas_vs_baseline"]
        self.assertEqual(d["context_chars_total"]["saved"], 16000)
        self.assertAlmostEqual(d["context_chars_total"]["pct_change"], 40.0)
        self.assertEqual(d["estimated_context_tokens_total"]["saved"], 4000)
        self.assertEqual(d["provider_confirmed_mock_input_tokens_total"]["saved"], 1600)
        self.assertAlmostEqual(d["provider_confirmed_mock_input_tokens_total"]["pct_change"], 40.0)
        # Prefix stability wire: both 100% on 2 requests with stable static and appended messages
        self.assertEqual(base["prefix"]["wire"]["static_prefix_retention_ratio"], 1.0)
        self.assertEqual(var["prefix"]["wire"]["message_prefix_retention_ratio_mean"], 1.0)
        self.assertEqual(var["prefix"]["provider_cache_hit_claimed"], False)
        self.assertEqual(var["prefix"]["wire"]["provider_cache_hit"]["status"], "not_reported")
        # Tool reduction / file cache / dedup / accounting / task memory
        tr = var["tool_reduction"]
        self.assertEqual(tr["events"], 1)
        self.assertEqual(tr["saved_chars_total"], 18500)
        self.assertEqual(tr["retrieval_tool_calls"], 1)
        self.assertEqual(tr["preserved_exit_code_events"], 0)
        self.assertEqual(var["tool_result_availability"]["evidence_refs_present_in_artifacts"], 1)
        self.assertEqual(var["tool_result_availability"]["retrieval_tool_calls"], 1)
        fc = var["file_cache"]
        self.assertEqual(fc["hits"], 1); self.assertEqual(fc["misses"], 1); self.assertEqual(fc["marker_hits"], 1)
        self.assertEqual(fc["baseline_repeated_read_operations"], 1)
        dd = var["context_dedup"]
        self.assertEqual(dd["unique_duplicate_calls"], 1)
        self.assertEqual(dd["max_elided_chars_per_request"], 300)
        self.assertEqual(dd["applications"], 2, "per-request applications counted separately from unique duplicate calls")
        self.assertEqual(dd["skipped_by_reason"].get("verification_evidence_preserved"), 1)
        ca = var["context_accounting"]
        self.assertEqual(ca["status"], "measured_plugin_estimated_context")
        self.assertEqual(ca["token_kind"], "estimated_not_provider_confirmed")
        self.assertIsNone(ca["provider_confirmed_tokens"])
        self.assertEqual(ca["estimated_final_tokens_mean_per_request"], 3000.0)
        self.assertEqual(ca["provider_confirmed_mock_input_tokens_mean_per_request"], 1200.0)
        self.assertEqual(set(ca["mean_categories_estimated_tokens_per_request"].keys()), {c for c in ca["categories_definition"]})
        tm = var["task_memory"]
        self.assertTrue(tm["observed_vs_inferred_separated"])
        self.assertEqual(tm["observed_item_count"], 4)
        self.assertEqual(tm["model_interpretation_count"], 1)
        # Preserved info checks + acceptance
        self.assertTrue(var["information_preservation"]["all_checks_pass"])
        self.assertTrue(var["acceptance_outcome_comparison"]["acceptance_outcome_preserved"])
        self.assertEqual(var["acceptance_outcome_comparison"]["regressions"], [])
        # Overhead: variant measured; baseline unavailable not zero
        self.assertEqual(var["overhead"]["status"], "measured_plugin_hook_timing_and_process_memory")
        self.assertAlmostEqual(var["overhead"]["hook_processing_ms_total"], 4.0)
        self.assertEqual(base["overhead"]["status"], "unavailable_no_ief_plugin_events")
        self.assertIsNone(base["overhead"]["hook_processing_ms_total"])
        # Exports / markdown
        out_json = self.tmp / "out" / "analysis.json"
        out_md = self.tmp / "out" / "analysis.md"
        written = write_analysis_exports(analysis, out_json=out_json, out_md=out_md)
        self.assertEqual(set(written), {"json", "markdown"})
        doc = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(doc["schema_version"], "athelia.ief.analysis.v1")
        md = out_md.read_text(encoding="utf-8")
        self.assertIn("Comparison summary", md)
        self.assertIn("not real model inference savings", md)
        self.assertIn("provider cache hit claim: not_reported", md)
        self.assertIn("Context accounting", md)
        self.assertIn("IEF analysis", format_analysis_text(analysis))

    def test_acceptance_regression_and_evidence_retrieval(self):
        reg_trials = [make_trial(
            "t000-audit-r1", "pricing_audit", ief_events=[], mock_requests=[mock_req(1, 5000)],
            accepted=False, verified=False, classification="failed_verification",
        )]
        reg = make_run_dir(self.tmp, "regressed", mode="athelia_ief[tool_output_reduction]", components=["tool_output_reduction"], trials=reg_trials, experiment_id="exp-reg")
        analysis = run_analysis([str(self.base), str(reg)])
        row = analysis["comparison"]["rows"][1]
        self.assertEqual(row["acceptance_outcome_comparison"]["regressions"], ["pricing_audit"])
        self.assertFalse(row["acceptance_outcome_comparison"]["acceptance_outcome_preserved"])
        # Evidence artifact retrieval + traversal protection
        evdir = self.var / "trials" / "t000-audit-r1" / "artifacts" / "ief-evidence"
        evdir.mkdir(parents=True, exist_ok=True)
        (evdir / "c1.txt").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
        res = retrieve_trial_evidence(str(self.var), "t000-audit-r1", "ief-evidence/c1.txt", start_line=2, end_line=3, max_chars=100)
        self.assertEqual(res["text"], "line2\nline3")
        self.assertEqual(res["total_lines"], 4)
        with self.assertRaises(IefAnalysisError):
            retrieve_trial_evidence(str(self.var), "t000-audit-r1", "../run.json")
        with self.assertRaises(IefAnalysisError):
            retrieve_trial_evidence(str(self.var), "t000-audit-r1", "ief-evidence/missing.txt")

    def test_cli_compare_and_evidence(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["ief-compare", str(self.base), str(self.var), "--json"])
        self.assertEqual(code, 0, err.getvalue())
        doc = json.loads(out.getvalue())
        self.assertEqual(doc["comparison"]["baseline_run_id"], "base")
        evdir = self.var / "trials" / "t000-audit-r1" / "artifacts" / "ief-evidence"
        evdir.mkdir(parents=True, exist_ok=True)
        (evdir / "c1.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["ief-evidence", str(self.var), "t000-audit-r1", "ief-evidence/c1.txt", "--json"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["text"], "alpha\nbeta")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["ief-compare", str(self.tmp / "missing-run")])
        self.assertEqual(code, 2)
        self.assertIn("ief error", err.getvalue())


@unittest.skipUnless(INTEGRATION, "integration tests skipped (ATHELIA_LAB_SKIP_INTEGRATION=1)")
class IefLabIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.runs = Path(tempfile.mkdtemp(prefix="athelia-ief-integ-"))
        self.tmp = Path(tempfile.mkdtemp(prefix="athelia-ief-tmp-"))

    def tearDown(self):
        remove_tree(self.runs)
        remove_tree(self.tmp)

    def test_baseline_vs_combined_context_and_dedup_real_offline_runs(self):
        path_base, base_doc = load_experiment_document("example-runtime-audit")
        base_dir, base_summary = run_experiment(base_doc, runs_dir=self.runs, run_id="integ-base-audit", experiment_path=str(path_base), experiment_file_sha256="0" * 64)
        self.assertEqual(base_summary["completed_trials"], 1)
        base_trial = collect_trials(base_dir, load_run(base_dir))[0]
        self.assertEqual(base_trial["classification"], "success")
        self.assertEqual(base_trial["verification"]["runtime_task_state"], "verified")
        self.assertEqual(base_trial["measurements"]["ief"]["events"], [])
        self.assertNotIn("ief.jsonl", base_trial["artifacts"]["files"])
        # Combined IEF context components on the same task (combined example task-filtered to pricing_audit)
        _, comb_doc = load_experiment_document("example-ief-combined")
        comb_doc["tasks"] = ["pricing_audit"]
        comb_dir, comb_summary = run_experiment(comb_doc, runs_dir=self.runs, run_id="integ-combined", experiment_path="example-ief-combined", experiment_file_sha256="0" * 64)
        self.assertEqual(comb_summary["completed_trials"], 1)
        comb_trial = collect_trials(comb_dir, load_run(comb_dir))[0]
        self.assertEqual(comb_trial["classification"], "success", comb_trial.get("infra_error"))
        self.assertTrue(comb_trial["acceptance"]["passed"])
        self.assertEqual(comb_trial["verification"]["runtime_task_state"], "verified")
        ief = comb_trial["measurements"]["ief"]
        self.assertTrue(ief["ready"])
        self.assertEqual(ief["components"], NEW_COMPONENTS)
        evnames = [e.get("event") for e in ief["events"]]
        for required in ("context.accounting", "context.applied", "file_cache.read", "tool_reduction.applied", "prefix.stats", "task_memory.snapshot", "tool.processed"):
            self.assertIn(required, evnames)
        self.assertNotIn("ief.error", evnames, [e for e in ief["events"] if e.get("event") == "ief.error"])
        # Accounting: all 11 categories present and estimated vs provider-confirmed separated
        acct = [e for e in ief["events"] if e.get("event") == "context.accounting"][-1]
        self.assertEqual(acct["token_kind"], "estimated_not_provider_confirmed")
        self.assertIsNone(acct["provider_confirmed_tokens"]["tokens"])
        self.assertEqual(acct["provider_confirmed_tokens"]["status"], "unavailable_in_context_hook")
        self.assertEqual(set(acct["final"]["categories"].keys()), set(acct["final"]["categories"].keys()))
        self.assertEqual(len(acct["final"]["categories"]), 11)
        # IEF-01.1: the first manual.md read was truncated, so the second explicit read triggers
        # authorized automatic recovery (full raw content) instead of an unsafe cache marker that
        # would claim truncated content was already loaded. Edit invalidation still works.
        fc = ief["summary"]["file_cache"]
        self.assertEqual(fc["hits"], 0)
        self.assertEqual(fc["marker_hits"], 0)
        self.assertGreaterEqual(fc["misses"], 2)
        self.assertGreaterEqual(fc["invalidations"], 1)
        tr = ief["summary"]["tool_reduction"]
        self.assertGreaterEqual(tr["events"], 1)
        self.assertGreater(tr["saved_chars"], 10000)
        self.assertGreaterEqual(tr["source_recovery_applied_events"], 1)
        self.assertTrue(tr["evidence_refs"])
        ev_ref = tr["evidence_refs"][0]
        self.assertIn(ev_ref, comb_trial["artifacts"]["files"])
        self.assertIn("ief.jsonl", comb_trial["artifacts"]["files"])
        # Wire metrics present, usage/cost reduced vs baseline
        mr = comb_trial["measurements"]["mock_requests"]
        self.assertTrue(mr and all("context_chars" in r and "static_prefix_sha256" in r for r in mr))
        self.assertLess(comb_trial["measurements"]["usage"]["input_tokens"], base_trial["measurements"]["usage"]["input_tokens"])
        # Task memory observed/inferred separation + compaction settings
        tm = ief["summary"]["task_memory"]
        self.assertTrue(tm["observed_vs_inferred_separated"])
        self.assertGreaterEqual(tm["snapshots"], 1)
        # Prefix stats present with provider cache hit unavailable
        pref_events = [e for e in ief["events"] if e.get("event") == "prefix.stats"]
        self.assertGreaterEqual(len(pref_events), 2)
        self.assertEqual(pref_events[-1]["provider_cache_hit"]["status"], "unavailable")
        # Retrieval from persisted artifact works and returns original manual content
        ret = retrieve_trial_evidence(str(comb_dir), comb_trial["trial_id"], ev_ref, start_line=1, end_line=5)
        self.assertIn("Legacy Engineering Handbook", ret["text"])
        # Comparison analysis
        analysis = run_analysis([str(base_dir), str(comb_dir)])
        base_row, comb_row = analysis["comparison"]["rows"]
        d = comb_row["deltas_vs_baseline"]
        self.assertGreater(d["context_chars_total"]["saved"], 0)
        self.assertGreater(d["estimated_context_tokens_total"]["saved"], 0)
        self.assertGreater(d["provider_confirmed_mock_input_tokens_total"]["saved"], 0)
        self.assertAlmostEqual(base_row["prefix"]["wire"]["context_prefix_retention_ratio_mean"], 1.0, places=6)
        self.assertAlmostEqual(base_row["prefix"]["wire"]["static_prefix_retention_ratio"], 1.0, places=6)
        self.assertGreater(comb_row["prefix"]["wire"]["context_prefix_retention_ratio_mean"], 0.7)
        self.assertAlmostEqual(comb_row["prefix"]["wire"]["static_prefix_retention_ratio"], 1.0, places=6)
        self.assertEqual(comb_row["prefix"]["wire"]["provider_cache_hit"]["status"], "not_reported")
        self.assertTrue(comb_row["acceptance_outcome_comparison"]["acceptance_outcome_preserved"])
        self.assertTrue(comb_row["information_preservation"]["all_checks_pass"], comb_row["information_preservation"]["checks"])
        self.assertGreaterEqual(comb_row["tool_reduction"]["source_recovery_applied_events"], 1)
        self.assertGreater(comb_row["overhead"]["hook_processing_ms_total"], 0)
        self.assertEqual(base_row["overhead"]["status"], "unavailable_no_ief_plugin_events")
        self.assertFalse(comb_row["prefix"]["provider_cache_hit_claimed"])
        md = render_markdown(analysis)
        self.assertIn("offline", md.lower())
        self.assertIn("not real model inference savings", md)
        # Dedicated dedup example run (context_deduplication only) proves real message mutation + wire reduction
        path_dedup, dedup_doc = load_experiment_document("example-ief-dedup")
        dedup_dir, dedup_summary = run_experiment(dedup_doc, runs_dir=self.runs, run_id="integ-dedup", experiment_path=str(path_dedup), experiment_file_sha256="0" * 64)
        self.assertEqual(dedup_summary["counts"]["success"], 1)
        dedup_trial = collect_trials(dedup_dir, load_run(dedup_dir))[0]
        ded = dedup_trial["measurements"]["ief"]["summary"]["context_dedup"]
        self.assertEqual(ded["unique_duplicate_calls"], 1)
        self.assertGreaterEqual(ded["elided_chars"], 10000)
        self.assertLess(dedup_trial["measurements"]["usage"]["input_tokens"], base_trial["measurements"]["usage"]["input_tokens"])
        dedup_analysis = run_analysis([str(base_dir), str(dedup_dir)])
        dedup_row = dedup_analysis["comparison"]["rows"][1]
        self.assertGreater(dedup_row["deltas_vs_baseline"]["context_chars_total"]["saved"], 0)
        self.assertTrue(dedup_row["acceptance_outcome_comparison"]["acceptance_outcome_preserved"])
        self.assertTrue(dedup_row["information_preservation"]["all_checks_pass"])

    def test_on_demand_evidence_retrieval_tool_real_offline_run(self):
        # Temporary suite/experiment: read large manual -> truncated with evidence marker -> model calls
        # ief_evidence_get on the marker ref -> retrieval succeeds.
        suites = self.tmp / "suites"
        sd = suites / "ief-retrieval-suite"
        sd.mkdir(parents=True)
        base_suite = json.loads((cfg.SUITES_DIR / "pricing-suite" / "suite.json").read_text(encoding="utf-8"))
        task = copy.deepcopy(base_suite["tasks"][0])
        task["id"] = "retrieval_task"
        task["title"] = "Read manual through tool_output_reduction and retrieve omitted evidence"
        task["acceptance"] = {"command": ["python", "-c", "print('retrieval task ok')"], "expected_exit_code": 0, "timeout_s": 15}
        task["mock_script"] = {"steps": [
            {"tool": "read", "args": {"path": "manual.md"}},
            {"tool": "ief_evidence_get", "args": {"ref": "ief-evidence/call_chatcmpl-scripted1_1.txt", "start_line": 1, "end_line": 3}},
            {"text": "Retrieved evidence and finished."},
        ]}
        suite = copy.deepcopy(base_suite)
        suite["name"] = "ief-retrieval-suite"
        suite["tasks"] = [task]
        (sd / "suite.json").write_text(json.dumps(suite, indent=2), encoding="utf-8")
        exp = example_doc("example-ief-tool-reduction")
        exp["id"] = "example-ief-retrieval"
        exp["task_suite"] = "ief-retrieval-suite"
        exp["tasks"] = ["retrieval_task"]
        old = cfg.SUITES_DIR
        cfg.SUITES_DIR = suites
        try:
            run_dir, summary = run_experiment(exp, runs_dir=self.runs, run_id="integ-retrieval", experiment_path=str(self.tmp / "exp.json"), experiment_file_sha256="0" * 64)
        finally:
            cfg.SUITES_DIR = old
        self.assertEqual(summary["counts"]["success"], 1)
        trial = collect_trials(run_dir, load_run(run_dir))[0]
        evnames = [e.get("event") for e in trial["measurements"]["ief"]["events"]]
        self.assertIn("tool_reduction.applied", evnames)
        self.assertIn("tool_output_reduction.retrieval_tool_registered", evnames)
        self.assertIn("evidence.retrieved", evnames)
        retrieval = [e for e in trial["measurements"]["ief"]["events"] if e.get("event") == "evidence.retrieved"][-1]
        self.assertGreater(retrieval["chars"], 0)
        self.assertEqual(retrieval["ref"], "ief-evidence/call_chatcmpl-scripted1_1.txt")
        ops = trial["measurements"]["tool_operations"]
        self.assertIn("ief_evidence_get", [o.get("tool") for o in ops])
        ret_op = [o for o in ops if o.get("tool") == "ief_evidence_get"][0]
        self.assertEqual(ret_op["status"], "completed", ret_op)
        self.assertEqual(trial["classification"], "success")
        self.assertIn("ief-evidence/call_chatcmpl-scripted1_1.txt", trial["artifacts"]["files"])

    def test_task_memory_survives_real_context_compaction(self):
        from athelia_lab.engine import EngineTrial
        from athelia_lab.runner import prepare_trial_workspace
        _, doc = load_experiment_document("example-ief-task-memory")
        doc["tasks"] = ["pricing_audit"]
        res = resolve_experiment(doc)
        exp = res["experiment"]
        task = res["tasks"][0]
        ws = self.tmp / "compact-ws"
        td = self.tmp / "compact-td"
        fixture_root = (cfg.LAB_ROOT / res["suite"]["fixtures"][task["fixture"]]["path"]).resolve()
        prepare_trial_workspace(fixture_root, ws, task)
        trial = EngineTrial(trial_id="compact-probe", trial_dir=td, workspace=ws, task=task, experiment=exp, fixture_root=fixture_root, run_dir=self.tmp, plugins=res["plugins"])
        trial.prepare()
        try:
            st, resp = trial.api("POST", "/api/session", {"title": "compact-probe", "agent": "build", "model": {"id": exp["model"]["id"], "providerID": exp["provider"]["id"], "variant": exp["model"]["variant"]}})
            self.assertEqual(st, 200, resp)
            sid = resp["data"]["id"]

            def wait_idle(limit: float = 45.0) -> bool:
                deadline = time.time() + limit
                idle = 0
                while time.time() < deadline:
                    ok, active = trial.try_active(sid)
                    pok, perms = trial.try_permissions(sid)
                    if pok and perms:
                        trial._handle_permissions(sid, perms, set())
                    if ok and pok and not active and not perms:
                        idle += 1
                        if idle >= 3:
                            return True
                    else:
                        idle = 0
                    time.sleep(0.2)
                return False

            st, resp = trial.api("POST", f"/api/session/{sid}/prompt", {"text": task["prompt"]}, timeout=30)
            self.assertIn(st, (200, 201), resp)
            self.assertTrue(wait_idle(), "first prompt did not settle")
            st, resp = trial.api("POST", f"/api/session/{sid}/compact", {}, timeout=30)
            self.assertIn(st, (200, 201), resp)
            time.sleep(0.8)
            st, resp = trial.api("POST", f"/api/session/{sid}/prompt", {"text": "Continue."}, timeout=30)
            self.assertIn(st, (200, 201), resp)
            self.assertTrue(wait_idle(), "second prompt did not settle")
        finally:
            trial.close()
        ief_log = td / "engine" / "ief.jsonl"
        self.assertTrue(ief_log.is_file())
        events = [json.loads(l) for l in ief_log.read_text(encoding="utf-8").splitlines() if l.strip()]
        comp_events = [e for e in events if e.get("event") == "task_memory.compaction_preserved"]
        self.assertGreaterEqual(len(comp_events), 1)
        # IEF-01.1 local-first: compaction preserves state locally and never injects into system prompt.
        self.assertFalse(comp_events[-1]["injectedIntoCompactionContext"])
        self.assertTrue(comp_events[-1]["local_only"])
        self.assertFalse(comp_events[-1]["transmitted_to_prompt"])
        snaps = [e for e in events if e.get("event") == "task_memory.snapshot"]
        self.assertTrue(snaps, "task memory snapshots recorded locally")
        after = [e for e in snaps if int(e.get("compactionCount") or 0) >= 1][-1]
        snap = after.get("snapshot") or {}
        self.assertIn("pricing.py", json.dumps(snap.get("objective")) + json.dumps(snap.get("user_constraints")) + json.dumps(snap.get("relevant_files")))
        self.assertTrue(snap.get("user_constraints"), "user constraints must survive compaction")
        self.assertIn("Audit manual.md", json.dumps(snap.get("objective")))
        self.assertTrue(snap.get("established_facts"))
        # Normal snapshots remain local-only; any transmission must use a trailing non-system message
        # only when measurable reconstruction was required (never system prompt injection).
        for s in snaps:
            self.assertIn("local_only", s)
            if s.get("transmitted"):
                self.assertEqual(s.get("transmission_channel"), "trailing_assistant_message_not_system_prompt")
                self.assertFalse((s.get("reconstruction") or {}).get("objective_present", True))
        # Observed facts remain distinct from model interpretations after compaction.
        for item in (snap.get("established_facts") or []):
            self.assertTrue(item.get("observed"))
        for item in (snap.get("model_interpretations") or []):
            self.assertFalse(item.get("observed"))
        self.assertFalse([e for e in events if e.get("event") == "ief.error"])


if __name__ == "__main__":
    unittest.main()
