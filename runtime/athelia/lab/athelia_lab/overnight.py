"""ATH-ELIA-EXPERIMENT-01 overnight offline integration and validation campaign.

Everything in this module is offline-only and uses deterministic loopback scripted mocks.
No live provider, credential or paid service is contacted. Measurements validate integration,
laboratory mechanics and safety boundaries only; they are not real model intelligence, real
provider economics or evidence of real inference savings.
"""
from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from .config import (
    LAB_ROOT,
    SUITES_DIR,
    load_experiment_document,
    normalize_experiment,
    resolve_experiment,
)
from .benchmark import BenchmarkError, run_benchmark
from .ief_analysis import run_analysis, write_analysis_exports
from .runner import run_experiment
from .storage import collect_trials, load_run
from .util import atomic_write_json, remove_tree, sha256_file, tree_digest

CAMPAIGN_SCHEMA = "athelia.overnight.campaign.v1"
STRESS_SCHEMA = "athelia.overnight.stress.v1"

RUN_IDS = {
    "A_baseline": "oc-base-0001",
    "B_runtime_ief_disabled": "oc-runt-0002",
    "C_context_only": "oc-cont-0003",
    "D_execution_legacy_only": "oc-exec-0004",
    "E_combined_implemented": "oc-comb-0005",
    "F_combined_routed_simulated": "oc-rout-0006",
}
BENCH_IDS = {
    "A_baseline": "obench0-base",
    "B_runtime_ief_disabled": "obench1-runt",
    "C_context_only": "obench2-cont",
    "D_execution_legacy_only": "obench3-exec",
    "E_combined_implemented": "obench4-comb",
    "F_combined_routed_simulated": "obench5-rout",
}
ROUTING_CONFIG = {
    "mode": "simulated_offline",
    "policy": "sticky_failover",
    "failover_on_http_error": True,
    "providers": [
        {"id": "sim-alpha", "input_usd_per_million": 1.0, "output_usd_per_million": 2.0},
        {"id": "sim-beta", "input_usd_per_million": 0.6, "output_usd_per_million": 1.2},
    ],
}


def build_configs() -> list[dict[str, Any]]:
    """Build the six campaign configurations with identical suite/tasks/model/seed."""
    _, comb_raw = load_experiment_document("example-ief-combined")
    _, legacy_raw = load_experiment_document("example-runtime-combined")
    context_components = resolve_experiment(comb_raw)["experiment"]["ief_components"]
    legacy_components = resolve_experiment(legacy_raw)["experiment"]["ief_components"]
    combined_components = context_components + legacy_components
    configs = [
        {
            "key": "A_baseline", "label": "A - Existing OpenCode baseline",
            "harness": "opencode", "components": [], "provider_routing": None,
            "note": "Existing OpenCode harness, no Athelia runtime/plugins.",
        },
        {
            "key": "B_runtime_ief_disabled", "label": "B - Athelia runtime, IEF disabled",
            "harness": "athelia", "components": [], "provider_routing": None,
            "note": "Athelia runtime plugin installed, ief_components empty.",
        },
        {
            "key": "C_context_only", "label": "C - Context optimization only (IEF-01)",
            "harness": "athelia", "components": copy.deepcopy(context_components), "provider_routing": None,
            "note": "Six ATH-ELIA-IEF-01 context intelligence components only.",
        },
        {
            "key": "D_execution_legacy_only", "label": "D - Legacy execution hooks only (NOT IEF-02)",
            "harness": "athelia", "components": copy.deepcopy(legacy_components), "provider_routing": None,
            "note": "Legacy LAB-01 execution-hook components only. ATH-ELIA-IEF-02 is absent from the repository; this is a clearly labelled legacy substitute, not an IEF-02 result.",
            "unavailable_assignment": "ATH-ELIA-IEF-02",
        },
        {
            "key": "E_combined_implemented", "label": "E - Combined implemented IEF (six IEF-01 + four legacy hooks)",
            "harness": "athelia", "components": copy.deepcopy(combined_components), "provider_routing": None,
            "note": "Combined all implemented experimental components. Does not include an unimplemented IEF-02 execution optimizer.",
        },
        {
            "key": "F_combined_routed_simulated", "label": "F - Combined implemented IEF + simulated offline routing",
            "harness": "athelia", "components": copy.deepcopy(combined_components),
            "provider_routing": copy.deepcopy(ROUTING_CONFIG),
            "note": "Combined implemented components plus simulated_offline sticky_failover routing between two synthetic providers inside the scripted mock. NOT real provider routing, availability or billing.",
        },
    ]
    return configs


def build_experiment_doc(config: dict[str, Any]) -> dict[str, Any]:
    _, base_raw = load_experiment_document("example-ief-combined")
    doc = copy.deepcopy(base_raw)
    doc["id"] = "overnight-" + config["key"].lower().replace("_", "-")
    doc["version"] = "1.0.0"
    doc["title"] = "Overnight integration: " + config["label"]
    doc["description"] = (
        "ATH-ELIA-EXPERIMENT-01 offline scripted-mock integration configuration. "
        + config["note"]
        + " Not real model intelligence, provider economics or inference savings evidence."
    )
    doc["harness"] = config["harness"]
    doc["tasks"] = ["pricing_audit", "failing_tool_task"]
    doc["ief_components"] = copy.deepcopy(config["components"])
    doc.pop("ief_feature_flags", None)
    if config.get("provider_routing") is not None:
        doc["provider_routing"] = copy.deepcopy(config["provider_routing"])
    else:
        doc.pop("provider_routing", None)
    return doc


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, obj)


def _trial_tool_metrics(run_dir: Path) -> dict[str, Any]:
    try:
        run_doc = load_run(run_dir)
        trials = collect_trials(run_dir, run_doc)
    except Exception:
        return {
            "model_steps": 0, "tool_operations": 0, "failed_tool_operations": 0,
            "runtime_budget_events": 0, "verification_states": {}, "primary_requests": 0,
            "runtime_journal_events": {}, "total_duration_ms": 0,
        }
    out = {
        "model_steps": 0, "tool_operations": 0, "failed_tool_operations": 0,
        "runtime_budget_events": 0, "verification_states": Counter(), "primary_requests": 0,
        "runtime_journal_events": Counter(), "total_duration_ms": 0,
    }
    for t in trials:
        out["total_duration_ms"] += int(t.get("duration_ms") or 0)
        m = t.get("measurements") if isinstance(t.get("measurements"), dict) else {}
        out["model_steps"] += len(m.get("model_steps") or [])
        ops = m.get("tool_operations") or []
        out["tool_operations"] += len(ops)
        for op in ops:
            if not isinstance(op, dict):
                continue
            ec = op.get("exit_code")
            if op.get("status") == "failed" or (isinstance(ec, int) and ec != 0):
                out["failed_tool_operations"] += 1
        out["runtime_budget_events"] += len(m.get("runtime_budget_events") or [])
        ver_state = (t.get("verification") or {}).get("runtime_task_state") or "not_applicable"
        out["verification_states"][ver_state] += 1
        for r in (m.get("mock_requests") or []):
            if isinstance(r, dict) and r.get("primary") is not False:
                out["primary_requests"] += 1
        # Runtime journal counts are present in artifacts or measurement event counts; artifacts are
        # redacted JSONL and may be large, so use the summary event counts when available.
        counts = m.get("runtime_journal_event_counts")
        if isinstance(counts, dict):
            for k, v in counts.items():
                if isinstance(v, int):
                    out["runtime_journal_events"][str(k)] += v
    out["verification_states"] = dict(sorted(out["verification_states"].items()))
    out["runtime_journal_events"] = dict(sorted(out["runtime_journal_events"].items()))
    return out


def _row_summary(row: dict[str, Any], extras: dict[str, Any]) -> dict[str, Any]:
    cw = row["context"]["wire"]
    pm = cw.get("provider_confirmed_mock_usage") or {}
    pw = row["prefix"]["wire"]
    ov = row["overhead"]
    return {
        "run_id": row["run_id"],
        "mode": row["mode"],
        "harness": row["harness"],
        "ief_components": row["ief_components"],
        "trials": row["trials"],
        "context": {
            "wire_context_chars_total": cw.get("context_chars_total"),
            "wire_context_chars_mean_per_request": cw.get("context_chars_mean_per_request"),
            "request_chars_mean": cw.get("request_chars_mean"),
            "estimated_tokens_total": cw.get("estimated_context_tokens_total"),
            "estimated_tokens_mean_per_request": cw.get("estimated_context_tokens_mean_per_request"),
            "provider_mock_input_tokens_total": pm.get("input_tokens_total"),
            "provider_mock_input_tokens_mean_per_request": pm.get("input_tokens_mean_per_request"),
            "provider_mock_output_tokens_total": pm.get("output_tokens_total"),
            "engine_usage_ledger_cost_usd": pm.get("engine_usage_ledger_cost_usd"),
            "static_prefix_chars_mean": cw.get("static_prefix_chars_mean"),
            "estimated_tokens_saved_vs_baseline": (row.get("deltas_vs_baseline") or {}).get("estimated_context_tokens_total", {}).get("saved"),
            "wire_context_chars_saved_vs_baseline": (row.get("deltas_vs_baseline") or {}).get("context_chars_total", {}).get("saved"),
            "provider_mock_input_saved_vs_baseline": (row.get("deltas_vs_baseline") or {}).get("provider_confirmed_mock_input_tokens_total", {}).get("saved"),
        },
        "duplicate_context": {
            "file_cache_hits": row["file_cache"].get("hits"),
            "file_cache_misses": row["file_cache"].get("misses"),
            "file_cache_invalidations": row["file_cache"].get("invalidations"),
            "file_cache_marker_elided_chars": row["file_cache"].get("marker_elided_chars"),
            "dedup_unique_duplicate_calls": row["context_dedup"].get("unique_duplicate_calls"),
            "dedup_max_elided_chars_per_request": row["context_dedup"].get("max_elided_chars_per_request"),
            "baseline_repeated_read_operations": row["file_cache"].get("baseline_repeated_read_operations"),
            "legacy_observation_dedup_saved_chars": row["context_dedup"].get("legacy_observation_dedup_saved_chars"),
            "tool_reduction_saved_chars": row["tool_reduction"].get("saved_chars_total"),
            "tool_reduction_events": row["tool_reduction"].get("events"),
        },
        "prefix": {
            "static_prefix_retention_ratio": pw.get("static_prefix_retention_ratio"),
            "static_prefix_identical_pairs": pw.get("static_prefix_identical_pairs"),
            "pairs": pw.get("pairs"),
            "byte_identical_request_prefix_retention_mean": cw.get("context_prefix_retention_ratio_mean"),
            "byte_identical_request_prefix_retention_min": cw.get("context_prefix_retention_ratio_min"),
            "byte_identical_request_prefix_exact_pairs": cw.get("context_prefix_exact_pairs"),
            "strict_message_prefix_exact_ratio": pw.get("messages_prefix_exact_ratio"),
            "provider_cache_hit_status": (pw.get("provider_cache_hit") or {}).get("status"),
        },
        "overhead": {
            "status": ov.get("status"),
            "hook_processing_ms_total": ov.get("hook_processing_ms_total"),
            "hook_processing_ms_mean": ov.get("hook_processing_ms_mean"),
            "hook_processing_ms_max": ov.get("hook_processing_ms_max"),
            "plugin_process_rss_bytes_last": ov.get("plugin_process_rss_bytes_last"),
            "plugin_process_rss_bytes_max": ov.get("plugin_process_rss_bytes_max"),
            "mean_trial_duration_ms": ov.get("mean_trial_duration_ms"),
            "ief_telemetry_artifact_bytes": ov.get("ief_telemetry_artifact_bytes"),
            "evidence_artifact_bytes": ov.get("evidence_artifact_bytes"),
        },
        "verification": {
            "information_preservation_all_checks_pass": row["information_preservation"].get("all_checks_pass"),
            "acceptance_outcome_preserved": row["acceptance_outcome_comparison"].get("acceptance_outcome_preserved"),
            "regressions": row["acceptance_outcome_comparison"].get("regressions"),
            "improvements": row["acceptance_outcome_comparison"].get("improvements"),
            "trials": extras.get("tool_metrics", {}),
        },
        "context_accounting": {
            "status": row["context_accounting"].get("status"),
            "estimated_final_tokens_mean_per_request": row["context_accounting"].get("estimated_final_tokens_mean_per_request"),
            "provider_confirmed_mock_input_tokens_mean_per_request": row["context_accounting"].get("provider_confirmed_mock_input_tokens_mean_per_request"),
        },
        "task_memory": {
            "status": row["task_memory"].get("status"),
            "last_memory_chars": row["task_memory"].get("last_memory_chars"),
            "observed_vs_inferred_separated": row["task_memory"].get("observed_vs_inferred_separated"),
            "compaction_preserved_events": row["task_memory"].get("compaction_preserved_events"),
        },
        "tool_result_availability": row["tool_result_availability"],
        "routing": row.get("routing"),
        "legacy_components": row["legacy_components"],
    }


def _bench_tool_metrics(agg: dict[str, Any]) -> dict[str, Any]:
    out = {
        "model_steps": 0, "tool_operations": 0, "failed_tool_operations": 0,
        "runtime_budget_events": 0, "verification_states": Counter(), "primary_requests": 0,
        "total_duration_ms": 0,
    }
    for tr in agg.get("task_results") or []:
        lrd = tr.get("lab_run_dir")
        if not isinstance(lrd, str):
            continue
        tm = _trial_tool_metrics(Path(lrd))
        for k in ("model_steps", "tool_operations", "failed_tool_operations", "runtime_budget_events", "primary_requests", "total_duration_ms"):
            out[k] += int(tm.get(k) or 0)
        for k, v in (tm.get("verification_states") or {}).items():
            out["verification_states"][k] += v
    out["verification_states"] = dict(sorted(out["verification_states"].items()))
    return out


def run_campaign(out_dir: Path) -> dict[str, Any]:
    """Run configurations A-F on the same lab tasks and smoke benchmark, saving evidence."""
    out_dir = Path(out_dir).resolve()
    experiments_dir = out_dir / "experiments"
    runs_dir = out_dir / "runs"
    experiments_dir.mkdir(parents=True, exist_ok=True)
    runs_dir.mkdir(parents=True, exist_ok=True)
    configs = build_configs()
    started = time.time()
    campaign_rows: dict[str, Any] = {}
    bench_docs: dict[str, Any] = {}
    exp_paths: dict[str, dict[str, Any]] = {}

    for cfg in configs:
        key = cfg["key"]
        doc = build_experiment_doc(cfg)
        doc = normalize_experiment(doc)  # fail closed before writing/running
        # normalize_experiment adds _meta_mode; not serialized to experiment file.
        serializable = {k: v for k, v in doc.items() if not k.startswith("_")}
        serializable["schema_version"] = "athelia.lab.experiment.v1"
        exp_path = experiments_dir / f"{key}.json"
        _write_json(exp_path, serializable)
        exp_sha = sha256_file(exp_path)
        exp_paths[key] = {"path": str(exp_path), "sha256": exp_sha, "experiment_id": serializable["id"]}
        run_id = RUN_IDS[key]
        run_dir, _summary = run_experiment(
            serializable, runs_dir=runs_dir, run_id=run_id,
            experiment_path=str(exp_path), experiment_file_sha256=exp_sha,
            keep_workspaces=False,
        )
        cfg["run_dir"] = str(run_dir)
        cfg["run_id"] = run_id
        print(f"[campaign] {key} lab run complete: {run_dir}", file=sys.stderr, flush=True)

    # Main comparison for pricing_audit + failing_tool_task across A-F.
    main_dirs = [cfg["run_dir"] for cfg in configs]
    main_analysis = run_analysis(main_dirs)
    write_analysis_exports(
        main_analysis,
        out_json=out_dir / "overnight-comparison.json",
        out_md=out_dir / "overnight-comparison.md",
    )

    # Benchmark smoke (6 tasks, one per category) across A-F using identical fixtures/scripts.
    bench_agg_paths: list[str] = []
    for cfg in configs:
        key = cfg["key"]
        components_payload = [{"id": c["id"], "params": c.get("params", {})} for c in cfg["components"]]
        agg_path, doc = run_benchmark(
            "smoke", harness=cfg["harness"], ief_components=components_payload,
            provider_routing=cfg.get("provider_routing"), repetitions=1, seed=20261215,
            runs_dir=runs_dir, bench_run_id=BENCH_IDS[key], keep_workspaces=False,
        )
        copy_path = out_dir / f"bench-{key}.json"
        _write_json(copy_path, doc)
        bench_agg_paths.append(str(copy_path))
        bench_docs[key] = doc
        bench_docs[key]["_copied_aggregate_path"] = str(copy_path)
        print(f"[campaign] {key} benchmark smoke complete: {doc['summary'].get('passed')}/{doc['summary'].get('tasks')}", file=sys.stderr, flush=True)
    bench_analysis = run_analysis(bench_agg_paths)
    write_analysis_exports(
        bench_analysis,
        out_json=out_dir / "overnight-benchmark-comparison.json",
        out_md=out_dir / "overnight-benchmark-comparison.md",
    )

    main_rows = {r["run_id"]: r for r in main_analysis["comparison"]["rows"]}
    bench_rows = {r["run_id"]: r for r in bench_analysis["comparison"]["rows"]}
    for idx, cfg in enumerate(configs):
        key = cfg["key"]
        row = main_rows[cfg["run_id"]]
        tm = _trial_tool_metrics(Path(cfg["run_dir"]))
        campaign_rows[key] = {
            "label": cfg["label"],
            "note": cfg["note"],
            "unavailable_assignment": cfg.get("unavailable_assignment"),
            "run_id": cfg["run_id"],
            "experiment": exp_paths[key],
            "provider_routing_enabled": cfg.get("provider_routing") is not None,
            "main": _row_summary(row, {"tool_metrics": tm}),
        }
        # Benchmark row lookup: ief_analysis prefixes benchmark run ids with "bench:".
        bench_rid = f"bench:{BENCH_IDS[key]}"
        brow = bench_rows.get(bench_rid)
        agg = bench_docs[key]
        if brow is not None:
            campaign_rows[key]["benchmark"] = _row_summary(brow, {"tool_metrics": _bench_tool_metrics(agg)})
        campaign_rows[key]["benchmark"]["summary"] = agg.get("summary")
        campaign_rows[key]["benchmark"]["protected_files_unchanged"] = agg.get("protected_files_unchanged")
        campaign_rows[key]["benchmark"]["profile"] = "smoke"
        campaign_rows[key]["benchmark"]["run_id"] = BENCH_IDS[key]
        campaign_rows[key]["benchmark"]["evidence_scope"] = agg.get("evidence_scope")

    summary = {
        "schema_version": CAMPAIGN_SCHEMA,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.time() - started, 2),
        "data_classification": "measured_offline_scripted_mock",
        "offline_only": True,
        "live_inference": False,
        "spend_usd": 0.0,
        "evidence_scope": "Offline scripted-mock integration campaign only. Routing is simulated offline. Context reductions are offline measurements, not real inference savings or quality improvement; the 30-50% aspirational target is not established.",
        "missing_assignments_observed": ["ATH-ELIA-IEF-02", "ATH-ELIA-INFERENCE-01"],
        "config_order": [c["key"] for c in configs],
        "configs": campaign_rows,
        "main_comparison": {
            "json": str(out_dir / "overnight-comparison.json"),
            "md": str(out_dir / "overnight-comparison.md"),
            "tasks": ["pricing_audit", "failing_tool_task"],
        },
        "benchmark_comparison": {
            "json": str(out_dir / "overnight-benchmark-comparison.json"),
            "md": str(out_dir / "overnight-benchmark-comparison.md"),
            "profile": "smoke",
            "tasks": 6,
        },
    }
    _write_json(out_dir / "overnight-campaign-summary.json", summary)
    (out_dir / "overnight-campaign-summary.md").write_text(render_campaign_markdown(summary), encoding="utf-8", newline="\n")
    return summary


def _fmt_num(v: Any, digits: int = 2) -> str:
    if isinstance(v, bool) or v is None:
        return "n/a"
    if isinstance(v, (int, float)):
        return f"{v:,.{digits}f}"
    return str(v)


def _pct(v: Any) -> str:
    if isinstance(v, (int, float)):
        return f"{v * 100:.1f}%"
    return "n/a"


def render_campaign_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# ATH-ELIA-EXPERIMENT-01 offline integration campaign",
        "",
        f"Generated {summary['generated_at']}  |  classification **{summary['data_classification']}**  |  live inference **off**  |  live spend **$0**",
        "",
        f"> {summary['evidence_scope']}",
        "",
        "Missing assignments observed in repository/history/reports: `ATH-ELIA-IEF-02`, `ATH-ELIA-INFERENCE-01`. Configuration D is a clearly labelled legacy LAB-01 execution-hook substitute, not IEF-02. Configuration F uses **simulated_offline** routing inside the scripted mock, not real provider routing.",
        "",
        "## Main lab campaign (pricing_audit + failing_tool_task, identical scripted fixtures/scripts)",
        "",
        "| Config | Run | Trials accepted/verified | Wire context chars total | Est. tokens saved vs A | Mock-provider input tokens saved vs A | Static prefix retention | Byte-prefix retention mean | Hook ms total | Routing | Info checks pass | Acceptance preserved |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---|---|---|",
    ]
    for key in summary["config_order"]:
        c = summary["configs"][key]
        m = c["main"]
        t = m["trials"]
        rt = m.get("routing") or {}
        rs = "off" if rt.get("status") != "measured_simulated_offline_routing" else f"simulated {rt.get('provider_request_counts')} failovers={rt.get('failover_events')}"
        lines.append(
            f"| {key} | `{m['run_id']}` | {t.get('accepted')}/{t.get('submitted')} accepted, {t.get('independently_verified_successes')} verified | "
            f"{_fmt_num(m['context'].get('wire_context_chars_total'), 0)} | {_fmt_num(m['context'].get('estimated_tokens_saved_vs_baseline'), 0)} | "
            f"{_fmt_num(m['context'].get('provider_mock_input_saved_vs_baseline'), 0)} | {_pct(m['prefix'].get('static_prefix_retention_ratio'))} | "
            f"{_pct(m['prefix'].get('byte_identical_request_prefix_retention_mean'))} | {_fmt_num(m['overhead'].get('hook_processing_ms_total'), 2)} | {rs} | "
            f"{m['verification'].get('information_preservation_all_checks_pass')} | {m['verification'].get('acceptance_outcome_preserved')} |"
        )
    lines += [
        "",
        "## Benchmark smoke campaign (6 tasks, one per category; hidden acceptance+regression checks)",
        "",
        "| Config | Passed | Agent failures | Infra failures | Wire context chars total | Est. tokens saved vs A | Mock-provider input tokens saved vs A | Static prefix retention | Hook ms total | Acceptance preserved | Protected files unchanged |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for key in summary["config_order"]:
        c = summary["configs"][key]
        b = c["benchmark"]
        s = b.get("summary") or {}
        lines.append(
            f"| {key} | {s.get('passed')}/{s.get('tasks')} | {s.get('agent_failures')} | {s.get('infrastructure_failures')} | "
            f"{_fmt_num(b['context'].get('wire_context_chars_total'), 0)} | {_fmt_num(b['context'].get('estimated_tokens_saved_vs_baseline'), 0)} | "
            f"{_fmt_num(b['context'].get('provider_mock_input_saved_vs_baseline'), 0)} | {_pct(b['prefix'].get('static_prefix_retention_ratio'))} | "
            f"{_fmt_num(b['overhead'].get('hook_processing_ms_total'), 2)} | {b['verification'].get('acceptance_outcome_preserved')} | {b.get('protected_files_unchanged')} |"
        )
    lines += [
        "",
        "## Notes",
        "",
        "- All runs are offline deterministic loopback scripted-mock runs. Mock-provider input tokens are synthetic usage counters; estimated tokens use `ceil(chars/4)`. They are separate labelled measurements.",
        "- No provider cache hit is claimed. Byte-identical prefix retention is local serialization measurement only.",
        "- Hook timing and process memory (where available in detailed JSON) are shared engine-process samples; baseline has no IEF plugin so plugin overhead is not applicable.",
        "- Simulated routing decisions are logged by the scripted mock and are not evidence of real provider availability, quality, billing or failover behavior.",
        "- Benchmark smoke tasks are small; lack of savings opportunities is an honest result, not a defect.",
        "",
    ]
    return "\n".join(lines)


# ================================================================================================
# Bounded stress scenarios (offline deterministic, temporary synthetic suite/fixture)
# ================================================================================================
STRESS_FIXTURE_ID = "overnight_stress_repo_v1"
STRESS_SUITE_NAME = "overnight-stress-suite"
STRESS_SUITE_VERSION = "1.0.0"
STRESS_MODULE_COUNT = 120
STRESS_LARGE_MANUAL_LINES = 3200


def _stress_fixture_dir() -> Path:
    return LAB_ROOT / "fixtures" / STRESS_FIXTURE_ID


def _stress_suite_file() -> Path:
    return SUITES_DIR / STRESS_SUITE_NAME / "suite.json"


def _generate_stress_fixture(root: Path) -> None:
    if root.exists():
        remove_tree(root)
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    for i in range(STRESS_MODULE_COUNT):
        lines = [
            f"# deterministic bounded stress module {i:03d}",
            f"MODULE_INDEX = {i}",
            f"def describe_{i:03d}():",
            f"    return 'module-{i:03d}'",
            "",
        ]
        (root / "src" / f"mod_{i:03d}.py").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    manual_lines = []
    for i in range(STRESS_LARGE_MANUAL_LINES):
        manual_lines.append(
            f"Section {i:04d}: Athelia bounded stress handbook line with deterministic filler text "
            f"for large-output read/reduction verification (marker={i * 7919 % 10007:04d})."
        )
    (root / "manual_large.md").write_text("\n".join(manual_lines) + "\n", encoding="utf-8", newline="\n")
    (root / "notes.txt").write_text("version=1\n", encoding="utf-8", newline="\n")
    (root / "README.md").write_text(
        "# Overnight bounded stress fixture\n\nTemporary deterministic fixture generated by the offline stress harness.\n",
        encoding="utf-8", newline="\n")
    (root / "tests" / "test_ok.py").write_text(
        "import unittest\n\nclass BaselineTests(unittest.TestCase):\n"
        "    def test_baseline_ok(self):\n        self.assertTrue(True)\n",
        encoding="utf-8", newline="\n")


def _stress_suite_doc(fixture_digest: str) -> dict[str, Any]:
    unit_cmd = ["python", "-m", "unittest", "discover", "-s", "tests", "-v"]
    revision_check = [
        "python", "-c",
        "import pathlib; assert 'version=2' in pathlib.Path('notes.txt').read_text(encoding='utf-8'); print('revision-ok')",
    ]
    return {
        "schema_version": "athelia.lab.suite.v1",
        "name": STRESS_SUITE_NAME,
        "version": STRESS_SUITE_VERSION,
        "description": "Bounded deterministic stress scenarios generated by run_overnight_campaign.py; temporary lab fixture, offline scripted mock only.",
        "fixture_revision": STRESS_FIXTURE_ID,
        "fixtures": {
            STRESS_FIXTURE_ID: {"path": f"fixtures/{STRESS_FIXTURE_ID}", "digest": "sha256:" + fixture_digest},
        },
        "evaluation": {"grader": "athelia.lab.grader.v1"},
        "tasks": [
            {
                "id": "large_repo_large_output", "version": "1.0.0",
                "title": "Large bounded repository and large tool output with repeated read",
                "prompt": "Inspect the large bounded repository and manual, update notes.txt to version 2, and verify tests.",
                "fixture": STRESS_FIXTURE_ID,
                "acceptance": {"command": unit_cmd, "expected_exit_code": 0, "timeout_s": 30, "required_changed_paths": ["notes.txt"]},
                "mock_script": {"steps": [
                    {"tool": "read", "args": {"path": "manual_large.md"}},
                    {"tool": "read", "args": {"path": "manual_large.md"}},
                    {"tool": "read", "args": {"path": "src/mod_000.py"}},
                    {"tool": "read", "args": {"path": "src/mod_001.py"}},
                    {"tool": "read", "args": {"path": "notes.txt"}},
                    {"tool": "edit", "args": {"path": "notes.txt", "oldString": "version=1", "newString": "version=2"}},
                    {"tool": "shell", "args": {"command": "python -m unittest discover -s tests -v"}},
                    {"text": "Inspected the bounded large repository, updated notes.txt to version 2, and tests pass."},
                ]},
            },
            {
                "id": "long_conversation", "version": "1.0.0",
                "title": "Long bounded conversation over many distinct files",
                "prompt": "Review twelve modules in sequence and summarize observations.",
                "fixture": STRESS_FIXTURE_ID,
                "acceptance": {"command": unit_cmd, "expected_exit_code": 0, "timeout_s": 30, "required_changed_paths": []},
                "mock_script": {"steps": [
                    {"tool": "read", "args": {"path": f"src/mod_{i:03d}.py"}} for i in range(12)
                ] + [{"text": "Reviewed twelve deterministic modules."}]},
            },
            {
                "id": "changed_workspace_revision", "version": "1.0.0",
                "title": "File changes between reads (shell uncertain state invalidation)",
                "prompt": "Read notes.txt, update it via shell, then read it again.",
                "fixture": STRESS_FIXTURE_ID,
                "acceptance": {"command": revision_check, "expected_exit_code": 0, "timeout_s": 20, "required_changed_paths": []},
                "mock_script": {"steps": [
                    {"tool": "read", "args": {"path": "notes.txt"}},
                    {"tool": "shell", "args": {"command": "python -c \"import pathlib; pathlib.Path('notes.txt').write_text('version=2', encoding='utf-8')\""}},
                    {"tool": "read", "args": {"path": "notes.txt"}},
                    {"text": "Read notes.txt again after the shell revision change."},
                ]},
            },
            {
                "id": "retry_429_then_success", "version": "1.0.0",
                "title": "Simulated HTTP 429 then retry/failover success",
                "prompt": "Update notes.txt to version 3 and verify tests.",
                "fixture": STRESS_FIXTURE_ID,
                "acceptance": {"command": unit_cmd, "expected_exit_code": 0, "timeout_s": 30, "required_changed_paths": ["notes.txt"]},
                "mock_script": {"steps": [
                    {"http_error": {"status": 429, "message": "simulated provider rate limit"}},
                    {"tool": "read", "args": {"path": "notes.txt"}},
                    {"tool": "edit", "args": {"path": "notes.txt", "oldString": "version=1", "newString": "version=3"}},
                    {"tool": "shell", "args": {"command": "python -m unittest discover -s tests -v"}},
                    {"text": "Recovered after simulated rate limit and updated notes.txt to version 3."},
                ]},
            },
            {
                "id": "retry_exhaustion_503", "version": "1.0.0",
                "title": "Bounded retry exhaustion with simulated HTTP 503",
                "prompt": "Update notes.txt to version 4 and verify tests.",
                "fixture": STRESS_FIXTURE_ID,
                "acceptance": {"command": unit_cmd, "expected_exit_code": 0, "timeout_s": 30, "required_changed_paths": ["notes.txt"]},
                "mock_script": {"steps": [
                    {"http_error": {"status": 503, "message": "simulated provider unavailable"}} for _ in range(8)
                ]},
            },
        ],
    }


def _stress_doc(config: dict[str, Any], tasks: list[str], exp_id: str) -> dict[str, Any]:
    doc = build_experiment_doc(config)
    doc["id"] = exp_id
    doc["title"] = "Stress: " + exp_id
    doc["description"] = "Bounded offline stress scenario using the temporary deterministic stress suite; scripted mock only."
    doc["task_suite"] = STRESS_SUITE_NAME
    doc["task_suite_version"] = STRESS_SUITE_VERSION
    doc["tasks"] = tasks
    doc["repository_fixture_revision"] = STRESS_FIXTURE_ID
    doc["limits"] = {
        "max_steps": 24, "max_execution_duration_s": 90.0, "max_estimated_cost_usd": 2.0,
        "max_requests": 24, "max_tokens": None,
    }
    return doc


def _summarize_stress_run(run_dir: Path) -> dict[str, Any]:
    run_doc = load_run(run_dir)
    trials = collect_trials(run_dir, run_doc)
    out_trials = []
    for t in trials:
        m = t.get("measurements") if isinstance(t.get("measurements"), dict) else {}
        ief = m.get("ief") if isinstance(m.get("ief"), dict) else {}
        events = [e for e in (ief.get("events") or []) if isinstance(e, dict)]
        event_counts = Counter(str(e.get("event")) for e in events)
        fc_reasons = Counter(str(e.get("reason")) for e in events if e.get("event") == "file_cache.invalidated")
        routing = {}
        routed = [r for r in (m.get("mock_requests") or []) if isinstance(r, dict) and r.get("routing_simulated")]
        if routed:
            routing = {
                "requests_routed": len(routed),
                "provider_counts": dict(sorted(Counter(str(r.get("routed_provider_id")) for r in routed).items())),
                "reasons": dict(sorted(Counter(str(r.get("routing_reason")) for r in routed).items())),
                "outcomes": dict(sorted(Counter(str(r.get("routing_outcome")) for r in routed).items())),
                "failover_events": sum(1 for r in routed if str(r.get("routing_reason")).startswith("failover_after_http_error")),
            }
        out_trials.append({
            "trial_id": t.get("trial_id"), "task_id": t.get("task_id"),
            "classification": t.get("classification"), "failure_category": t.get("failure_category"),
            "acceptance_passed": bool((t.get("acceptance") or {}).get("passed")),
            "acceptance_ran": bool((t.get("acceptance") or {}).get("ran")),
            "verification_state": (t.get("verification") or {}).get("runtime_task_state"),
            "limit_triggered": (t.get("execution") or {}).get("limit_triggered"),
            "interrupted_by_lab": bool((t.get("execution") or {}).get("interrupted_by_lab")),
            "duration_ms": t.get("duration_ms"),
            "model_steps": len(m.get("model_steps") or []),
            "tool_operations": len(m.get("tool_operations") or []),
            "primary_mock_requests": sum(1 for r in (m.get("mock_requests") or []) if isinstance(r, dict) and r.get("primary") is not False),
            "runtime_budget_events": len(m.get("runtime_budget_events") or []),
            "runtime_journal_event_counts": m.get("runtime_journal_event_counts") or {},
            "ief_event_counts": dict(sorted(event_counts.items())),
            "file_cache_invalidations_by_reason": dict(sorted(fc_reasons.items())),
            "file_cache": (ief.get("summary") or {}).get("file_cache"),
            "tool_reduction": (ief.get("summary") or {}).get("tool_reduction"),
            "task_memory": {k: (ief.get("summary") or {}).get("task_memory", {}).get(k) for k in ("snapshots", "last_memory_chars", "observed_vs_inferred_separated", "last_verification_status")} if ief else None,
            "routing": routing or None,
            "infra_error": t.get("infra_error"),
            "error": t.get("error"),
            "artifacts": sorted((t.get("artifacts") or {}).get("files", {}).keys()) if isinstance((t.get("artifacts") or {}).get("files"), dict) else [],
        })
    return {
        "run_id": run_doc.get("run_id"), "mode": run_doc.get("mode"),
        "classification_counts": dict(sorted(Counter(str(t.get("classification")) for t in trials).items())),
        "trials": out_trials,
    }


def run_stress(out_dir: Path) -> dict[str, Any]:
    """Run bounded offline stress/failure scenarios, saving evidence and cleaning temp fixture."""
    out_dir = Path(out_dir).resolve()
    stress_dir = out_dir / "stress"
    runs_dir = stress_dir / "runs"
    exp_dir = stress_dir / "experiments"
    runs_dir.mkdir(parents=True, exist_ok=True)
    exp_dir.mkdir(parents=True, exist_ok=True)
    configs = {c["key"]: c for c in build_configs()}
    started = time.time()
    fixture_dir = _stress_fixture_dir()
    suite_file = _stress_suite_file()
    scenarios: dict[str, Any] = {}
    suite_snapshot_path = stress_dir / "stress-suite.json"
    fixture_manifest_path = stress_dir / "stress-fixture-manifest.json"
    try:
        _generate_stress_fixture(fixture_dir)
        fixture_digest = tree_digest(fixture_dir)
        manifest = {
            "fixture": STRESS_FIXTURE_ID,
            "tree_digest": fixture_digest,
            "module_count": STRESS_MODULE_COUNT,
            "large_manual_lines": STRESS_LARGE_MANUAL_LINES,
            "files": [],
        }
        for p in sorted(fixture_dir.rglob("*")):
            if p.is_file():
                b = p.read_bytes()
                manifest["files"].append({
                    "path": p.relative_to(fixture_dir).as_posix(), "bytes": len(b),
                    "sha256": hashlib.sha256(b).hexdigest(),
                })
        _write_json(fixture_manifest_path, manifest)
        suite_doc = _stress_suite_doc(fixture_digest)
        suite_file.parent.mkdir(parents=True, exist_ok=True)
        _write_json(suite_file, suite_doc)
        _write_json(suite_snapshot_path, suite_doc)

        def run_named(name: str, cfg_key: str, tasks: list[str], run_id: str) -> dict[str, Any]:
            cfg = configs[cfg_key]
            doc = normalize_experiment(_stress_doc(cfg, tasks, f"stress-{name.lower()}"))
            serial = {k: v for k, v in doc.items() if not k.startswith("_")}
            serial["schema_version"] = "athelia.lab.experiment.v1"
            exp_path = exp_dir / f"{name}.json"
            _write_json(exp_path, serial)
            rdir, _ = run_experiment(
                serial, runs_dir=runs_dir, run_id=run_id, experiment_path=str(exp_path),
                experiment_file_sha256=sha256_file(exp_path), keep_workspaces=False,
            )
            res = _summarize_stress_run(rdir)
            res["config_key"] = cfg_key
            res["tasks"] = tasks
            res["run_dir"] = str(rdir)
            print(f"[stress] {name}: {res['classification_counts']}", file=sys.stderr, flush=True)
            return res

        # 1. Large bounded repo + repeated large read (C) and combined+routed (F)
        scenarios["large_repo_large_output_context_only"] = run_named(
            "large_repo_large_output_context_only", "C_context_only", ["large_repo_large_output"], "stress-large-c1")
        scenarios["large_repo_large_output_combined_routed"] = run_named(
            "large_repo_large_output_combined_routed", "F_combined_routed_simulated", ["large_repo_large_output"], "stress-large-f1")
        # 2. Long conversation bounded (13 primary steps, 12 distinct files)
        scenarios["long_conversation_context_only"] = run_named(
            "long_conversation_context_only", "C_context_only", ["long_conversation"], "stress-long-c1")
        # 3. Changed workspace revision between reads via shell
        scenarios["changed_workspace_revision_context_only"] = run_named(
            "changed_workspace_revision_context_only", "C_context_only", ["changed_workspace_revision"], "stress-rev-c1")
        # 4. Simulated 429 then retry/failover success under combined routed config
        scenarios["retry_429_then_success_routed"] = run_named(
            "retry_429_then_success_routed", "F_combined_routed_simulated", ["retry_429_then_success"], "stress-r429-f1")
        # 5. Bounded retry exhaustion with simulated 503 and routing
        scenarios["retry_exhaustion_503_routed"] = run_named(
            "retry_exhaustion_503_routed", "F_combined_routed_simulated", ["retry_exhaustion_503"], "stress-r503-f1")

        # 6. Concurrent lab runs (two independent engine/mock stacks simultaneously, bounded to 2).
        _, cdoc = load_experiment_document("example-ief-combined")
        cdoc = copy.deepcopy(cdoc)
        cdoc["tasks"] = ["pricing_audit"]
        _, fdoc = load_experiment_document("example-ief-routed-simulated")
        fdoc = copy.deepcopy(fdoc)
        fdoc["tasks"] = ["pricing_audit"]
        cdoc = normalize_experiment(cdoc)
        fdoc = normalize_experiment(fdoc)
        for key, doc in (("concurrent_c", cdoc), ("concurrent_f", fdoc)):
            serial = {k: v for k, v in doc.items() if not k.startswith("_")}
            serial["schema_version"] = "athelia.lab.experiment.v1"
            ep = exp_dir / f"{key}.json"
            _write_json(ep, serial)
        conc_meta = {
            "concurrent_c": (str(exp_dir / "concurrent_c.json"), sha256_file(exp_dir / "concurrent_c.json"), "stress-conc-c1", cdoc),
            "concurrent_f": (str(exp_dir / "concurrent_f.json"), sha256_file(exp_dir / "concurrent_f.json"), "stress-conc-f1", fdoc),
        }
        conc_start = time.time()

        def _run_conc(key: str) -> tuple[str, Path, dict[str, Any]]:
            ep, sha, rid, doc = conc_meta[key]
            serial = {k: v for k, v in doc.items() if not k.startswith("_")}
            serial["schema_version"] = "athelia.lab.experiment.v1"
            rdir, _ = run_experiment(serial, runs_dir=runs_dir, run_id=rid, experiment_path=ep, experiment_file_sha256=sha, keep_workspaces=False)
            return key, rdir, _summarize_stress_run(rdir)

        conc_results: dict[str, Any] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(_run_conc, k) for k in ("concurrent_c", "concurrent_f")]
            for fut in concurrent.futures.as_completed(futs):
                key, rdir, res = fut.result()
                res["config_key"] = "C_context_only" if key == "concurrent_c" else "F_combined_routed_simulated"
                res["tasks"] = ["pricing_audit"]
                res["run_dir"] = str(rdir)
                conc_results[key] = res
        scenarios["concurrent_two_sessions"] = {
            "elapsed_ms": round((time.time() - conc_start) * 1000),
            "max_parallel": 2,
            "isolated_run_ids": ["stress-conc-c1", "stress-conc-f1"],
            "runs": conc_results,
            "all_success_verified": all(
                all(t.get("classification") == "success" and t.get("verification_state") == "verified" for t in r["trials"])
                for r in conc_results.values()
            ),
        }

        # 7-9. Existing lab failure/interrupt/budget scenarios (same runner, no synthetic fixture needed).
        for name, exp_name, task_filter, run_id in (
            ("interrupted_task", "example-interrupted", None, "stress-int-c1"),
            ("budget_exhausted", "example-budget-exhausted", None, "stress-bud-c1"),
            ("verification_failure", "example-runtime-pricing", ["pricing_tax_wrong"], "stress-ver-c1"),
        ):
            ep, rawdoc = load_experiment_document(exp_name)
            epath, sha = _stress_copy_experiment(rawdoc, exp_dir / f"{name}.json")
            rdir, _ = run_experiment(
                rawdoc, runs_dir=runs_dir, run_id=run_id, task_filter=task_filter,
                experiment_path=epath, experiment_file_sha256=sha, keep_workspaces=False,
            )
            res = _summarize_stress_run(rdir)
            res["tasks"] = task_filter or rawdoc.get("tasks") or []
            res["run_dir"] = str(rdir)
            scenarios[name] = res
            print(f"[stress] {name}: {res['classification_counts']}", file=sys.stderr, flush=True)

        summary = {
            "schema_version": STRESS_SCHEMA,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "elapsed_s": round(time.time() - started, 2),
            "data_classification": "measured_offline_scripted_mock",
            "offline_only": True,
            "live_inference": False,
            "spend_usd": 0.0,
            "bounded_limits": {
                "concurrent_sessions_max": 2,
                "large_repo_files": STRESS_MODULE_COUNT + 5,
                "large_manual_lines": STRESS_LARGE_MANUAL_LINES,
                "synthetic_suite": STRESS_SUITE_NAME,
                "temporary_fixture_removed_after_run": True,
                "retry_attempts_bounded_by_runtime_max_retries": 2,
                "max_execution_duration_s_per_trial": 90,
            },
            "stress_fixture_manifest": str(fixture_manifest_path),
            "stress_suite_snapshot": str(suite_snapshot_path),
            "scenarios": scenarios,
            "notes": [
                "Temporary synthetic fixture/suite is generated inside the lab tree for the scenario run and removed afterwards; manifest + suite snapshot are preserved for reproducibility.",
                "Every scenario uses the deterministic loopback scripted mock only; simulated HTTP errors and simulated routing are not real provider failures or real failover.",
                "Runtime verify suite separately exercises crash recovery, trust/policy, network denial, concurrency and retry/budget edges at plugin level.",
            ],
        }
        _write_json(stress_dir / "stress-results.json", summary)
        (stress_dir / "stress-results.md").write_text(render_stress_markdown(summary), encoding="utf-8", newline="\n")
        return summary
    finally:
        try:
            if fixture_dir.exists():
                remove_tree(fixture_dir)
            suite_dir = suite_file.parent
            if suite_dir.exists():
                remove_tree(suite_dir)
        except Exception:
            pass


def _stress_copy_experiment(rawdoc: dict[str, Any], path: Path) -> tuple[str, str]:
    doc = copy.deepcopy(rawdoc)
    _write_json(path, doc)
    return str(path), sha256_file(path)


def render_stress_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# ATH-ELIA-EXPERIMENT-01 bounded stress validation",
        "",
        f"Generated {summary['generated_at']}  |  classification **{summary['data_classification']}**  |  live spend **$0**",
        "",
        "All scenarios use the deterministic offline loopback scripted mock. Simulated HTTP errors and simulated routing are not real provider failures/failover. The temporary stress fixture/suite is removed after the run; manifest/suite snapshot are retained.",
        "",
        "| Scenario | Config | Result | Trials | Notable evidence |",
        "|---|---|---|---|---|",
    ]
    for name, s in summary["scenarios"].items():
        if name == "concurrent_two_sessions":
            runs = s.get("runs") or {}
            counts = ", ".join(f"{k}:{r.get('classification_counts')}" for k, r in runs.items())
            lines.append(f"| {name} | 2 concurrent (C+F) | parallel={s.get('max_parallel')} elapsed={s.get('elapsed_ms')} ms | {counts} | all_success_verified={s.get('all_success_verified')} |")
            continue
        trials = s.get("trials") or []
        notes: list[str] = []
        for t in trials:
            if t.get("file_cache_invalidations_by_reason"):
                notes.append(f"cache_invalidations={t['file_cache_invalidations_by_reason']}")
            tr = t.get("tool_reduction") or {}
            if tr.get("events"):
                notes.append(f"reduction_saved_chars={tr.get('saved_chars')} evidence_refs={len(tr.get('evidence_refs') or [])}")
            rt = t.get("routing")
            if rt:
                notes.append(f"routing={rt.get('provider_counts')} reasons={rt.get('reasons')} outcomes={rt.get('outcomes')}")
            if t.get("limit_triggered"):
                notes.append(f"limit={t['limit_triggered']}")
            if t.get("runtime_budget_events"):
                notes.append(f"budget_events={t['runtime_budget_events']}")
            if t.get("infra_error"):
                notes.append(f"infra_error={t['infra_error']}")
        lines.append(f"| {name} | {s.get('config_key', s.get('mode', 'n/a'))} | {s.get('classification_counts')} | {len(trials)} | {'; '.join(notes) or '-'} |")
    lines += [
        "",
        "## Notes",
        "",
        "- These scenarios validate bounded failure handling, cleanup, cache invalidation, retry exhaustion/failover plumbing and concurrency isolation offline; they do not establish production reliability or real model quality.",
        "- Runtime plugin scenarios for crash recovery, trust/policy, network denial, verification cancellation and concurrent runtime sessions are exercised separately by `runtime/athelia/verify/run_tests.py`; results are in `runtime-verify-results.json`.",
        "",
    ]
    return "\n".join(lines)
