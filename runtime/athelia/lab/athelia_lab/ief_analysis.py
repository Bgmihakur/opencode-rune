"""Experimental comparison and measurement analysis for ATH-ELIA-IEF-01 (offline only).

Compares baseline / individually enabled IEF components / combined IEF runs using:
  - wire-level request context metrics recorded by the scripted mock (content-free sizes/hashes),
  - plugin IEF telemetry events (context accounting, tool reduction, file cache, dedup, prefix stats,
    task memory, evidence retrieval, hook overhead),
  - lab trial outcomes (acceptance/verification/classification/workspace/artifacts).

All measurements are offline scripted-mock measurements. Estimated token counts (chars/4) are
clearly separated from provider-confirmed usage (the mock provider's returned usage counters,
recorded by the engine). Wire prefix retention is a local byte-identical serialization measurement;
provider cache hits are NEVER reported without provider evidence. Offline context reduction is not
real inference savings or quality improvement evidence.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

from .storage import StorageError, collect_trials, load_run, resolve_run_dir

IEF_ANALYSIS_SCHEMA = "athelia.ief.analysis.v1"
BENCH_RUN_SCHEMA = "athelia.bench.run.v1"
CHAR_TOKEN_DIVISOR = 4
OUTCOME_CLASSES = ["success", "failed_verification", "interrupted", "budget_exhausted", "tool_failure", "agent_error", "infra_error"]


class IefAnalysisError(ValueError):
    pass


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _est_tokens_from_chars(chars: Any) -> int | None:
    if not _is_num(chars):
        return None
    c = float(chars)
    if c <= 0:
        return 0
    return int(math.ceil(c / float(CHAR_TOKEN_DIVISOR)))


def _mean(vals: list[float]) -> float | None:
    return (sum(vals) / len(vals)) if vals else None


def _sum(vals: list[float]) -> float:
    return sum(vals)


def _unavail(reason: str) -> dict[str, Any]:
    return {"status": "unavailable", "reason": reason, "value": None}


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_sources(inputs: list[str], runs_dir: Path | None = None) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    seen_ids: Counter = Counter()
    for ref in inputs:
        p = Path(ref)
        # Benchmark aggregate JSON input
        if p.is_file():
            try:
                doc = _read_json(p)
            except Exception as e:
                raise IefAnalysisError(f"cannot parse input {ref!r}: {e}") from e
            if isinstance(doc, dict) and doc.get("schema_version") == BENCH_RUN_SCHEMA:
                rid = f"bench:{doc.get('run_id') or p.stem}"
                seen_ids[rid] += 1
                if seen_ids[rid] > 1:
                    rid = f"{rid}#{seen_ids[rid]}"
                cfg = doc.get("config") or {}
                ief_ids = [c if isinstance(c, str) else (c.get("id") if isinstance(c, dict) else str(c)) for c in (cfg.get("ief_components") or [])]
                mode = f"benchmark:{cfg.get('harness') or 'unknown'}" + (f"+ief[{'+'.join(ief_ids)}]" if ief_ids else "")
                run_doc = {
                    "run_id": doc.get("run_id"), "mode": mode,
                    "experiment": {"id": doc.get("run_id"), "version": doc.get("profile"), "harness": cfg.get("harness"), "ief_components": ief_ids},
                    "config_fingerprint": None,
                }
                trials: list[tuple[dict[str, Any], Path | None]] = []
                for tr in doc.get("task_results") or []:
                    if not isinstance(tr, dict):
                        continue
                    lrd = tr.get("lab_run_dir")
                    tid = tr.get("trial_id")
                    trial = None
                    trial_dir = None
                    if isinstance(lrd, str) and lrd and tid:
                        tp = Path(lrd) / "trials" / tid / "trial.json"
                        if tp.is_file():
                            try:
                                trial = _read_json(tp)
                                trial_dir = tp.parent
                            except Exception:
                                trial = None
                    if trial is None:
                        trial = {
                            "trial_id": tid or f"{tr.get('task_id')}-unknown", "task_id": tr.get("task_id"),
                            "classification": tr.get("lab_classification") or "unknown",
                            "failure_category": tr.get("lab_failure_category") or "unknown", "completed": True,
                            "duration_ms": tr.get("duration_ms"),
                            "acceptance": {"passed": bool(tr.get("lab_acceptance_passed")), "ran": False},
                            "evaluation": {"passed": bool(tr.get("lab_evaluation_passed"))},
                            "verification": {"runtime_enabled": False, "runtime_task_state": None},
                            "measurements": {}, "artifacts": {"files": {}}, "workspace": {},
                            "_benchmark_task": {k: tr.get(k) for k in ("category", "language", "difficulty", "expected_outcome", "benchmark_passed")},
                        }
                    if "_benchmark_task" not in trial or not isinstance(trial.get("_benchmark_task"), dict):
                        trial["_benchmark_task"] = {}
                    trial["_benchmark_task"] = {**trial["_benchmark_task"], **{k: tr.get(k) for k in ("category", "language", "difficulty", "expected_outcome", "benchmark_passed")}}
                    trials.append((trial, trial_dir))
                sources.append({"run_id": rid, "kind": "benchmark_aggregate", "path": str(p.resolve()), "run_doc": run_doc, "trials": trials, "benchmark_summary": doc.get("summary")})
                continue
            raise IefAnalysisError(f"unsupported input file {ref!r}: expected a lab run directory or athelia.bench.run.v1 aggregate JSON")
        rd = Path(runs_dir).expanduser().resolve() if runs_dir else None
        try:
            run_dir = resolve_run_dir(ref, rd)
        except StorageError as e:
            raise IefAnalysisError(str(e)) from e
        run_doc = load_run(run_dir)
        rid = run_doc.get("run_id") or run_dir.name
        seen_ids[rid] += 1
        if seen_ids[rid] > 1:
            rid = f"{rid}#{seen_ids[rid]}"
        trials = []
        for t in collect_trials(run_dir, run_doc):
            td = run_dir / "trials" / t["trial_id"]
            trials.append((t, td))
        sources.append({"run_id": rid, "kind": "lab_run", "path": str(run_dir), "run_doc": run_doc, "trials": trials})
    if not sources:
        raise IefAnalysisError("no inputs provided")
    return sources


def _is_verified_success(trial: dict[str, Any]) -> bool:
    acc = trial.get("acceptance") if isinstance(trial.get("acceptance"), dict) else {}
    ev = trial.get("evaluation") if isinstance(trial.get("evaluation"), dict) else {}
    ver = trial.get("verification") if isinstance(trial.get("verification"), dict) else {}
    bt = trial.get("_benchmark_task") if isinstance(trial.get("_benchmark_task"), dict) else None
    if bt is not None and bt.get("benchmark_passed") is not None:
        return bool(bt.get("benchmark_passed")) and bool(acc.get("passed"))
    acc_ok = bool(acc.get("passed"))
    eval_ok = bool(ev.get("passed")) if ev else True
    rt_enabled = bool(ver.get("runtime_enabled"))
    rt_ok = (ver.get("runtime_task_state") == "verified") if rt_enabled else True
    return acc_ok and eval_ok and rt_ok and str(trial.get("failure_category") or "none") == "none"


def _trial_ief_events(trial: dict[str, Any]) -> list[dict[str, Any]]:
    ief = (trial.get("measurements") or {}).get("ief") if isinstance((trial.get("measurements") or {}).get("ief"), dict) else {}
    events = ief.get("events") if isinstance(ief.get("events"), list) else []
    return [e for e in events if isinstance(e, dict)]


def _trial_mock_requests(trial: dict[str, Any]) -> list[dict[str, Any]]:
    mr = (trial.get("measurements") or {}).get("mock_requests")
    if not isinstance(mr, list):
        return []
    out = [r for r in mr if isinstance(r, dict)]
    out.sort(key=lambda r: (r.get("seq") if _is_num(r.get("seq")) else 0))
    return out


def _routing_summary(primary_requests: list[dict[str, Any]]) -> dict[str, Any]:
    """Simulated offline provider-routing decisions recorded by the scripted mock (never real routing)."""
    routed = [r for r in primary_requests if r.get("routing_simulated") is True and isinstance(r.get("routed_provider_id"), str)]
    if not routed:
        return {
            "status": "unavailable",
            "reason": "provider_routing_not_enabled_or_no_routed_requests",
            "simulated": False,
            "requests_routed": 0,
        }
    provider_counts = Counter(str(r["routed_provider_id"]) for r in routed)
    reason_counts = Counter(str(r.get("routing_reason") or "unknown") for r in routed)
    outcome_counts = Counter(str(r.get("routing_outcome") or "unknown") for r in routed)
    costs = [float(r["routing_estimated_cost_usd"]) for r in routed if _is_num(r.get("routing_estimated_cost_usd"))]
    policies = sorted({str(r.get("routing_policy")) for r in routed if r.get("routing_policy")})
    return {
        "status": "measured_simulated_offline_routing",
        "simulated": True,
        "requests_routed": len(routed),
        "policies": policies,
        "provider_request_counts": dict(sorted(provider_counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "outcome_counts": dict(sorted(outcome_counts.items())),
        "failover_events": sum(v for k, v in reason_counts.items() if k.startswith("failover_after_http_error")),
        "http_error_responses": sum(v for k, v in outcome_counts.items() if k == "http_error"),
        "requests_with_routing_cost_estimate": len(costs),
        "simulated_routed_cost_usd_estimate_total": sum(costs) if costs else None,
        "note": "Simulated routing decisions recorded by the deterministic offline scripted mock; not real provider routing, availability, qualification or billing. Estimated routed cost uses mock usage counters and synthetic per-provider rate assumptions.",
    }


def _prefix_wire_metrics(requests: list[dict[str, Any]]) -> dict[str, Any]:
    """Byte-identical prefix retention across successive primary requests (wire-level fields)."""
    stats = {
        "requests_with_wire_metrics": 0, "pairs": 0,
        "static_prefix_identical_pairs": 0, "system_identical_pairs": 0, "tools_identical_pairs": 0,
        "messages_prefix_exact_pairs": 0, "messages_prefix_retained_chars_total": 0,
        "previous_messages_chars_total": 0, "message_retention_ratios": [],
        "static_prefix_retention_ratio": None, "messages_prefix_exact_ratio": None,
        "message_prefix_retention_ratio_mean": None, "message_prefix_retention_ratio_min": None,
        "pairs_with_previous_messages": 0,
        "context_prefix_lcp_pairs": 0, "context_prefix_lcp_chars_total": 0,
        "previous_context_prefix_chars_total": 0, "context_prefix_retention_ratios": [],
        "context_prefix_exact_pairs": 0, "context_prefix_retention_ratio_mean": None,
        "context_prefix_retention_ratio_min": None,
        "provider_cache_hit": {"status": "not_reported", "value": None, "reason": "offline mock has no provider cache-hit evidence"},
    }
    prev = None
    prev_trial = None
    for r in requests:
        if r.get("primary") is False:
            continue
        has_metrics = _is_num(r.get("context_chars")) and isinstance(r.get("message_hashes"), list)
        if not has_metrics:
            continue
        stats["requests_with_wire_metrics"] += 1
        trial_key = r.get("_trial_id")
        if prev is not None and trial_key is not None and prev_trial is not None and trial_key != prev_trial:
            prev = None
        if prev is not None:
            stats["pairs"] += 1
            same_static = bool(r.get("static_prefix_sha256")) and r.get("static_prefix_sha256") == prev.get("static_prefix_sha256")
            same_sys = bool(r.get("system_sha256")) and r.get("system_sha256") == prev.get("system_sha256")
            same_tools = bool(r.get("tools_sha256")) and r.get("tools_sha256") == prev.get("tools_sha256")
            if same_static: stats["static_prefix_identical_pairs"] += 1
            if same_sys: stats["system_identical_pairs"] += 1
            if same_tools: stats["tools_identical_pairs"] += 1
            ph = prev.get("message_hashes") or []
            ch = r.get("message_hashes") or []
            ps = prev.get("message_sizes") or []
            lcp = 0
            while lcp < min(len(ph), len(ch)) and ph[lcp] == ch[lcp]:
                lcp += 1
            prev_chars = sum(ps) if len(ps) == len(ph) and all(_is_num(x) for x in ps) else (prev.get("messages_chars") if _is_num(prev.get("messages_chars")) else 0)
            retained = sum(ps[:lcp]) if len(ps) == len(ph) and all(_is_num(x) for x in ps) else 0
            if len(ph) == 0 and len(ch) == 0:
                exact = True
                lcp = 0
            else:
                exact = len(ph) <= len(ch) and lcp == len(ph) and len(ph) > 0
            if exact: stats["messages_prefix_exact_pairs"] += 1
            stats["messages_prefix_retained_chars_total"] += retained
            stats["previous_messages_chars_total"] += prev_chars
            if prev_chars > 0:
                stats["pairs_with_previous_messages"] += 1
                ratio = retained / prev_chars
                stats["message_retention_ratios"].append(ratio)
            if _is_num(r.get("context_prefix_lcp_chars")) and _is_num(r.get("previous_context_prefix_chars")) and r["previous_context_prefix_chars"] > 0:
                stats["context_prefix_lcp_pairs"] += 1
                lcp_chars = float(r["context_prefix_lcp_chars"])
                prev_ctx_chars = float(r["previous_context_prefix_chars"])
                stats["context_prefix_lcp_chars_total"] += lcp_chars
                stats["previous_context_prefix_chars_total"] += prev_ctx_chars
                stats["context_prefix_retention_ratios"].append(lcp_chars / prev_ctx_chars)
                if lcp_chars >= prev_ctx_chars:
                    stats["context_prefix_exact_pairs"] += 1
        prev = r
        prev_trial = trial_key
    if stats["pairs"] > 0:
        stats["static_prefix_retention_ratio"] = stats["static_prefix_identical_pairs"] / stats["pairs"]
        stats["messages_prefix_exact_ratio"] = stats["messages_prefix_exact_pairs"] / stats["pairs"]
    if stats["message_retention_ratios"]:
        stats["message_prefix_retention_ratio_mean"] = _mean(stats["message_retention_ratios"])
        stats["message_prefix_retention_ratio_min"] = min(stats["message_retention_ratios"])
    stats["message_retention_ratios"] = [round(x, 6) for x in stats["message_retention_ratios"][:200]]
    if stats["context_prefix_retention_ratios"]:
        stats["context_prefix_retention_ratio_mean"] = _mean(stats["context_prefix_retention_ratios"])
        stats["context_prefix_retention_ratio_min"] = min(stats["context_prefix_retention_ratios"])
    stats["context_prefix_retention_ratios"] = [round(x, 6) for x in stats["context_prefix_retention_ratios"][:200]]
    return stats


def _artifact_evidence_summary(trial: dict[str, Any], trial_dir: Path | None) -> dict[str, Any]:
    arts = trial.get("artifacts") if isinstance(trial.get("artifacts"), dict) else {}
    files = arts.get("files") if isinstance(arts.get("files"), dict) else {}
    evidence = {k: v for k, v in files.items() if isinstance(k, str) and k.startswith("ief-evidence/") and isinstance(v, dict)}
    ief_jsonl = files.get("ief.jsonl") if isinstance(files.get("ief.jsonl"), dict) else None
    return {
        "evidence_files": sorted(evidence.keys()),
        "evidence_file_count": len(evidence),
        "evidence_file_bytes": sum(int(v.get("bytes") or 0) for v in evidence.values()),
        "ief_telemetry_bytes": int(ief_jsonl.get("bytes") or 0) if ief_jsonl else 0,
    }


def analyze_run(source: dict[str, Any]) -> dict[str, Any]:
    run_doc = source["run_doc"]
    exp = run_doc.get("experiment") if isinstance(run_doc.get("experiment"), dict) else {}
    trials = [t for t, _ in source["trials"]]
    trial_dirs = [td for _, td in source["trials"]]
    components = [c.get("id") if isinstance(c, dict) else c for c in (exp.get("ief_components") or [])]
    mode = run_doc.get("mode") or ("baseline" if exp.get("harness") == "opencode" else ("athelia_runtime" if not components else "athelia_ief"))
    all_events: list[dict[str, Any]] = []
    all_requests: list[dict[str, Any]] = []
    for t in trials:
        all_events.extend(_trial_ief_events(t))
        for req in _trial_mock_requests(t):
            all_requests.append({**req, "_trial_id": t.get("trial_id")})
    primary_requests = [r for r in all_requests if r.get("primary") is not False]
    auxiliary_requests = [r for r in all_requests if r.get("primary") is False]

    # ---- trial outcomes / information preservation ------------------------------------------
    classifications = Counter(str(t.get("classification") or "unknown") for t in trials)
    accepted = sum(1 for t in trials if bool((t.get("acceptance") or {}).get("passed")) and (t.get("acceptance") or {}).get("ran", True))
    verified = sum(1 for t in trials if _is_verified_success(t))
    per_task: dict[str, Any] = {}
    task_order: list[str] = []
    for t in trials:
        tid = str(t.get("task_id") or "unknown")
        if tid not in per_task:
            task_order.append(tid)
            per_task[tid] = {"submitted": 0, "accepted": 0, "verified_success": 0, "classifications": {}, "acceptance_passed": [], "verified_successes": []}
        pt = per_task[tid]
        pt["submitted"] += 1
        acc = bool((t.get("acceptance") or {}).get("passed")) and (t.get("acceptance") or {}).get("ran", True)
        ver = _is_verified_success(t)
        if acc: pt["accepted"] += 1
        if ver: pt["verified_success"] += 1
        cls = str(t.get("classification") or "unknown")
        pt["classifications"][cls] = pt["classifications"].get(cls, 0) + 1
        pt["acceptance_passed"].append(acc)
        pt["verified_successes"].append(ver)
    durations = [float(t.get("duration_ms")) for t in trials if _is_num(t.get("duration_ms"))]
    usages = [(t.get("measurements") or {}).get("usage") for t in trials if isinstance((t.get("measurements") or {}).get("usage"), dict)]
    engine_usage_cost = sum(float(u.get("cost_usd") or 0.0) for u in usages if _is_num(u.get("cost_usd")))
    engine_input_tokens = sum(int(u.get("input_tokens") or 0) for u in usages if _is_int(u.get("input_tokens")))

    # ---- wire context size (measured offline mock request bodies, content-free sizes) -------
    wire_reqs = [r for r in primary_requests if _is_num(r.get("context_chars"))]
    ctx_vals = [float(r["context_chars"]) for r in wire_reqs]
    sys_vals = [float(r["system_chars"]) for r in wire_reqs if _is_num(r.get("system_chars"))]
    tools_vals = [float(r["tools_chars"]) for r in wire_reqs if _is_num(r.get("tools_chars"))]
    msgs_vals = [float(r["messages_chars"]) for r in wire_reqs if _is_num(r.get("messages_chars"))]
    static_vals = [float(r["static_prefix_chars"]) for r in wire_reqs if _is_num(r.get("static_prefix_chars"))]
    req_vals = [float(r["request_chars"]) for r in wire_reqs if _is_num(r.get("request_chars"))]
    estimated_total = sum(_est_tokens_from_chars(c) or 0 for c in ctx_vals) if ctx_vals else None
    # Provider-confirmed usage as returned by the scripted mock provider API and recorded by the engine.
    provider_reqs = [r for r in primary_requests if isinstance(r.get("usage"), dict)]
    provider_prompt_tokens = [float(r["usage"].get("prompt_tokens")) for r in provider_reqs if _is_num(r["usage"].get("prompt_tokens"))]
    provider_completion_tokens = [float(r["usage"].get("completion_tokens")) for r in provider_reqs if _is_num(r["usage"].get("completion_tokens"))]
    provider_cached_tokens = []
    for r in provider_reqs:
        u = r.get("usage") or {}
        details = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
        if _is_num(details.get("cached_tokens")):
            provider_cached_tokens.append(float(details["cached_tokens"]))
    context_wire = {
        "status": "measured_offline_mock_wire" if wire_reqs else "unavailable",
        "reason": None if wire_reqs else "wire_context_metrics_unavailable_for_requests",
        "requests_primary_total": len(primary_requests), "requests_with_wire_metrics": len(wire_reqs),
        "requests_auxiliary": len(auxiliary_requests),
        "context_chars_total": _sum(ctx_vals) if ctx_vals else None,
        "context_chars_mean_per_request": _mean(ctx_vals), "context_chars_min": min(ctx_vals) if ctx_vals else None,
        "context_chars_max": max(ctx_vals) if ctx_vals else None,
        "system_chars_mean": _mean(sys_vals), "tools_chars_mean": _mean(tools_vals),
        "messages_chars_mean": _mean(msgs_vals), "static_prefix_chars_mean": _mean(static_vals),
        "request_chars_mean": _mean(req_vals),
        "estimated_context_tokens_total": estimated_total,
        "estimated_context_tokens_mean_per_request": _mean([_est_tokens_from_chars(c) or 0 for c in ctx_vals]) if ctx_vals else None,
        "token_estimate_method": "heuristic_ceil_wire_context_chars_div_4_sum_per_request",
        "provider_confirmed_mock_usage": {
            "status": "measured_offline_scripted_mock_provider_usage" if provider_reqs else "unavailable",
            "source": "scripted-mock provider usage counters returned via OpenAI-compatible API and recorded by the engine",
            "note": "Offline synthetic scripted-mock provider usage; not real provider tokenization or real inference cost.",
            "requests_with_usage": len(provider_reqs),
            "input_tokens_total": _sum(provider_prompt_tokens) if provider_prompt_tokens else None,
            "input_tokens_mean_per_request": _mean(provider_prompt_tokens),
            "output_tokens_total": _sum(provider_completion_tokens) if provider_completion_tokens else None,
            "synthetic_cached_input_tokens_total": _sum(provider_cached_tokens) if provider_cached_tokens else None,
            "engine_usage_ledger_input_tokens_total": engine_input_tokens if usages else None,
            "engine_usage_ledger_cost_usd": engine_usage_cost if usages else None,
        },
    }

    # ---- plugin context.applied raw -> final transformation sizes ----------------------------
    applied_events = [e for e in all_events if e.get("event") == "context.applied"]
    raw_ctx_vals = [float(e["rawContextChars"]) for e in applied_events if _is_num(e.get("rawContextChars"))]
    final_ctx_vals = [float(e["finalContextChars"]) for e in applied_events if _is_num(e.get("finalContextChars"))]
    transformed = {
        "status": "measured_plugin_context_hook" if applied_events and raw_ctx_vals else ("available_no_plugin_events" if not all_events else "unavailable"),
        "events": len(applied_events),
        "raw_context_chars_total": _sum(raw_ctx_vals) if raw_ctx_vals else None,
        "final_context_chars_total": _sum(final_ctx_vals) if final_ctx_vals else None,
        "raw_context_chars_mean": _mean(raw_ctx_vals), "final_context_chars_mean": _mean(final_ctx_vals),
        "saved_chars_total": (_sum(raw_ctx_vals) - _sum(final_ctx_vals)) if raw_ctx_vals and final_ctx_vals else None,
        "saved_chars_last_request": (raw_ctx_vals[-1] - final_ctx_vals[-1]) if raw_ctx_vals and final_ctx_vals else None,
        "raw_context_tokens_estimated_mean": _mean([_est_tokens_from_chars(c) or 0 for c in raw_ctx_vals]) if raw_ctx_vals else None,
        "final_context_tokens_estimated_mean": _mean([_est_tokens_from_chars(c) or 0 for c in final_ctx_vals]) if final_ctx_vals else None,
    }

    # ---- component-level plugin telemetry ----------------------------------------------------
    # 1 Context accounting
    acct_events = [e for e in all_events if e.get("event") == "context.accounting"]
    categories_order = [
        "system_instructions", "tool_definitions", "user_requests", "conversation_history",
        "file_content", "search_results", "shell_output", "patches", "verification_evidence",
        "generated_summaries", "other_metadata",
    ]
    if acct_events:
        cat_vals: dict[str, dict[str, list[float]]] = {c: {"tokens": [], "chars": []} for c in categories_order}
        for e in acct_events:
            final = e.get("final") if isinstance(e.get("final"), dict) else {}
            cats = final.get("categories") if isinstance(final.get("categories"), dict) else {}
            for c in categories_order:
                row = cats.get(c) if isinstance(cats.get(c), dict) else {}
                if _is_num(row.get("tokens_estimated")): cat_vals[c]["tokens"].append(float(row["tokens_estimated"]))
                if _is_num(row.get("chars")): cat_vals[c]["chars"].append(float(row["chars"]))
        last_acct = acct_events[-1]
        last_final = last_acct.get("final") if isinstance(last_acct.get("final"), dict) else {}
        context_accounting = {
            "status": "measured_plugin_estimated_context",
            "events": len(acct_events),
            "token_kind": last_acct.get("token_kind") or "estimated_not_provider_confirmed",
            "estimate_method": last_acct.get("estimate_method"),
            "provider_confirmed_tokens": None,
            "provider_confirmed_status": ((last_acct.get("provider_confirmed_tokens") or {}).get("status")),
            "provider_confirmed_note": (last_acct.get("provider_confirmed_tokens") or {}).get("note"),
            "provider_confirmed_mock_input_tokens_total": context_wire["provider_confirmed_mock_usage"]["input_tokens_total"],
            "provider_confirmed_mock_input_tokens_mean_per_request": context_wire["provider_confirmed_mock_usage"]["input_tokens_mean_per_request"],
            "estimated_final_tokens_mean_per_request": _mean([float((e.get("final") or {}).get("total_tokens_estimated")) for e in acct_events if _is_num((e.get("final") or {}).get("total_tokens_estimated"))]),
            "estimated_raw_tokens_mean_per_request": _mean([float((e.get("raw") or {}).get("total_tokens_estimated")) for e in acct_events if _is_num((e.get("raw") or {}).get("total_tokens_estimated"))]),
            "estimated_saved_tokens_mean_per_request": _mean([float(e.get("saved_tokens_estimated")) for e in acct_events if _is_num(e.get("saved_tokens_estimated"))]),
            "estimated_saved_chars_mean_per_request": _mean([float(e.get("saved_chars_estimated")) for e in acct_events if _is_num(e.get("saved_chars_estimated"))]),
            "last_request_categories_estimated_tokens": {c: (((last_final.get("categories") or {}).get(c) or {}).get("tokens_estimated")) for c in categories_order},
            "mean_categories_estimated_tokens_per_request": {c: _mean(cat_vals[c]["tokens"]) for c in categories_order},
            "mean_categories_chars_per_request": {c: _mean(cat_vals[c]["chars"]) for c in categories_order},
            "categories_definition": categories_order,
        }
    else:
        context_accounting = {
            "status": "unavailable",
            "reason": "context_accounting_component_not_enabled_or_no_events",
            "events": 0,
            "provider_confirmed_mock_input_tokens_total": context_wire["provider_confirmed_mock_usage"]["input_tokens_total"],
        }

    # 2 Revision-aware file cache
    fc_reads = [e for e in all_events if e.get("event") == "file_cache.read"]
    fc_invalidations = [e for e in all_events if e.get("event") == "file_cache.invalidated"]
    fc_hits = sum(1 for e in fc_reads if e.get("status") == "hit")
    fc_misses = sum(1 for e in fc_reads if e.get("status") == "miss")
    fc_last_stats = None
    for e in all_events:
        if isinstance(e.get("cacheStats"), dict):
            fc_last_stats = e["cacheStats"]
    read_ops = []
    repeated_reads = 0
    for t in trials:
        m = t.get("measurements") if isinstance(t.get("measurements"), dict) else {}
        seen_paths: Counter = Counter()
        for op in (m.get("tool_operations") or []):
            if not isinstance(op, dict) or op.get("tool") != "read":
                continue
            files = [f for f in (op.get("files_accessed") or []) if isinstance(f, str)]
            if not files and isinstance(op.get("args_preview"), dict) and isinstance(op["args_preview"].get("path"), str):
                files = [op["args_preview"]["path"]]
            read_ops.append({"callID": op.get("callID"), "files": files})
            for f in files:
                seen_paths[f] += 1
        repeated_reads += sum(v - 1 for v in seen_paths.values() if v > 1)
    file_cache = {
        "status": "measured_plugin_file_cache" if (fc_reads or fc_invalidations) else "unavailable",
        "reason": None if (fc_reads or fc_invalidations) else "revision_file_cache_not_enabled_or_no_events",
        "reads": len(fc_reads), "hits": fc_hits, "misses": fc_misses,
        "hit_rate": (fc_hits / (fc_hits + fc_misses)) if (fc_hits + fc_misses) > 0 else None,
        "marker_hits": sum(1 for e in fc_reads if e.get("markerApplied") is True),
        "marker_elided_chars": sum(int(e.get("elidedChars") or 0) for e in fc_reads if e.get("markerApplied") is True),
        "invalidations": len(fc_invalidations),
        "invalidated_entries": sum(int(e.get("entriesInvalidated") or (1 if e.get("invalidated") else 0)) for e in fc_invalidations),
        "stale_or_external_invalidations": sum(1 for e in fc_invalidations if e.get("reason") in ("revision_changed", "external_modification", "file_missing_or_unreadable")),
        "rehydrated": sum(1 for e in all_events if e.get("event") == "file_cache.rehydrated"),
        "reference_unavailable": sum(1 for e in all_events if e.get("event") == "file_cache.reference_unavailable"),
        "shell_read_only_preserved_events": sum(1 for e in all_events if e.get("event") == "file_cache.shell_read_only_preserved"),
        "revalidation_events": sum(1 for e in all_events if e.get("event") == "file_cache.revalidation"),
        "revalidation_invalidated_entries": sum(len(e.get("invalidated") or []) for e in all_events if e.get("event") == "file_cache.revalidation"),
        "last_cache_stats": fc_last_stats,
        "baseline_repeated_read_operations": repeated_reads,
    }

    # 3 Tool output reduction
    tr_events = [e for e in all_events if e.get("event") == "tool_reduction.applied"]
    by_strategy: dict[str, Any] = {}
    for e in tr_events:
        st = str(e.get("strategy") or "unknown")
        row = by_strategy.setdefault(st, {"events": 0, "saved_chars": 0, "original_chars": 0, "reduced_chars": 0, "preserved_error_lines": 0, "preserved_error_lines_total": 0, "preserved_locations": 0})
        row["events"] += 1
        row["saved_chars"] += int(e.get("savedChars") or 0)
        row["original_chars"] += int(e.get("originalChars") or 0)
        row["reduced_chars"] += int(e.get("reducedChars") or 0)
        row["preserved_error_lines"] += int(e.get("preservedErrorLines") or 0)
        row["preserved_error_lines_total"] += int(e.get("preservedErrorLinesTotal") or 0)
        row["preserved_locations"] += int(e.get("preservedLocations") or 0)
    evidence_events = [e for e in all_events if e.get("event") == "evidence.retrieved"]
    registered_events = [e for e in all_events if e.get("event") == "tool_output_reduction.retrieval_tool_registered"]
    ief_error_events = [e for e in all_events if e.get("event") == "ief.error"]
    source_preserved_events = [e for e in all_events if e.get("event") == "source_code.preserved"]
    source_partial_events = [e for e in all_events if e.get("event") == "tool_reduction.applied" and isinstance(e.get("sourceRangePreservation"), dict) and e["sourceRangePreservation"].get("status") == "preserved_partial_with_continuation"]
    source_armed_events = [e for e in all_events if e.get("event") == "source_recovery.armed"]
    source_recovery_applied_events = [e for e in all_events if e.get("event") == "source_recovery.applied"]
    source_recovery_invalidated_events = [e for e in all_events if e.get("event") == "source_recovery.invalidated"]
    tool_reduction = {
        "status": "measured_plugin_tool_reduction" if (tr_events or source_preserved_events) else "unavailable",
        "reason": None if (tr_events or source_preserved_events) else "tool_output_reduction_not_enabled_or_no_events",
        "events": len(tr_events),
        "saved_chars_total": sum(int(e.get("savedChars") or 0) for e in tr_events),
        "original_chars_total": sum(int(e.get("originalChars") or 0) for e in tr_events),
        "reduced_chars_total": sum(int(e.get("reducedChars") or 0) for e in tr_events),
        "by_strategy": by_strategy,
        "source_code_preserved_events": len(source_preserved_events),
        "source_code_preserved_chars": sum(int(e.get("originalChars") or 0) for e in source_preserved_events),
        "source_range_partial_events": len(source_partial_events),
        "source_range_partial_with_continuation": sum(1 for e in source_partial_events if isinstance((e.get("sourceRangePreservation") or {}).get("continuation"), dict) and (e.get("sourceRangePreservation") or {}).get("continuation", {}).get("offset") is not None),
        "source_recovery_armed_events": len(source_armed_events),
        "source_recovery_applied_events": len(source_recovery_applied_events),
        "source_recovery_invalidated_events": len(source_recovery_invalidated_events),
        "evidence_refs": sorted({str(e.get("evidenceRef")) for e in tr_events if e.get("evidenceRef")}),
        "evidence_available_events": sum(1 for e in tr_events if e.get("evidenceAvailable") is True),
        "evidence_missing_events": sum(1 for e in tr_events if e.get("evidenceAvailable") is not True),
        "retrieval_tool_registered": bool(registered_events),
        "retrieval_tool_calls": len(evidence_events),
        "retrieval_chars_total": sum(int(e.get("chars") or 0) for e in evidence_events),
        "retrieval_events": [
            {k: e.get(k) for k in ("ref", "startLine", "endLine", "totalLines", "chars", "truncated")} for e in evidence_events
        ],
        "preserved_error_lines_total": sum(int(e.get("preservedErrorLines") or 0) for e in tr_events),
        "preserved_exit_code_events": sum(1 for e in tr_events if e.get("preservedExitCode") is not None),
        "preserved_locations_total": sum(int(e.get("preservedLocations") or 0) for e in tr_events),
        "plugin_error_events": ief_error_events[:10],
    }

    # 4 Context deduplication (events re-applied per request -> report unique calls + max per request)
    dedup_events = [e for e in all_events if e.get("event") == "context.dedup"]
    dedup_skipped = [e for e in all_events if e.get("event") == "context.dedup.skipped"]
    dedup_by_request: dict[str, int] = {}
    dedup_unique_calls: dict[str, dict[str, Any]] = {}
    for e in dedup_events:
        ri = str(e.get("requestIndex"))
        dedup_by_request[ri] = dedup_by_request.get(ri, 0) + int(e.get("elidedChars") or 0)
        cid = str(e.get("callID"))
        dedup_unique_calls.setdefault(cid, {"callID": cid, "duplicateOf": e.get("duplicateOf"), "tool": e.get("tool"), "originalChars": e.get("originalChars"), "markerChars": e.get("markerChars"), "elidedChars": e.get("elidedChars"), "checks": e.get("checks")})
    skipped_unique: dict[str, dict[str, Any]] = {}
    for e in dedup_skipped:
        key = f"{e.get('callID')}|{e.get('reason')}"
        skipped_unique.setdefault(key, {"callID": e.get("callID"), "duplicateOf": e.get("duplicateOf"), "tool": e.get("tool"), "reason": e.get("reason"), "originalChars": e.get("originalChars")})
    legacy_dedup_events = [e for e in all_events if e.get("event") == "observation.dedup"]
    context_dedup = {
        "status": "measured_plugin_context_dedup" if (dedup_events or dedup_skipped) else "unavailable",
        "reason": None if (dedup_events or dedup_skipped) else "context_deduplication_not_enabled_or_no_duplicate_candidates",
        "applications": len(dedup_events),
        "unique_duplicate_calls": len(dedup_unique_calls),
        "unique_duplicates": list(dedup_unique_calls.values()),
        "max_elided_chars_per_request": max(dedup_by_request.values()) if dedup_by_request else 0,
        "elided_chars_last_request": dedup_by_request.get(str(max((int(k) for k in dedup_by_request if k.isdigit()), default=0)), 0) if dedup_by_request else 0,
        "skipped_events": len(dedup_skipped),
        "unique_skipped": list(skipped_unique.values()),
        "skipped_by_reason": dict(sorted(Counter(str(e.get("reason")) for e in skipped_unique.values()).items())) if skipped_unique else {},
        "legacy_observation_dedup_events": len(legacy_dedup_events),
        "legacy_observation_dedup_saved_chars": sum(int(e.get("elidedChars") or 0) for e in legacy_dedup_events),
    }

    # 5 Prefix cache optimization
    prefix_events = [e for e in all_events if e.get("event") == "prefix.stats"]
    wire_prefix = _prefix_wire_metrics(primary_requests)
    if prefix_events:
        pairs = [e for e in prefix_events if e.get("first_request") is False]
        complete_pairs = [e for e in pairs if "complete_prefix_byte_identical_prefix_to_previous" in e]
        plugin_prefix = {
            "status": "measured_plugin_prefix_stats",
            "events": len(prefix_events),
            "pairs": len(pairs),
            "stable_system_identical_pairs": sum(1 for e in pairs if e.get("stable_system_byte_identical_to_previous") is True),
            "system_full_identical_pairs": sum(1 for e in pairs if e.get("system_full_byte_identical_to_previous") is True),
            "tools_identical_pairs": sum(1 for e in pairs if e.get("tools_byte_identical_to_previous") is True),
            "stable_prefix_identical_pairs": sum(1 for e in pairs if e.get("stable_prefix_byte_identical_to_previous") is True),
            "messages_prefix_exact_pairs": sum(1 for e in pairs if e.get("messages_prefix_byte_identical_to_previous") is True),
            "complete_serialized_prefix_scope_events": sum(1 for e in prefix_events if isinstance(e.get("prefix_measurement_scope"), dict) and e["prefix_measurement_scope"].get("complete_serialized_request_prefix") is True),
            "complete_prefix_byte_identical_prefix_pairs": sum(1 for e in complete_pairs if e.get("complete_prefix_byte_identical_prefix_to_previous") is True),
            "complete_prefix_exact_retention_ratio_mean": _mean([float(e.get("complete_prefix_exact_retention_ratio")) for e in complete_pairs if _is_num(e.get("complete_prefix_exact_retention_ratio"))]),
            "estimated_token_prefix_retention_ratio_mean": _mean([float((e.get("estimated_token_prefix_retention") or {}).get("estimated_token_prefix_retention_ratio")) for e in complete_pairs if _is_num((e.get("estimated_token_prefix_retention") or {}).get("estimated_token_prefix_retention_ratio"))]),
            "estimated_token_prefix_retention_kind": "estimated_not_provider_confirmed",
            "mean_message_prefix_retention_ratio": _mean([float(e.get("message_prefix_retention_ratio") or 0.0) for e in pairs]) if pairs else None,
            "stable_prefix_retention_ratio": (sum(1 for e in pairs if e.get("stable_prefix_byte_identical_to_previous") is True) / len(pairs)) if pairs else None,
            "messages_prefix_exact_ratio": (sum(1 for e in pairs if e.get("messages_prefix_byte_identical_to_previous") is True) / len(pairs)) if pairs else None,
            "complete_prefix_exact_ratio": (sum(1 for e in complete_pairs if e.get("complete_prefix_byte_identical_prefix_to_previous") is True) / len(complete_pairs)) if complete_pairs else None,
            "last": {k: prefix_events[-1].get(k) for k in ("requestIndex", "stable_prefix_sha256", "system_base_sha256", "system_full_sha256", "complete_prefix_sha256", "tools_sha256", "messages_sha256", "system_full_byte_identical_to_previous", "complete_prefix_byte_identical_prefix_to_previous", "complete_prefix_exact_retention_ratio", "estimated_token_prefix_retention", "provider_reported_cache_utilization", "stable_system_byte_identical_to_previous", "tools_byte_identical_to_previous", "messages_prefix_byte_identical_to_previous", "message_prefix_identical_chars", "previous_messages_chars", "message_prefix_retention_ratio", "provider_cache_hit")},
            "provider_cache_hit": {"status": "unavailable", "value": None, "reason": "no_provider_cache_evidence_in_context_hook"},
            "provider_reported_cache_utilization": {"status": "unavailable_in_plugin", "note": "provider-reported cached/prompt tokens are joined separately by engine/proxy telemetry; never fabricated by local prefix metrics"},
        }
    else:
        plugin_prefix = {"status": "unavailable", "reason": "prefix_cache_optimization_not_enabled_or_no_events", "events": 0, "provider_cache_hit": {"status": "unavailable", "value": None, "reason": "no_provider_cache_evidence"}}
    context_wire["context_prefix_retention_ratio_mean"] = wire_prefix.get("context_prefix_retention_ratio_mean")
    context_wire["context_prefix_retention_ratio_min"] = wire_prefix.get("context_prefix_retention_ratio_min")
    context_wire["context_prefix_exact_pairs"] = wire_prefix.get("context_prefix_exact_pairs")
    context_wire["context_prefix_lcp_pairs"] = wire_prefix.get("context_prefix_lcp_pairs")
    context_wire["message_prefix_exact_ratio"] = wire_prefix.get("messages_prefix_exact_ratio")
    context_wire["message_prefix_retention_ratio_mean"] = wire_prefix.get("message_prefix_retention_ratio_mean")
    prefix = {
        "status": "wire_measured_offline_mock",
        "wire": wire_prefix,
        "plugin_component": plugin_prefix,
        "provider_cache_hit_claimed": False,
        "provider_cache_hit_note": "No provider cache-hit evidence exists in offline scripted-mock runs; synthetic mock cached_tokens are reported separately and never presented as real provider cache hits.",
        "synthetic_mock_cached_input_tokens_total": context_wire["provider_confirmed_mock_usage"]["synthetic_cached_input_tokens_total"],
    }

    # 6 Structured task memory
    tm_events = [e for e in all_events if e.get("event") == "task_memory.snapshot"]
    comp_events = [e for e in all_events if e.get("event") == "task_memory.compaction_preserved"]
    tm_tx_events = [e for e in all_events if e.get("event") == "task_memory.transmitted"]
    tm_reconciliation_events = [e for e in all_events if e.get("event") == "task_memory.failure_reconciled"]
    if tm_events:
        last_tm = tm_events[-1]
        snap = last_tm.get("snapshot") if isinstance(last_tm.get("snapshot"), dict) else {}
        observed_arrays = ("user_constraints", "relevant_files", "established_facts", "applied_changes", "unresolved_failures", "evidence_refs")
        obs_flags = []
        for arr in observed_arrays:
            for item in (snap.get(arr) or []):
                if isinstance(item, dict):
                    obs_flags.append(item.get("observed") is True and str(item.get("source") or "").startswith("observed"))
        interp_flags = [item.get("observed") is False and item.get("source") == "model_generated" for item in (snap.get("model_interpretations") or []) if isinstance(item, dict)]
        transmitted_events = [e for e in tm_events if e.get("transmitted") is True or e.get("injected") is True]
        local_only_events = [e for e in tm_events if e.get("transmitted") is False or e.get("injected") is False]
        task_memory = {
            "status": "measured_plugin_task_memory",
            "events": len(tm_events),
            "compaction_preserved_events": len(comp_events),
            "compaction_count": last_tm.get("compactionCount", (snap.get("metadata") or {}).get("compaction_count", 0)),
            "local_only_events": len(local_only_events),
            "transmitted_events": len(transmitted_events),
            "transmission_channels": sorted({str(e.get("transmission_channel")) for e in transmitted_events if e.get("transmission_channel")}),
            "system_prompt_injected_events": sum(1 for e in tm_events if e.get("injected") is True and not e.get("transmission_channel")),
            "reconstruction_required_events": sum(1 for e in tm_events if isinstance(e.get("reconstruction"), dict) and e["reconstruction"].get("required") is True),
            "reconstruction_check_events": sum(1 for e in tm_events if isinstance(e.get("reconstruction"), dict)),
            "transmitted_event_count": len(tm_tx_events),
            "failure_reconciliation_events": len(tm_reconciliation_events),
            "last_memory_chars": last_tm.get("memoryChars"),
            "last_memory_sha256": last_tm.get("memorySha256"),
            "observed_vs_inferred_separated": bool(last_tm.get("observed_vs_inferred_separated")) and all(obs_flags) and all(interp_flags),
            "observed_item_count": len(obs_flags),
            "model_interpretation_count": len(interp_flags),
            "last_observed_counts": last_tm.get("observedCounts"),
            "last_verification_status": last_tm.get("verification_status"),
            "last_reconstruction_check": last_tm.get("reconstruction"),
            "last_snapshot": snap,
            "compaction_events": [{k: e.get(k) for k in ("compactionCount", "memoryChars", "memorySha256", "injectedIntoCompactionContext", "local_only", "transmitted_to_prompt", "observedFirst")} for e in comp_events],
            "transmission_events": [{k: e.get(k) for k in ("requestIndex", "channel", "memoryChars", "reason", "system_prompt_modified", "trust_boundary")} for e in tm_tx_events],
        }
    else:
        task_memory = {"status": "unavailable", "reason": "structured_task_memory_not_enabled_or_no_events", "events": 0, "compaction_preserved_events": len(comp_events)}

    # 7 Evidence / tool-result availability + artifacts
    evidence_summaries = [_artifact_evidence_summary(t, td) for t, td in zip(trials, trial_dirs)]
    evidence_files = sorted({f for s in evidence_summaries for f in s["evidence_files"]})
    evidence_bytes = sum(s["evidence_file_bytes"] for s in evidence_summaries)
    ief_artifacts_bytes = sum(s["ief_telemetry_bytes"] for s in evidence_summaries)
    refs = tool_reduction["evidence_refs"]
    refs_in_artifacts = [r for r in refs if f"ief-evidence/{Path(r).name}" in evidence_files]
    refs_missing_artifacts = [r for r in refs if r not in refs_in_artifacts]
    tool_result_availability = {
        "truncation_markers_events": len(tr_events),
        "evidence_refs": len(refs),
        "evidence_refs_present_in_artifacts": len(refs_in_artifacts),
        "evidence_refs_missing_from_artifacts": len(refs_missing_artifacts),
        "evidence_artifact_files": evidence_files,
        "evidence_artifact_files_count": len(evidence_files),
        "evidence_artifact_bytes": evidence_bytes,
        "retrieval_tool_available": tool_reduction["retrieval_tool_registered"],
        "retrieval_tool_calls": tool_reduction["retrieval_tool_calls"],
        "retrieval_chars_total": tool_reduction["retrieval_chars_total"],
        "ief_telemetry_artifact_bytes": ief_artifacts_bytes,
    }

    # ---- information preservation checks ------------------------------------------------------
    tr_with_errors = [e for e in tr_events if int(e.get("preservedErrorLinesTotal") or 0) > 0]
    exit_events = [e for e in tr_events if e.get("preservedExitCode") is not None]
    dedup_check_failures = [e for e in dedup_events if not (isinstance(e.get("checks"), dict) and all(e["checks"].get(k) is True for k in ("same_tool", "same_canonical_inputs", "same_exact_output", "earlier_result_still_present")))]
    evidence_ok = (len(refs) == 0) or (len(refs_missing_artifacts) == 0)
    checks: dict[str, Any] = {
        "wire_context_measured": {"status": "pass" if wire_reqs else "unavailable", "detail": f"{len(wire_reqs)}/{len(primary_requests)} primary requests with wire metrics"},
        "acceptance_outcomes_recorded": {"status": "pass" if trials else "unavailable", "detail": f"{accepted}/{len(trials)} accepted"},
        "tool_errors_preserved_when_reduced": {"status": "pass" if (not tr_with_errors or all(int(e.get("preservedErrorLines") or 0) > 0 for e in tr_with_errors)) else "fail", "detail": f"{len(tr_with_errors)} reduced outputs with error lines; preserved error line counts keep first/last errors and explicit omitted counts"},
        "exit_codes_preserved_when_present": {"status": "pass" if all(e.get("preservedExitCode") is not None for e in exit_events) else "fail", "detail": f"{len(exit_events)} reductions with observed exit codes"},
        "evidence_refs_backed_by_local_artifacts": {"status": "pass" if evidence_ok else "fail", "detail": f"{len(refs_in_artifacts)}/{len(refs)} evidence refs persisted in artifacts"},
        "dedup_only_identical_tool_inputs_and_output": {"status": "pass" if not dedup_check_failures else "fail", "detail": f"{len(dedup_unique_calls)} unique duplicate calls; all matched tool+canonical inputs+exact output"},
        "dedup_preserved_meaningful_repeats": {"status": "pass" if (context_dedup["skipped_events"] == 0 or all(k in ("verification_evidence_preserved", "failure_evidence_preserved", "tool_input_unknown_preserve_observation") for k in context_dedup["skipped_by_reason"])) else "fail", "detail": f"skipped reasons: {context_dedup['skipped_by_reason']}"},
        "task_memory_observed_vs_inferred_separated": {"status": "pass" if (task_memory["status"] != "measured_plugin_task_memory" or task_memory["observed_vs_inferred_separated"]) else "fail", "detail": "not enabled" if task_memory["status"] != "measured_plugin_task_memory" else f"{task_memory['observed_item_count']} observed items, {task_memory['model_interpretation_count']} model interpretations"},
        "source_code_reads_preserved_without_blind_truncation": {"status": "pass" if (not source_partial_events or all(isinstance((e.get("sourceRangePreservation") or {}).get("continuation"), dict) and e.get("evidenceRef") for e in source_partial_events)) else "fail", "detail": f"{len(source_preserved_events)} complete source ranges preserved; {len(source_partial_events)} oversized source ranges with explicit continuation ranges/evidence; {len(source_recovery_applied_events)} authorized recoveries; {len(source_recovery_invalidated_events)} invalidated recoveries"},
        "complete_serialized_prefix_measured": {"status": "pass" if (prefix_events and plugin_prefix.get("complete_serialized_prefix_scope_events", 0) > 0) else "unavailable", "detail": "complete system+tools+messages prefix including dynamic sections measured separately from legacy stable-base-only fields" if (prefix_events and plugin_prefix.get("complete_serialized_prefix_scope_events", 0) > 0) else ("legacy prefix.stats without complete-prefix fields" if prefix_events else "prefix component not enabled")},
        "cache_never_reference_unavailable_without_explicit_marker": {"status": "pass" if file_cache["reference_unavailable"] == 0 else "info", "detail": f"{file_cache['reference_unavailable']} explicit cache reference unavailable events (would be marked in context rather than stale content)"},
        "plugin_error_events": {"status": "pass" if not ief_error_events else "warn", "detail": f"{len(ief_error_events)} IEF plugin error events"},
    }
    information_preservation = {
        "submitted_trials": len(trials),
        "accepted_trials": accepted,
        "independently_verified_successes": verified,
        "classifications": dict(sorted(classifications.items())),
        "per_task_outcomes": per_task,
        "task_order": task_order,
        "checks": checks,
        "tool_reduction_preservation": {
            "reduced_outputs_with_error_lines": len(tr_with_errors),
            "preserved_error_lines_total": tool_reduction["preserved_error_lines_total"],
            "preserved_exit_code_events": tool_reduction["preserved_exit_code_events"],
            "preserved_locations_total": tool_reduction["preserved_locations_total"],
        },
        "dedup_preservation": {
            "skipped_reasons": context_dedup["skipped_by_reason"],
            "verification_preserved_count": context_dedup["skipped_by_reason"].get("verification_evidence_preserved", 0),
            "failure_preserved_count": context_dedup["skipped_by_reason"].get("failure_evidence_preserved", 0),
        },
        "all_checks_pass": all(c["status"] in ("pass", "unavailable") for c in checks.values()),
    }

    # ---- CPU / memory overhead ---------------------------------------------------------------
    timing_events: dict[str, list[float]] = {}
    for e in all_events:
        if _is_num(e.get("processingMs")):
            timing_events.setdefault(str(e.get("event")), []).append(float(e["processingMs"]))
    all_timings = [v for vals in timing_events.values() for v in vals]
    mems = [e.get("memory") for e in all_events if isinstance(e.get("memory"), dict)]
    rss_vals = [float(m["rssBytes"]) for m in mems if _is_num(m.get("rssBytes"))]
    heap_vals = [float(m["heapUsedBytes"]) for m in mems if _is_num(m.get("heapUsedBytes"))]
    ready_mem = None
    for e in all_events:
        if e.get("event") == "ief.ready" and isinstance(e.get("memory"), dict):
            ready_mem = e["memory"]
            break
    if all_events:
        overhead = {
            "status": "measured_plugin_hook_timing_and_process_memory",
            "events_with_timing": len(all_timings),
            "hook_processing_ms_total": round(sum(all_timings), 3),
            "hook_processing_ms_mean": round(_mean(all_timings), 3) if all_timings else None,
            "hook_processing_ms_max": round(max(all_timings), 3) if all_timings else None,
            "timing_by_event": {k: {"count": len(v), "total_ms": round(sum(v), 3), "mean_ms": round(_mean(v), 3), "max_ms": round(max(v), 3)} for k, v in sorted(timing_events.items())},
            "plugin_process_memory_ready": ready_mem,
            "plugin_process_rss_bytes_last": rss_vals[-1] if rss_vals else None,
            "plugin_process_rss_bytes_max": max(rss_vals) if rss_vals else None,
            "plugin_process_heap_used_bytes_last": heap_vals[-1] if heap_vals else None,
            "plugin_memory_note": "process.memoryUsage() of the shared engine process (Node/Bun runtime) while IEF hooks ran; not an isolated per-component heap measurement.",
            "cache_entries_last": ((file_cache.get("last_cache_stats") or {}).get("entries") if isinstance(file_cache.get("last_cache_stats"), dict) else None),
            "cache_cached_bytes_last": ((file_cache.get("last_cache_stats") or {}).get("cachedBytes") if isinstance(file_cache.get("last_cache_stats"), dict) else None),
            "ief_telemetry_artifact_bytes": ief_artifacts_bytes,
            "evidence_artifact_bytes": evidence_bytes,
            "mean_trial_duration_ms": _mean(durations),
            "engine_usage_cost_usd": engine_usage_cost if usages else None,
        }
    else:
        overhead = {
            "status": "unavailable_no_ief_plugin_events",
            "reason": "baseline/hathelia-runtime-no-components has no IEF plugin installed; plugin hook CPU/memory overhead is not applicable/measurable",
            "hook_processing_ms_total": None, "hook_processing_ms_mean": None, "hook_processing_ms_max": None,
            "plugin_process_memory_ready": None, "plugin_process_rss_bytes_last": None,
            "plugin_process_rss_bytes_max": None, "plugin_process_heap_used_bytes_last": None,
            "ief_telemetry_artifact_bytes": ief_artifacts_bytes, "evidence_artifact_bytes": evidence_bytes,
            "mean_trial_duration_ms": _mean(durations),
            "engine_usage_cost_usd": engine_usage_cost if usages else None,
        }

    legacy = {
        "failure_hints_injected": sum(1 for e in all_events if e.get("event") == "failure_hint.injected"),
        "adaptive_effort_decisions": sum(1 for e in all_events if e.get("event") == "adaptive_effort.selected"),
        "observation_dedup_saved_chars": sum(int(e.get("elidedChars") or 0) for e in all_events if e.get("event") == "observation.dedup"),
        "tool_output_compaction_saved_chars": sum(int(e.get("savedChars") or 0) for e in all_events if e.get("event") == "tool_output.compacted"),
    }
    routing = _routing_summary(primary_requests)

    return {
        "run_id": source["run_id"],
        "source_kind": source["kind"],
        "path": source["path"],
        "experiment_id": exp.get("id"),
        "experiment_version": exp.get("version"),
        "mode": mode,
        "harness": exp.get("harness"),
        "ief_components": components,
        "config_fingerprint": run_doc.get("config_fingerprint"),
        "data_classification": "measured_offline_scripted_mock",
        "trials": {
            "submitted": len(trials), "accepted": accepted,
            "independently_verified_successes": verified,
            "classifications": dict(sorted(classifications.items())),
            "mean_trial_duration_ms": _mean(durations),
            "engine_usage_cost_usd": engine_usage_cost if usages else None,
            "engine_usage_ledger_input_tokens_total": engine_input_tokens if usages else None,
        },
        "context": {
            "wire": context_wire,
            "plugin_transformation": transformed,
        },
        "context_accounting": context_accounting,
        "file_cache": file_cache,
        "tool_reduction": tool_reduction,
        "context_dedup": context_dedup,
        "prefix": prefix,
        "task_memory": task_memory,
        "tool_result_availability": tool_result_availability,
        "information_preservation": information_preservation,
        "overhead": overhead,
        "routing": routing,
        "legacy_components": legacy,
        "telemetry_event_counts": dict(sorted(Counter(str(e.get("event") or "unknown") for e in all_events).items())),
        "total_ief_events": len(all_events),
    }


def _delta(baseline: Any, variant: Any) -> dict[str, Any]:
    if not _is_num(baseline) or not _is_num(variant):
        return {"baseline": baseline, "variant": variant, "delta": None, "saved": None, "pct_change": None, "status": "unavailable"}
    delta = variant - baseline
    saved = baseline - variant
    pct = (saved / baseline * 100.0) if baseline not in (0, 0.0) else None
    return {"baseline": baseline, "variant": variant, "delta": delta, "saved": saved, "pct_change": pct, "status": "defined"}


def run_analysis(inputs: list[str], *, runs_dir: Path | None = None) -> dict[str, Any]:
    return compare_runs(_load_sources(inputs, runs_dir))


def compare_runs(sources: list[dict[str, Any]]) -> dict[str, Any]:
    runs = {s["run_id"]: analyze_run(s) for s in sources}
    ordered_ids = [s["run_id"] for s in sources]
    baseline_id = ordered_ids[0]
    baseline = runs[baseline_id]
    rows = []
    for rid in ordered_ids:
        run = runs[rid]
        cw = run["context"]["wire"]
        pm = cw["provider_confirmed_mock_usage"]
        bw = baseline["context"]["wire"]
        bpm = bw["provider_confirmed_mock_usage"]
        deltas = {
            "context_chars_total": _delta(bw["context_chars_total"], cw["context_chars_total"]),
            "context_chars_mean_per_request": _delta(bw["context_chars_mean_per_request"], cw["context_chars_mean_per_request"]),
            "estimated_context_tokens_total": _delta(bw["estimated_context_tokens_total"], cw["estimated_context_tokens_total"]),
            "provider_confirmed_mock_input_tokens_total": _delta(bpm["input_tokens_total"], pm["input_tokens_total"]),
            "provider_confirmed_mock_input_tokens_mean_per_request": _delta(bpm["input_tokens_mean_per_request"], pm["input_tokens_mean_per_request"]),
            "static_prefix_retention_ratio": _delta(baseline["prefix"]["wire"]["static_prefix_retention_ratio"], run["prefix"]["wire"]["static_prefix_retention_ratio"]),
            "message_prefix_retention_ratio_mean": _delta(baseline["prefix"]["wire"]["message_prefix_retention_ratio_mean"], run["prefix"]["wire"]["message_prefix_retention_ratio_mean"]),
            "context_prefix_retention_ratio_mean": _delta(baseline["prefix"]["wire"].get("context_prefix_retention_ratio_mean"), run["prefix"]["wire"].get("context_prefix_retention_ratio_mean")),
            "file_cache_hits": _delta(baseline["file_cache"]["hits"], run["file_cache"]["hits"]),
            "baseline_repeated_read_operations": _delta(baseline["file_cache"]["baseline_repeated_read_operations"], run["file_cache"]["baseline_repeated_read_operations"]),
            "accepted_trials": _delta(baseline["trials"]["accepted"], run["trials"]["accepted"]),
            "independently_verified_successes": _delta(baseline["trials"]["independently_verified_successes"], run["trials"]["independently_verified_successes"]),
            "mean_trial_duration_ms": _delta(baseline["trials"]["mean_trial_duration_ms"], run["trials"]["mean_trial_duration_ms"]),
            "hook_processing_ms_total": _delta(baseline["overhead"].get("hook_processing_ms_total"), run["overhead"].get("hook_processing_ms_total")),
        }
        # Per-task outcome preservation relative to baseline
        regressions = []
        improvements = []
        preserved_tasks = []
        for tid in run["information_preservation"]["task_order"]:
            bpt = baseline["information_preservation"]["per_task_outcomes"].get(tid)
            vpt = run["information_preservation"]["per_task_outcomes"].get(tid)
            if not bpt or not vpt:
                continue
            b_acc = all(bpt["acceptance_passed"])
            v_acc = all(vpt["acceptance_passed"])
            if b_acc and not v_acc:
                regressions.append(tid)
            elif not b_acc and v_acc:
                improvements.append(tid)
            else:
                preserved_tasks.append({"task_id": tid, "accepted_both": b_acc, "variant_verified_successes": vpt["verified_success"], "baseline_verified_successes": bpt["verified_success"]})
        rows.append({
            "run_id": rid, "mode": run["mode"], "harness": run["harness"],
            "ief_components": run["ief_components"], "experiment_id": run["experiment_id"],
            "experiment_version": run["experiment_version"],
            "trials": run["trials"],
            "context": run["context"],
            "context_accounting": run["context_accounting"],
            "tool_reduction": run["tool_reduction"],
            "file_cache": run["file_cache"],
            "context_dedup": run["context_dedup"],
            "prefix": run["prefix"],
            "task_memory": run["task_memory"],
            "tool_result_availability": run["tool_result_availability"],
            "overhead": run["overhead"],
            "routing": run.get("routing") or _routing_summary([]),
            "information_preservation": run["information_preservation"],
            "legacy_components": run["legacy_components"],
            "telemetry_event_counts": run["telemetry_event_counts"],
            "deltas_vs_baseline": deltas,
            "acceptance_outcome_comparison": {
                "baseline_run_id": baseline_id,
                "regressions": regressions, "improvements": improvements,
                "preserved_tasks": preserved_tasks,
                "acceptance_outcome_preserved": len(regressions) == 0,
            },
        })
    comparison = {
        "baseline_run_id": baseline_id,
        "variant_run_ids": ordered_ids[1:],
        "rows": rows,
        "notes": [
            "All context measurements are offline scripted-mock measurements; they validate context transformation mechanics and must not be presented as real inference savings or quality improvement.",
            "Estimated tokens use deterministic heuristic ceil(chars/4) with wire context chars from the mock request bodies; provider-confirmed usage is the scripted-mock provider's returned usage recorded by the engine and is reported separately. They are never conflated.",
            "Byte-identical prefix retention is measured on actual wire request hashes/chars and on plugin canonical serialization; no provider cache hits are reported without provider evidence.",
            "Per-request dedup applications repeat each request; unique duplicate calls and max chars elided in a single request are reported instead of summing repeated applications.",
            "Component overhead is plugin hook processing time plus shared engine-process memory samples; baseline has no IEF plugin installed, so plugin overhead is not applicable rather than zero.",
            "Optional simulated provider routing decisions are logged by the scripted mock and labelled simulated_offline; they are not real provider selection, availability or billing evidence.",
        ],
    }
    return {
        "schema_version": IEF_ANALYSIS_SCHEMA,
        "generated_at": _now_iso(),
        "data_classification": "measured_offline_scripted_mock",
        "evidence_scope": "Offline scripted-mock context-intelligence experiments only. Context reductions, estimated token differences, prefix stability and plugin overhead are offline measurements; they are not real model inference savings, provider cache hits or quality improvement evidence. The 30-50% aspirational savings target is not established by these measurements.",
        "inputs": [{"run_id": s["run_id"], "kind": s["kind"], "path": s["path"]} for s in sources],
        "runs": runs,
        "comparison": comparison,
        "definitions": {
            "wire_context_chars": "length of canonical JSON for system + tools + messages sent to the offline scripted mock (content-free sizes/hashes logged by the mock)",
            "estimated_context_tokens": "heuristic ceil(context_chars / 4) summed per request; estimated, not a model tokenizer or provider-confirmed usage",
            "provider_confirmed_mock_usage": "prompt_tokens returned by the offline scripted-mock provider API and recorded via engine usage; synthetic offline mock usage, not real provider tokenization",
            "prefix_retention": "byte-identical static prefix and message-prefix retention across successive primary requests measured from wire hashes; local measurement, not provider cache hit evidence",
            "duplicate_retrieval_reduction": "file cache hits/marker elisions, context dedup unique duplicate calls/max elided chars per request, repeated read operations",
            "information_preservation": "trial acceptance/verification outcomes, explicit error/exit/location preservation in reductions, dedup skips for verification/failures, evidence backing and observed-vs-inferred task memory separation",
            "overhead": "plugin hook processingMs (Date/process.hrtime around hook work) and process.memoryUsage() samples of the shared engine process; not an isolated per-component profile",
            "provider_routing": "optional simulated_offline routing decisions recorded inside the deterministic scripted mock (sticky/sticky_failover/round_robin between named synthetic providers); never real provider routing or billing",
        },
        "limitations": [
            "Offline scripted mock only; no genuine model inference, provider tokenization, provider cache hits or real expenditure.",
            "Scripted-mock deterministic trajectories are not representative of real model behavior, token distributions or latency.",
            "Estimated tokens (chars/4) differ from provider-confirmed usage and from real model tokenizers; both are reported separately.",
            "Small deterministic runs (single trial per task in lab examples) are for component verification, not statistical performance claims.",
            "Offline context reduction percentages do not establish real inference savings or quality improvement; future separately authorized model experiments are required.",
        ],
    }


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _fmt(x: Any, digits: int = 2) -> str:
    if x is None:
        return "n/a"
    if isinstance(x, bool):
        return "yes" if x else "no"
    if isinstance(x, (int, float)):
        return f"{x:,.{digits}f}"
    return str(x)


def _fmt_pct(x: Any) -> str:
    return "n/a" if x is None else f"{x:.1f}%"


def render_markdown(analysis: dict[str, Any]) -> str:
    comp = analysis["comparison"]
    rows = comp["rows"]
    base = rows[0]
    lines = [
        "# Athelia IEF Experimental Comparison Report (ATH-ELIA-IEF-01, local)",
        "",
        f"Schema: `{analysis['schema_version']}`  ·  generated {analysis['generated_at']}  ·  classification: **{analysis['data_classification']}**",
        "",
        f"> {analysis['evidence_scope']}",
        "",
        "## Comparison summary (baseline vs variants)",
        "",
        "| Run | Mode | Components | Trials accepted/verified | Wire context chars total (mean/req) | Est. tokens Δ vs baseline (offline heuristic) | Mock-provider input tokens Δ vs baseline | Static prefix retention | Byte-identical request-prefix retention | Cache hits | Dedup unique calls | Plugin hook ms total | Evidence files | Acceptance preserved |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in rows:
        cw = r["context"]["wire"]
        d = r["deltas_vs_baseline"]
        est = d["estimated_context_tokens_total"]
        prov = d["provider_confirmed_mock_input_tokens_total"]
        est_s = "n/a" if est.get("saved") is None else f"{est['saved']:+,.0f} ({_fmt_pct(est.get('pct_change'))})"
        prov_s = "n/a" if prov.get("saved") is None else f"{prov['saved']:+,.0f} ({_fmt_pct(prov.get('pct_change'))})"
        comps = ", ".join(r["ief_components"]) if r["ief_components"] else "(none)"
        lines.append(
            f"| {r['run_id']} | {r['mode']} | {comps} | {r['trials']['accepted']}/{r['trials']['submitted']} accepted, {r['trials']['independently_verified_successes']} verified | "
            f"{_fmt(cw['context_chars_total'], 0)} ({_fmt(cw['context_chars_mean_per_request'], 1)}) | {est_s} | {prov_s} | "
            f"{_fmt_pct((r['prefix']['wire'].get('static_prefix_retention_ratio') or 0) * 100 if r['prefix']['wire'].get('static_prefix_retention_ratio') is not None else None)} | "
            f"{_fmt_pct((r['context']['wire'].get('context_prefix_retention_ratio_mean') or 0) * 100 if r['context']['wire'].get('context_prefix_retention_ratio_mean') is not None else None)} | "
            f"{r['file_cache']['hits']} | {r['context_dedup']['unique_duplicate_calls']} | {_fmt(r['overhead'].get('hook_processing_ms_total'), 2)} | "
            f"{r['tool_result_availability']['evidence_artifact_files_count']} ({r['tool_result_availability']['evidence_artifact_bytes']} B) | "
            f"{_fmt(r['acceptance_outcome_comparison']['acceptance_outcome_preserved'])} |")
    lines += [
        "",
        "Legend: `Wire context chars` are content-free canonical sizes of the actual scripted-mock request bodies (system + tools + messages). `Est. tokens Δ` is the offline heuristic `ceil(chars/4)` difference, shown as baseline − variant (positive = smaller context); it is **not** a provider tokenizer count or real inference savings. `Mock-provider input tokens Δ` uses the scripted-mock provider usage counters recorded by the engine; it is an offline synthetic provider measurement, not real provider billing. `Byte-identical request-prefix retention` is the measured LCP between each successive request's canonical tools+messages serialization (tools first, then messages; OpenCode places base system instructions in messages[0] with dynamic IEF memory appended in its tail); it is a local byte-prefix measurement, not provider cache-hit evidence — **no provider cache hit is reported or claimed**.",
        "",
        "## Context accounting (Component 1: estimated tokens by category)",
        "",
        "Estimates use deterministic heuristic tokenization (provider/model tokenizer not exposed in OpenCode 2.4.2 context hooks); provider-confirmed mock usage is shown separately and never conflated with estimates.",
        "",
    ]
    has_acct = any(r["context_accounting"].get("status") == "measured_plugin_estimated_context" for r in rows)
    if not has_acct:
        lines.append("Context accounting component was not enabled in these runs (`context_accounting` produces the 11-category breakdown; wire context sizes and provider-confirmed mock usage are still reported above).")
        lines.append("")
    else:
        categories_def = next((r["context_accounting"].get("categories_definition") for r in rows if r["context_accounting"].get("categories_definition")), [])
        lines += [
            "| Category | " + " | ".join(f"{r['run_id']} mean est. tokens/request" for r in rows) + " |",
            "|---|" + "---:|" * len(rows),
        ]
        for cat in categories_def:
            cells = []
            for r in rows:
                ca = r["context_accounting"]
                v = (ca.get("mean_categories_estimated_tokens_per_request") or {}).get(cat)
                cells.append(_fmt(v, 1))
            lines.append(f"| {cat} | " + " | ".join(cells) + " |")
        lines.append("| **estimated total (mean/request)** | " + " | ".join(_fmt(r["context_accounting"].get("estimated_final_tokens_mean_per_request"), 1) for r in rows) + " |")
        lines.append("| **provider-confirmed mock input tokens (mean/request)** | " + " | ".join(_fmt(r["context_accounting"].get("provider_confirmed_mock_input_tokens_mean_per_request"), 1) for r in rows) + " |")
        lines.append("")
    lines += [
        "## Per-run detail",
        "",
    ]
    for r in rows:
        lines += [
            f"### {r['run_id']} — `{r['mode']}`",
            "",
            f"- Components: {', '.join(r['ief_components']) if r['ief_components'] else '(none)'}  ·  trials: {r['trials']['submitted']}  ·  classifications: {r['trials']['classifications']}",
            f"- Information preservation checks all pass: **{r['information_preservation']['all_checks_pass']}**",
        ]
        for cname, chk in r["information_preservation"]["checks"].items():
            lines.append(f"  - {cname}: {chk.get('status')} — {chk.get('detail')}")
        if r["acceptance_outcome_comparison"]["regressions"]:
            lines.append(f"- **Acceptance regressions vs baseline:** {r['acceptance_outcome_comparison']['regressions']}")
        tr = r["tool_reduction"]
        if tr["events"]:
            lines.append(f"- Tool output reduction: {tr['events']} events, saved {tr['saved_chars_total']:,} chars, strategies={ {k: v['events'] for k, v in tr['by_strategy'].items()} }, preserved errors={tr['preserved_error_lines_total']}, exit-code events={tr['preserved_exit_code_events']}, evidence refs={len(tr['evidence_refs'])}, retrieval calls={tr['retrieval_tool_calls']}")
        fc = r["file_cache"]
        if fc["status"] == "measured_plugin_file_cache":
            lines.append(f"- Revision file cache: reads={fc['reads']} hits={fc['hits']} misses={fc['misses']} hit_rate={_fmt(fc['hit_rate'], 3)} marker_hits={fc['marker_hits']} marker_elided_chars={fc['marker_elided_chars']} invalidations={fc['invalidations']} stale/external invalidations={fc['stale_or_external_invalidations']} rehydrated={fc['rehydrated']} reference_unavailable={fc['reference_unavailable']}  ·  baseline repeated read operations={fc['baseline_repeated_read_operations']}")
        dd = r["context_dedup"]
        if dd["status"] == "measured_plugin_context_dedup":
            lines.append(f"- Context deduplication: unique duplicate calls={dd['unique_duplicate_calls']} max elided chars/request={dd['max_elided_chars_per_request']} skipped (preserved)={dd['unique_skipped']}")
        pp = r["prefix"]
        wp = pp["wire"]
        lines.append(f"- Prefix stability (wire, offline mock): pairs={wp['pairs']} static(tools/system) prefix identical={wp['static_prefix_identical_pairs']}/{wp['pairs']} (ratio {_fmt(wp['static_prefix_retention_ratio'], 3)}), byte-identical request-prefix LCP retention mean={_fmt(wp['context_prefix_retention_ratio_mean'], 4)} (exact pairs {wp['context_prefix_exact_pairs']}/{wp['context_prefix_lcp_pairs']}), strict message-identity prefix exact={wp['messages_prefix_exact_pairs']}/{wp['pairs']} (ratio {_fmt(wp['messages_prefix_exact_ratio'], 3)})  ·  provider cache hit claim: {pp['wire']['provider_cache_hit']['status']}")
        if pp["plugin_component"].get("events"):
            pc = pp["plugin_component"]
            lines.append(f"- Prefix component plugin stats: pairs={pc['pairs']} stable-system identical={pc['stable_system_identical_pairs']} tools identical={pc['tools_identical_pairs']} messages prefix exact={pc['messages_prefix_exact_pairs']} mean retention={_fmt(pc['mean_message_prefix_retention_ratio'], 4)}")
        tm = r["task_memory"]
        if tm["status"] == "measured_plugin_task_memory":
            lines.append(f"- Task memory: snapshots={tm['events']} compaction_preserved_events={tm['compaction_preserved_events']} last_chars={tm['last_memory_chars']} observed_vs_inferred_separated={tm['observed_vs_inferred_separated']} observed_items={tm['observed_item_count']} interpretations={tm['model_interpretation_count']} last_verification={tm['last_verification_status']}")
        av = r["tool_result_availability"]
        lines.append(f"- Tool-result availability/evidence: truncation markers={av['truncation_markers_events']} evidence refs={av['evidence_refs']} present in artifacts={av['evidence_refs_present_in_artifacts']} artifacts={av['evidence_artifact_files_count']} files/{av['evidence_artifact_bytes']} B retrieval tool available={av['retrieval_tool_available']} calls={av['retrieval_tool_calls']}")
        ov = r["overhead"]
        lines.append(f"- Overhead: status={ov['status']} hook total={_fmt(ov.get('hook_processing_ms_total'), 3)} ms mean={_fmt(ov.get('hook_processing_ms_mean'), 3)} ms max={_fmt(ov.get('hook_processing_ms_max'), 3)} ms; process RSS last={_fmt(ov.get('plugin_process_rss_bytes_last'), 0)} B max={_fmt(ov.get('plugin_process_rss_bytes_max'), 0)} B; IEF telemetry artifacts={ov.get('ief_telemetry_artifact_bytes')} B; mean trial duration={_fmt(ov.get('mean_trial_duration_ms'), 1)} ms")
        rt = r.get("routing") or {}
        if rt.get("status") == "measured_simulated_offline_routing":
            lines.append(f"- Simulated provider routing (offline mock, NOT real routing/billing): requests={rt['requests_routed']} providers={rt['provider_request_counts']} reasons={rt['reason_counts']} outcomes={rt['outcome_counts']} failovers={rt['failover_events']} synthetic routed cost est=${_fmt(rt.get('simulated_routed_cost_usd_estimate_total'), 6)}")
        lines.append("")
    lines += [
        "## Notes and limitations",
        "",
    ]
    for n in comp.get("notes", []) + analysis.get("limitations", []):
        lines.append(f"- {n}")
    lines += [
        "",
        "See `runtime/athelia/lab/ief/README.md` / the ATH-ELIA-IEF-01 engineering report for component semantics, feature flags and adversarial correctness tests.",
        "",
    ]
    return "\n".join(lines)


def format_analysis_text(analysis: dict[str, Any]) -> str:
    lines = [
        f"IEF analysis {analysis['schema_version']}  classification={analysis['data_classification']}",
        analysis["evidence_scope"],
    ]
    for r in analysis["comparison"]["rows"]:
        cw = r["context"]["wire"]
        d = r["deltas_vs_baseline"]
        est = d["estimated_context_tokens_total"]
        prov = d["provider_confirmed_mock_input_tokens_total"]
        lines.append(
            f"  {r['run_id']} [{r['mode']}]: trials={r['trials']['submitted']} accepted={r['trials']['accepted']} "
            f"wire_context_chars={_fmt(cw['context_chars_total'], 0)} est_tokens_saved={_fmt(est.get('saved'), 0)} "
            f"mock_provider_input_saved={_fmt(prov.get('saved'), 0)} cache_hits={r['file_cache']['hits']} "
            f"dedup_unique={r['context_dedup']['unique_duplicate_calls']} hook_ms={_fmt(r['overhead'].get('hook_processing_ms_total'), 2)} "
            f"evidence_files={r['tool_result_availability']['evidence_artifact_files_count']} "
            f"acceptance_preserved={r['acceptance_outcome_comparison']['acceptance_outcome_preserved']}")
    return "\n".join(lines)


def write_analysis_exports(analysis: dict[str, Any], *, out_json: str | Path | None = None, out_md: str | Path | None = None) -> dict[str, str]:
    written: dict[str, str] = {}
    if out_json:
        p = Path(out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(analysis, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written["json"] = str(p)
    if out_md:
        p = Path(out_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render_markdown(analysis), encoding="utf-8")
        written["markdown"] = str(p)
    return written


def retrieve_trial_evidence(run_ref: str, trial_id: str, ref: str, *, runs_dir: Path | None = None, start_line: int | None = None, end_line: int | None = None, max_chars: int = 8000) -> dict[str, Any]:
    """On-demand local retrieval of a trial's persisted IEF evidence artifact."""
    try:
        run_dir = resolve_run_dir(run_ref, Path(runs_dir).expanduser().resolve() if runs_dir else None)
    except StorageError as e:
        raise IefAnalysisError(str(e)) from e
    td = run_dir / "trials" / trial_id
    if not (td / "trial.json").is_file():
        raise IefAnalysisError(f"trial {trial_id!r} not found in run {run_dir}")
    rel = ref.strip().replace("\\", "/")
    if not rel.startswith("ief-evidence/"):
        rel = "ief-evidence/" + rel
    name = rel[len("ief-evidence/"):]
    if not name or "/" in name or ".." in name or not all(c.isalnum() or c in "._-" for c in name):
        raise IefAnalysisError("invalid evidence ref: expected ief-evidence/<safe-filename>")
    path = td / "artifacts" / "ief-evidence" / name
    if not path.is_file():
        raise IefAnalysisError(f"evidence artifact not found: {rel} (trial {trial_id})")
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)
    s = max(1, int(start_line or 1))
    e = min(total, int(end_line or total))
    body = "\n".join(lines[s - 1:e])
    cap = max(100, min(200000, int(max_chars or 8000)))
    truncated = len(body) > cap
    if truncated:
        body = body[:cap]
    return {
        "schema_version": "athelia.ief.evidence_retrieval.v1",
        "run_id": run_dir.name,
        "trial_id": trial_id,
        "ref": rel,
        "path": str(path),
        "start_line": s, "end_line": e, "total_lines": total,
        "chars": len(body), "truncated": truncated,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "text": body,
    }
