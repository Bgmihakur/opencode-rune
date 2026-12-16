"""Experiment runner: disposable workspaces, isolated engine trials, resume, classification."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from . import LAB_ROOT, RUN_SCHEMA, TRIAL_SCHEMA
from .config import ConfigError, ensure_provider_authorized, load_suite, resolve_experiment
from .economics import inr
from .engine import EngineRunError, EngineSetupError, EngineTrial, engine_version, kill_recorded_pids, resolve_engine_bin
from .grader import changed_files_summary, evaluate_criteria, finalize_acceptance, run_acceptance, substitute_placeholders
from .storage import (
    AGENT_FAILURE_CLASSES,
    RunLock,
    StorageError,
    build_plan,
    build_summary,
    collect_trials,
    create_run,
    default_runs_dir,
    load_run,
    load_trial_result,
    quarantine_trial_dir,
    resolve_run_dir,
    save_run,
    trial_dir as trial_dir_path,
    write_summary,
    write_trial_result,
)
from .util import (
    Redactor,
    atomic_write_json,
    atomic_write_text,
    clip,
    iter_workspace_files,
    kill_marker_processes,
    kill_tree,
    now_iso,
    platform_info,
    read_json,
    read_jsonl,
    remove_tree,
    sha256_file,
    sha256_json,
    sha256_text,
    snapshot_workspace,
    stable_json,
    tree_digest,
)


def prepare_trial_workspace(fixture_root: Path, workspace: Path, task: dict[str, Any]) -> None:
    """Create the clean disposable workspace from the immutable fixture copy."""
    if workspace.exists():
        remove_tree(workspace)
    workspace.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(Path(fixture_root), workspace, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"))


def _msg_created(m: dict[str, Any]) -> float:
    t = m.get("time")
    if isinstance(t, dict):
        v = t.get("created") or t.get("completed") or 0
        return float(v) if isinstance(v, (int, float)) else 0.0
    if isinstance(t, (int, float)):
        return float(t)
    return 0.0


def _state_error(state: dict[str, Any]) -> str | None:
    for key in ("error", "errorMessage"):
        v = state.get(key)
        if isinstance(v, dict):
            v = v.get("message") or v.get("name") or str(v)
        if v:
            return clip(str(v), 800)
    md = state.get("metadata")
    if isinstance(md, dict):
        v = md.get("error")
        if v:
            return clip(str(v), 800)
    return None


def _args_preview(tool: str, args: Any) -> Any:
    if not isinstance(args, dict):
        return {"_type": type(args).__name__}
    out: dict[str, Any] = {}
    for k, v in args.items():
        if k in ("oldString", "newString", "content", "patch", "file_text"):
            out[k] = f"<{len(str(v))} chars>" if isinstance(v, str) else "<content>"
        elif isinstance(v, str):
            out[k] = clip(v, 300)
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        else:
            out[k] = clip(stable_json(v), 200)
    return out


def normalize_steps_and_ops(raw: dict[str, Any]) -> dict[str, Any]:
    messages = [m for m in (raw.get("messages") or []) if isinstance(m, dict)]
    assistants = [m for m in messages if m.get("type") == "assistant"]
    # Engine /message returns newest first; sort deterministically by creation time then id.
    assistants_sorted = sorted(enumerate(assistants), key=lambda pair: (_msg_created(pair[1]), pair[0]))
    assistants_sorted = [m for _, m in assistants_sorted]
    journal = (raw.get("runtime") or {}).get("journal") or []
    ops_by_call: dict[str, dict[str, Any]] = {}
    for e in journal:
        if not isinstance(e, dict) or not str(e.get("event", "")).startswith("op."):
            continue
        cid = e.get("callID")
        if not cid and isinstance(e.get("opId"), str) and ":" in e["opId"]:
            cid = e["opId"].split(":")[-1]
        if not cid:
            continue
        rec = ops_by_call.setdefault(cid, {"events": []})
        rec["events"].append(e)
        if e.get("event") in ("op.completed", "op.failed", "op.blocked"):
            rec["terminal"] = e
    steps: list[dict[str, Any]] = []
    tool_ops: list[dict[str, Any]] = []
    for step_idx, m in enumerate(assistants_sorted):
        tokens = m.get("tokens") if isinstance(m.get("tokens"), dict) else {}
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        usage = {
            "input_tokens": int(tokens.get("input") or 0),
            "output_tokens": int(tokens.get("output") or 0),
            "reasoning_tokens": int(tokens.get("reasoning") or 0),
            "cache_read_tokens": int(cache.get("read") or 0),
            "cache_write_tokens": int(cache.get("write") or 0),
        }
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
        parts = m.get("parts") or m.get("content") or []
        step_tool_calls = []
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict) or part.get("type") != "tool":
                continue
            tool = part.get("name") or part.get("tool") or "unknown"
            call_id = part.get("id") or ""
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            inp = state.get("input") if isinstance(state.get("input"), dict) else {}
            status = state.get("status") or "unknown"
            md = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
            exit_code = md.get("exit") if isinstance(md.get("exit"), int) else None
            content = state.get("content")
            if isinstance(content, list):
                out_text = "\n".join((c or {}).get("text", "") for c in content if isinstance(c, dict))
            elif isinstance(content, str):
                out_text = content
            else:
                out_text = ""
            err = _state_error(state)
            if status == "error" and not err:
                err = "tool execution error"
            tpart = part.get("time") if isinstance(part.get("time"), dict) else {}
            dur = None
            if isinstance(tpart.get("start"), (int, float)) and isinstance(tpart.get("end"), (int, float)):
                dur = int(tpart["end"] - tpart["start"])
            jrec = ops_by_call.get(call_id)
            runtime_op = None
            started_ev = None
            blocked_ev = None
            if jrec:
                term = jrec.get("terminal") or {}
                events_list = [e for e in jrec.get("events", []) if isinstance(e, dict)]
                started_ev = next((e for e in events_list if e.get("event") == "op.started"), None)
                blocked_ev = next((e for e in events_list if e.get("event") == "op.blocked"), None)
                runtime_op = {
                    "journalEvents": [e.get("event") for e in events_list],
                    "terminalEvent": term.get("event"),
                    "status": term.get("status"),
                    "fingerprint": term.get("fingerprint"),
                    "error": term.get("error"),
                    "resultHash": term.get("resultHash"),
                    "outputBytes": term.get("outputBytes"),
                    "outputChars": term.get("outputChars"),
                    "inputBytes": (term.get("inputBytes") if term.get("inputBytes") is not None else (started_ev or {}).get("inputBytes")),
                    "inputChars": (term.get("inputChars") if term.get("inputChars") is not None else (started_ev or {}).get("inputChars")),
                    "toolClass": term.get("toolClass") or (started_ev or {}).get("toolClass"),
                    "filesAccessed": term.get("filesAccessed") if isinstance(term.get("filesAccessed"), list) else ((started_ev or {}).get("filesAccessed") or []),
                    "filesChanged": term.get("filesChanged") if isinstance(term.get("filesChanged"), list) else [],
                    "durationMs": term.get("durationMs"),
                    "startedAt": term.get("startedAt") or (started_ev or {}).get("startedAt"),
                    "endedAt": term.get("endedAt"),
                    "blockedCode": (blocked_ev or {}).get("code"),
                    "blockedMessage": (blocked_ev or {}).get("message"),
                    "permissionInterruption": bool(blocked_ev) or bool(term.get("permissionInterruption")),
                    "fileStates": [
                        {"path": fs.get("path"), "preHash": fs.get("preHash"), "preExists": fs.get("preExists"), "plannedPostHash": fs.get("plannedPostHash"), "postHash": fs.get("postHash"), "postExists": fs.get("postExists")}
                        for fs in (term.get("fileStates") or []) if isinstance(fs, dict)
                    ],
                }
            try:
                derived_input_text = stable_json(inp)
            except Exception:
                derived_input_text = ""
            derived_input_bytes = len(derived_input_text.encode("utf-8"))
            derived_path = None
            if isinstance(inp, dict):
                for key in ("path", "filePath", "file_path"):
                    if isinstance(inp.get(key), str) and inp.get(key):
                        derived_path = inp.get(key).replace("\\", "/")
                        break
            derived_files_accessed = [derived_path] if derived_path else []
            derived_files_changed = []
            if status == "completed" and tool in ("edit", "write", "patch", "multiedit", "apply_patch", "notebook_edit") and derived_path:
                derived_files_changed = [derived_path]
            tool_class = (runtime_op or {}).get("toolClass") or (
                "file_mutation" if tool in ("edit", "write", "patch", "multiedit", "apply_patch", "notebook_edit")
                else ("file_read" if tool in ("read",) else ("search" if tool in ("grep", "glob") else ("shell" if tool in ("shell", "bash") else ("network" if tool in ("webfetch", "websearch") else "other"))))
            )
            op = {
                "index": len(tool_ops),
                "step_index": step_idx,
                "callID": call_id,
                "tool": tool,
                "tool_class": tool_class,
                "status": status,
                "exit_code": exit_code,
                "duration_ms": dur if dur is not None else ((runtime_op or {}).get("durationMs")),
                "error": err,
                "args_sha256": sha256_json(inp),
                "args_preview": _args_preview(tool, inp),
                "input_bytes": (runtime_op or {}).get("inputBytes") if (runtime_op or {}).get("inputBytes") is not None else derived_input_bytes,
                "input_chars": (runtime_op or {}).get("inputChars") if (runtime_op or {}).get("inputChars") is not None else len(derived_input_text),
                "output_chars": len(out_text),
                "output_bytes": ((runtime_op or {}).get("outputBytes") if (runtime_op or {}).get("outputBytes") is not None else len(out_text.encode("utf-8"))),
                "output_sha256": sha256_text(out_text) if out_text else None,
                "files_accessed": (runtime_op or {}).get("filesAccessed") if (runtime_op or {}).get("filesAccessed") else derived_files_accessed,
                "files_changed": ((runtime_op or {}).get("filesChanged") if runtime_op is not None else derived_files_changed),
                "permission_interruption": bool((runtime_op or {}).get("permissionInterruption")),
                "runtime": runtime_op,
            }
            tool_ops.append(op)
            step_tool_calls.append({"callID": call_id, "tool": tool, "status": status, "exit_code": exit_code})
        model_info = m.get("model")
        if isinstance(model_info, dict):
            model_ref = "/".join(str(model_info.get(k)) for k in ("providerID", "id") if model_info.get(k))
            if model_info.get("variant"):
                model_ref += "#" + str(model_info.get("variant"))
        else:
            model_ref = str(model_info) if model_info else None
        steps.append({
            "index": step_idx,
            "assistant_message_id": m.get("id"),
            "assistant_message_type": m.get("type"),
            "agent": m.get("agent"),
            "model": model_ref,
            "finish": m.get("finish"),
            "raw_finish": m.get("rawFinish"),
            "cost_usd": float(m.get("cost") or 0.0),
            "usage": usage,
            "tool_calls": step_tool_calls,
        })
    usage_total = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 0, "cost_usd": 0.0}
    for s in steps:
        u = s["usage"]
        for k in ("input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens"):
            usage_total[k] += u[k]
        usage_total["cost_usd"] += s["cost_usd"]
    usage_total["cost_usd"] = round(usage_total["cost_usd"], 9)
    runtime_usage = []
    for e in journal:
        if isinstance(e, dict) and e.get("event") == "usage.step":
            runtime_usage.append({k: e.get(k) for k in ["assistantMessageID", "sessionID", "taskID", "model", "modelRef", "finish", "rawFinish", "costUsd", "inputTokens", "freshInput", "cachedInput", "outputTokens", "reasoningTokens", "cacheReadTokens", "cacheWriteTokens", "billableTokens", "totalTokens", "charged", "source"] if k in e})
    inference_telemetry = [e for e in journal if isinstance(e, dict) and str(e.get("event", "")).startswith("inference.request.")]
    return {"model_steps": steps, "tool_operations": tool_ops, "usage": usage_total, "runtime_usage": runtime_usage, "inference_telemetry": inference_telemetry}


def _op_failed(op: dict[str, Any]) -> bool:
    if op.get("status") in ("error", "failed"):
        return True
    if op.get("error"):
        return True
    ec = op.get("exit_code")
    if isinstance(ec, int) and ec != 0:
        return True
    return False


def sanitize_mock_requests(raw_reqs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in raw_reqs:
        if not isinstance(r, dict):
            continue
        item: dict[str, Any] = {k: r.get(k) for k in [
            "seq", "primary", "step", "script_id", "kind", "tool", "accepted", "model", "reasoning_effort", "max_tokens",
            "request_chars", "context_chars", "system_chars", "tools_chars", "messages_chars", "static_prefix_chars", "message_count",
            "system_sha256", "tools_sha256", "static_prefix_sha256", "messages_sha256", "request_sha256",
            "message_hashes", "message_sizes", "context_prefix_lcp_chars", "previous_context_prefix_chars",
            "routing_simulated", "routed_provider_id", "routing_policy", "routing_reason",
            "routing_request_number", "routing_provider_index", "routing_outcome",
            "routing_estimated_cost_usd", "routing_input_usd_per_million", "routing_output_usd_per_million",
        ] if k in r}
        if isinstance(r.get("usage"), dict):
            item["usage"] = r["usage"]
        if "args" in r:
            item["args_sha256"] = sha256_json(r.get("args"))
            item["args_keys"] = sorted(r.get("args", {}).keys()) if isinstance(r.get("args"), dict) else []
        if isinstance(r.get("http_error"), dict):
            item["http_error"] = r["http_error"]
        out.append(item)
    return out


def summarize_ief(components: list[dict[str, Any]], events: list[dict[str, Any]]) -> dict[str, Any]:
    dict_events = [e for e in events if isinstance(e, dict)]
    counts = Counter(e.get("event") or "unknown" for e in dict_events)
    saved = sum(int(e.get("elidedChars") or 0) for e in dict_events if e.get("event") == "observation.dedup")
    compacted = sum(int(e.get("savedChars") or 0) for e in dict_events if e.get("event") == "tool_output.compacted")
    hints = sum(1 for e in dict_events if e.get("event") == "failure_hint.injected")
    efforts = [{"requestIndex": e.get("requestIndex"), "effort": e.get("effort"), "reason": e.get("reason")} for e in dict_events if e.get("event") == "adaptive_effort.selected"]
    # ATH-ELIA-IEF-01 additive summaries (legacy keys above remain unchanged).
    tr_events = [e for e in dict_events if e.get("event") == "tool_reduction.applied"]
    tr_by_strategy: dict[str, dict[str, int]] = {}
    for e in tr_events:
        st = str(e.get("strategy") or "unknown")
        row = tr_by_strategy.setdefault(st, {"events": 0, "saved_chars": 0, "preserved_error_lines": 0})
        row["events"] += 1
        row["saved_chars"] += int(e.get("savedChars") or 0)
        row["preserved_error_lines"] += int(e.get("preservedErrorLines") or 0)
    dedup_events = [e for e in dict_events if e.get("event") == "context.dedup"]
    dedup_skipped = [e for e in dict_events if e.get("event") == "context.dedup.skipped"]
    fc_events = [e for e in dict_events if e.get("event") == "file_cache.read"]
    fc_invalidations = [e for e in dict_events if e.get("event") == "file_cache.invalidated"]
    acct_events = [e for e in dict_events if e.get("event") == "context.accounting"]
    prefix_events = [e for e in dict_events if e.get("event") == "prefix.stats"]
    tm_events = [e for e in dict_events if e.get("event") == "task_memory.snapshot"]
    comp_events = [e for e in dict_events if e.get("event") == "task_memory.compaction_preserved"]
    processed_events = [e for e in dict_events if e.get("event") == "tool.processed"]
    processing_values = [float(e.get("processingMs")) for e in dict_events if isinstance(e.get("processingMs"), (int, float))]
    evidence_refs = sorted({str(e.get("evidenceRef")) for e in tr_events if e.get("evidenceRef")})
    retrieval_events = [e for e in dict_events if e.get("event") == "evidence.retrieved"]
    source_preserved_events = [e for e in dict_events if e.get("event") == "source_code.preserved"]
    source_partial_events = [e for e in tr_events if isinstance(e.get("sourceRangePreservation"), dict) and e["sourceRangePreservation"].get("status") == "preserved_partial_with_continuation"]
    source_recovery_armed = [e for e in dict_events if e.get("event") == "source_recovery.armed"]
    source_recovery_applied = [e for e in dict_events if e.get("event") == "source_recovery.applied"]
    source_recovery_invalidated = [e for e in dict_events if e.get("event") == "source_recovery.invalidated"]
    tm_transmitted_events = [e for e in tm_events if e.get("transmitted") is True or e.get("injected") is True]
    tm_local_only_events = [e for e in tm_events if e.get("transmitted") is False or e.get("injected") is False]
    last_acct = acct_events[-1] if acct_events else None
    last_prefix = prefix_events[-1] if prefix_events else None
    last_tm = tm_events[-1] if tm_events else None
    last_fc = fc_events[-1] if fc_events else None
    mem_events = [e for e in dict_events if isinstance(e.get("memory"), dict)]
    last_mem = mem_events[-1]["memory"] if mem_events else None
    # ATH-ELIA-IEF-02 execution intelligence additive summaries.
    exec_events = [e for e in dict_events if str(e.get("event") or "").startswith(("execution_", "verification_guard.", "failure_recovery.", "loop_prevention.", "adaptive_controller."))]
    controller_context = [e for e in dict_events if e.get("event") == "adaptive_controller.decision" and e.get("scope") == "context"]
    controller_tool = [e for e in dict_events if e.get("event") == "adaptive_controller.decision" and e.get("scope") == "tool"]
    last_controller = (controller_context[-1] if controller_context else (controller_tool[-1] if controller_tool else None))
    prefix_pairs = [e for e in prefix_events if e.get("first_request") is False]
    complete_prefix_pairs = [e for e in prefix_pairs if "complete_prefix_byte_identical_prefix_to_previous" in e]
    prefix_rates = {
        "pairs": len(prefix_pairs),
        "stable_system_identical": sum(1 for e in prefix_pairs if e.get("stable_system_byte_identical_to_previous") is True),
        "system_full_identical": sum(1 for e in prefix_pairs if e.get("system_full_byte_identical_to_previous") is True),
        "tools_identical": sum(1 for e in prefix_pairs if e.get("tools_byte_identical_to_previous") is True),
        "messages_prefix_exact": sum(1 for e in prefix_pairs if e.get("messages_prefix_byte_identical_to_previous") is True),
        "complete_prefix_byte_identical_pairs": sum(1 for e in complete_prefix_pairs if e.get("complete_prefix_byte_identical_prefix_to_previous") is True),
        "complete_scope_events": sum(1 for e in prefix_events if isinstance(e.get("prefix_measurement_scope"), dict) and e["prefix_measurement_scope"].get("complete_serialized_request_prefix") is True),
        "complete_prefix_exact_retention_ratio_mean": (
            sum(float(e.get("complete_prefix_exact_retention_ratio")) for e in complete_prefix_pairs if isinstance(e.get("complete_prefix_exact_retention_ratio"), (int, float))) / len(complete_prefix_pairs)
            if complete_prefix_pairs else None
        ),
        "estimated_token_prefix_retention_ratio_mean": (
            sum(float((e.get("estimated_token_prefix_retention") or {}).get("estimated_token_prefix_retention_ratio")) for e in complete_prefix_pairs if isinstance((e.get("estimated_token_prefix_retention") or {}).get("estimated_token_prefix_retention_ratio"), (int, float))) / len(complete_prefix_pairs)
            if complete_prefix_pairs else None
        ),
        "mean_message_prefix_retention_ratio": (
            sum(float(e.get("message_prefix_retention_ratio") or 0.0) for e in prefix_pairs) / len(prefix_pairs) if prefix_pairs else None
        ),
        "provider_cache_hit_status": "unavailable_no_provider_evidence",
        "provider_reported_cache_utilization_status": "unavailable_in_plugin_use_engine_provider_telemetry",
    }
    return {
        "components": [c["id"] for c in components],
        "ready": any(e.get("event") == "ief.ready" for e in dict_events),
        "events_count": len(events),
        "event_counts": dict(sorted(counts.items())),
        "dedup_saved_chars": saved,
        "compaction_saved_chars": compacted,
        "total_saved_chars": saved + compacted,
        "failure_hints_injected": hints,
        "effort_decisions": efforts,
        "tool_reduction": {
            "events": len(tr_events), "saved_chars": sum(int(e.get("savedChars") or 0) for e in tr_events),
            "by_strategy": tr_by_strategy, "evidence_refs": evidence_refs,
            "evidence_missing": sum(1 for e in tr_events if not e.get("evidenceAvailable")),
            "retrieval_tool_calls": len(retrieval_events), "retrieved_chars": sum(int(e.get("chars") or 0) for e in retrieval_events),
            "source_code_preserved_events": len(source_preserved_events),
            "source_code_preserved_chars": sum(int(e.get("originalChars") or 0) for e in source_preserved_events),
            "source_range_partial_events": len(source_partial_events),
            "source_recovery_armed_events": len(source_recovery_armed),
            "source_recovery_applied_events": len(source_recovery_applied),
            "source_recovery_invalidated_events": len(source_recovery_invalidated),
        },
        "context_dedup": {
            "applications": len(dedup_events),
            # Dedup re-runs on every context assembly; report the max chars elided in a single request
            # (never sum repeated per-request applications) plus unique duplicate call IDs.
            "elided_chars": max((sum(int(x.get("elidedChars") or 0) for x in dedup_events if x.get("requestIndex") == ri)
                                 for ri in {x.get("requestIndex") for x in dedup_events}), default=0),
            "unique_duplicate_calls": len({str(e.get("callID")) for e in dedup_events if e.get("callID")}),
            "skipped_events": len(dedup_skipped),
            "skipped_by_reason": dict(sorted(Counter(str(e.get("reason")) for e in dedup_skipped).items())),
        },
        "file_cache": {
            "reads": len(fc_events), "hits": sum(1 for e in fc_events if e.get("status") == "hit"),
            "misses": sum(1 for e in fc_events if e.get("status") == "miss"),
            "marker_hits": sum(1 for e in fc_events if e.get("markerApplied") is True),
            "elided_chars_from_hits": sum(int(e.get("elidedChars") or 0) for e in fc_events),
            "invalidations": len(fc_invalidations),
            "stale_invalidations": sum(1 for e in fc_invalidations if e.get("reason") in ("revision_changed", "external_modification", "file_missing_or_unreadable")),
            "rehydrated": sum(1 for e in dict_events if e.get("event") == "file_cache.rehydrated"),
            "reference_unavailable": sum(1 for e in dict_events if e.get("event") == "file_cache.reference_unavailable"),
            "shell_read_only_preserved_events": sum(1 for e in dict_events if e.get("event") == "file_cache.shell_read_only_preserved"),
            "revalidation_events": sum(1 for e in dict_events if e.get("event") == "file_cache.revalidation"),
            "last_stats": (last_fc or {}).get("cacheStats"),
        },
        "context_accounting": (
            {
                "events": len(acct_events), "last_request_index": last_acct.get("requestIndex"),
                "token_kind": last_acct.get("token_kind"), "estimate_method": last_acct.get("estimate_method"),
                "final_total_tokens_estimated": (last_acct.get("final") or {}).get("total_tokens_estimated"),
                "final_total_chars": (last_acct.get("final") or {}).get("total_chars"),
                "raw_total_tokens_estimated": (last_acct.get("raw") or {}).get("total_tokens_estimated"),
                "raw_total_chars": (last_acct.get("raw") or {}).get("total_chars"),
                "category_tokens_estimated": {
                    k: v.get("tokens_estimated") for k, v in ((last_acct.get("final") or {}).get("categories") or {}).items()
                },
                "provider_confirmed_tokens": (last_acct.get("provider_confirmed_tokens") or {}).get("tokens"),
                "provider_confirmed_status": (last_acct.get("provider_confirmed_tokens") or {}).get("status"),
            }
            if last_acct else {"events": 0}
        ),
        "prefix": {
            "events": len(prefix_events), "summary": prefix_rates,
            "last": (
                {k: last_prefix.get(k) for k in (
                    "requestIndex", "stable_prefix_sha256", "system_base_sha256", "system_full_sha256",
                    "complete_prefix_sha256", "tools_sha256", "messages_sha256",
                    "stable_system_byte_identical_to_previous", "system_full_byte_identical_to_previous",
                    "complete_prefix_byte_identical_prefix_to_previous", "complete_prefix_exact_retention_ratio",
                    "estimated_token_prefix_retention", "provider_reported_cache_utilization",
                    "tools_byte_identical_to_previous", "messages_prefix_byte_identical_to_previous",
                    "message_prefix_identical_chars", "previous_messages_chars", "message_prefix_retention_ratio",
                    "provider_cache_hit",
                )}
                if last_prefix else None
            ),
        },
        "task_memory": (
            {
                "snapshots": len(tm_events), "compaction_preserved_events": len(comp_events),
                "compaction_count": (last_tm or {}).get("compactionCount", 0),
                "last_memory_chars": (last_tm or {}).get("memoryChars"),
                "local_only_events": len(tm_local_only_events),
                "transmitted_events": len(tm_transmitted_events),
                "system_prompt_injected_events": sum(1 for e in tm_events if e.get("injected") is True and not e.get("transmission_channel")),
                "transmission_channels": sorted({str(e.get("transmission_channel")) for e in tm_transmitted_events if e.get("transmission_channel")}),
                "last_transmitted": (last_tm or {}).get("transmitted"),
                "last_reconstruction": (last_tm or {}).get("reconstruction"),
                "last_transmission_reason": (last_tm or {}).get("transmission_reason"),
                "observed_vs_inferred_separated": True,
                "last_observed_counts": (last_tm or {}).get("observedCounts"),
                "last_verification_status": (last_tm or {}).get("verification_status"),
                "last_snapshot": (last_tm or {}).get("snapshot"),
            }
            if last_tm else {"snapshots": 0, "compaction_preserved_events": len(comp_events)}
        ),
        "tool_processed": {
            "events": len(processed_events),
            "original_chars": sum(int(e.get("originalChars") or 0) for e in processed_events),
            "final_chars": sum(int(e.get("finalChars") or 0) for e in processed_events),
            "modified": sum(1 for e in processed_events if e.get("modified") is True),
        },
        "execution_intelligence": {
            "events": len(exec_events),
            "phase_changes": sum(1 for e in dict_events if e.get("event") == "execution_task_manager.phase_changed"),
            "loop_suppressions": sum(1 for e in dict_events if e.get("event") == "loop_prevention.redundant_result_suppressed"),
            "repeated_failures_detected": sum(1 for e in dict_events if e.get("event") == "loop_prevention.repeated_failure_detected"),
            "verification_observations": sum(1 for e in dict_events if e.get("event") == "verification_guard.verification_observed"),
            "failure_guidance_queued": sum(1 for e in dict_events if e.get("event") == "failure_recovery.guidance_queued"),
            "failure_guidance_injected": sum(1 for e in dict_events if e.get("event") == "failure_recovery.injected"),
            "effort_selections": sum(1 for e in dict_events if e.get("event") == "execution_effort_allocation.selected"),
            "effort_skipped_explicit": sum(1 for e in dict_events if e.get("event") == "execution_effort_allocation.skipped" and e.get("reason") == "explicit_effort_respected"),
            "controller_context_decisions": len(controller_context),
            "controller_tool_decisions": len(controller_tool),
            "controller_last_mode": last_controller.get("mode") if last_controller else None,
            "controller_last_summary": last_controller.get("summary") if last_controller else None,
        },
        "overhead": {
            "hook_processing_ms_total": round(sum(processing_values), 3),
            "hook_processing_ms_max": round(max(processing_values), 3) if processing_values else 0.0,
            "events_with_timing": len(processing_values),
            "plugin_memory_last": last_mem,
            "telemetry_events_bytes": None,
        },
    }


def summarize_velona_proxy(events: list[dict[str, Any]] | None, accounting: dict[str, Any] | None = None,
                           ledger_doc: dict[str, Any] | None = None) -> dict[str, Any]:
    """Summarize loopback Velona billing-guard proxy events for a trial (INR accounting)."""
    evs = [e for e in (events or []) if isinstance(e, dict)]
    if not evs:
        return {
            "schema_version": "athelia.velona.accounting.v1",
            "status": "unavailable",
            "reason": "not_a_velona_trial_or_no_proxy_events",
            "currency": "INR",
        }
    completed = [e for e in evs if e.get("event") == "request_completed"]
    failures = [e for e in evs if e.get("event") == "request_failed_conservative_charge"]
    usage_unavail = [e for e in evs if e.get("event") == "request_usage_unavailable_conservative_charge"]
    model_invalid = [e for e in evs if e.get("event") == "request_model_identity_invalid_conservative_charge"]
    stream_ambiguous = [e for e in evs if e.get("event") == "request_streaming_ambiguous_conservative_charge"]
    rejected = [e for e in evs if e.get("event") == "budget_rejected"]
    reserved = [e for e in evs if e.get("event") == "request_reserved"]
    token_totals = {"fresh_input_tokens": 0, "cached_input_tokens": 0, "reasoning_tokens": 0,
                    "output_tokens": 0, "output_billed_tokens": 0}
    cost_total = 0.0
    latencies: list[float] = []
    tool_calls = 0
    tool_names: set[str] = set()
    models_returned: set[str] = set()
    assumptions: set[str] = set()
    request_records: list[dict[str, Any]] = []
    for e in completed:
        u = e.get("usage") if isinstance(e.get("usage"), dict) else {}
        for k in token_totals:
            v = u.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                token_totals[k] += v
        c = e.get("cost") if isinstance(e.get("cost"), dict) else {}
        cv = c.get("cost_inr")
        if isinstance(cv, (int, float)) and not isinstance(cv, bool):
            cost_total += float(cv)
        for a in c.get("assumptions") or []:
            assumptions.add(str(a))
        if isinstance(e.get("latency_ms"), (int, float)):
            latencies.append(float(e["latency_ms"]))
        if isinstance(e.get("tool_calls_count"), int):
            tool_calls += int(e["tool_calls_count"])
        for n in e.get("tool_names") or []:
            tool_names.add(str(n))
        if e.get("model_returned"):
            models_returned.add(str(e.get("model_returned")))
        request_records.append({
            "event": "request_completed", "request_id": e.get("request_id"), "ts": e.get("ts"),
            "model_requested": e.get("model_requested"), "model_returned": e.get("model_returned"),
            "upstream_status": e.get("upstream_status"), "stream_requested": e.get("stream_requested"),
            "response_streamed": e.get("response_streamed"), "latency_ms": e.get("latency_ms"),
            "request_bytes": e.get("request_utf8_bytes"), "response_bytes": e.get("response_bytes"),
            "usage": u, "cost": {"cost_inr": cv, "assumptions": c.get("assumptions"), "rates_used": c.get("rates_used"),
                                 "price_verified": c.get("price_verified"), "pricing_source": c.get("pricing_source")},
            "tool_calls_count": e.get("tool_calls_count"), "finish_reason": e.get("finish_reason"),
            "over_reservation": e.get("over_reservation"),
        })
    conservative_charge_total = 0.0
    for e in failures + usage_unavail + model_invalid + stream_ambiguous:
        if isinstance(e.get("latency_ms"), (int, float)):
            latencies.append(float(e["latency_ms"]))
        est = e.get("estimate") if isinstance(e.get("estimate"), dict) else {}
        resv = e.get("reservation_inr", est.get("reservation_inr"))
        if isinstance(resv, (int, float)) and not isinstance(resv, bool):
            conservative_charge_total += float(resv)
        request_records.append({
            "event": e.get("event"), "request_id": e.get("request_id"), "ts": e.get("ts"),
            "upstream_status": e.get("upstream_status"), "outcome": e.get("outcome"), "reason": e.get("reason"),
            "reservation_inr": resv, "latency_ms": e.get("latency_ms"),
            "model_returned": e.get("model_returned"), "response_streamed": e.get("response_streamed"),
        })
    for e in rejected:
        request_records.append({
            "event": "budget_rejected", "request_id": e.get("request_id"), "ts": e.get("ts"),
            "reason": e.get("reason"), "reservation_inr": e.get("reservation_inr"),
        })
    lat_sorted = sorted(latencies)
    mean_lat = (sum(latencies) / len(latencies)) if latencies else None
    median_lat = None
    if lat_sorted:
        n = len(lat_sorted)
        median_lat = lat_sorted[n // 2] if n % 2 else (lat_sorted[n // 2 - 1] + lat_sorted[n // 2]) / 2.0
    ledger_summary = inr.summarize_ledger_doc(ledger_doc)
    return {
        "schema_version": "athelia.velona.accounting.v1",
        "status": "measured_velona_proxy_inr_accounting",
        "currency": "INR",
        "provider": "velona",
        "accounting_source": "local_loopback_billing_guard_proxy",
        "pricing_source": (accounting or {}).get("pricing_source"),
        "price_verified": bool((accounting or {}).get("price_verified", False)),
        "rates_per_million_tokens": (accounting or {}).get("rates_per_million_tokens"),
        "unknown_rate_policy": (accounting or {}).get("unknown_rate_policy"),
        "requests": {
            "proxy_upstream_attempts": len(reserved),
            "completed_with_usage": len(completed),
            "usage_unavailable_conservative": len(usage_unavail),
            "model_identity_invalid_conservative": len(model_invalid),
            "streaming_ambiguous_conservative": len(stream_ambiguous),
            "upstream_or_transport_failures_conservative": len(failures),
            "budget_rejections_before_dispatch": len(rejected),
            "proxy_upstream_retries": 0,
            "automatic_provider_fallback": False,
        },
        "token_totals": token_totals,
        "cost_totals": {
            "calculated_provider_usage_cost_inr": round(cost_total, 6),
            "conservative_charge_from_events_inr": round(conservative_charge_total, 6),
            "total_inference_expenditure_inr": round(cost_total + conservative_charge_total, 6),
            "conservative_unresolved_charge_inr": (ledger_summary or {}).get("unresolved_conservative_charge_inr"),
            "assumptions_observed": sorted(assumptions),
        },
        "latency_ms": {
            "count": len(latencies),
            "total": round(sum(latencies), 3) if latencies else None,
            "mean": round(mean_lat, 3) if mean_lat is not None else None,
            "median": round(median_lat, 3) if median_lat is not None else None,
            "max": round(max(latencies), 3) if latencies else None,
        },
        "models_returned": sorted(models_returned),
        "tool_calls_observed": tool_calls,
        "tool_names_observed": sorted(tool_names),
        "streaming": {
            "requests_stream_requested": sum(1 for e in evs if e.get("event") == "request_reserved" and e.get("stream_requested")),
            "responses_streamed": sum(1 for e in completed if e.get("response_streamed") is True),
            "injected_stream_usage_option": any("stream_options_include_usage_injected" in (e.get("request_modified") or []) for e in completed),
        },
        "ledger": ledger_summary,
        "requests_detail": request_records,
        "wallet_reconciliation": {
            "status": "unavailable_no_wallet_statement",
            "note": "Wallet deductions require explicit dashboard before/after balance evidence during qualification; no wallet API is assumed.",
        },
    }


def _verification_from_runtime(raw: dict[str, Any]) -> dict[str, Any]:
    journal = (raw.get("runtime") or {}).get("journal") or []
    rw = raw.get("runtime_wait") or {}
    task_finished = rw.get("task_finished")
    task_started = rw.get("task_started")
    task_id = (task_finished or task_started or {}).get("taskID")
    verifs = [e for e in journal if isinstance(e, dict) and e.get("event") == "verification.completed" and (not task_id or e.get("taskID") == task_id)]
    last_v = verifs[-1] if verifs else None
    runtime_state = task_finished.get("state") if isinstance(task_finished, dict) else None
    if runtime_state is None and last_v:
        runtime_state = last_v.get("state")
    if runtime_state is None:
        state = (raw.get("runtime") or {}).get("state")
        if isinstance(state, dict):
            tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
            vals = list(tasks.values()) if isinstance(tasks, dict) else []
            vals = sorted([v for v in vals if isinstance(v, dict)], key=lambda v: v.get("updatedAt") or 0)
            if vals:
                runtime_state = vals[-1].get("state")
    verification = {
        "runtime_task_id": task_id,
        "runtime_task_state": runtime_state,
        "task_started": task_started,
        "task_finished": task_finished,
        "last_verification_event": last_v,
        "verification": last_v.get("verification") if last_v else None,
        "executionCompleted": last_v.get("executionCompleted") if last_v else None,
        "checksPassed": last_v.get("checksPassed") if last_v else None,
        "acceptanceSatisfied": last_v.get("acceptanceSatisfied") if last_v else None,
        "acceptanceCriteria": last_v.get("acceptanceCriteria") if last_v else None,
    }
    return verification


def _effective_runtime_state(raw: dict[str, Any]) -> str | None:
    return _verification_from_runtime(raw).get("runtime_task_state")


def classify_trial(raw: dict[str, Any], acceptance: dict[str, Any], tool_ops: list[dict[str, Any]],
                   runtime_task_state: str | None, runtime_budget_events: list[dict[str, Any]],
                   runtime_journal: list[dict[str, Any]]) -> tuple[str, str | None]:
    limit = raw.get("limit_triggered")
    if limit in ("max_steps", "max_requests", "max_estimated_cost_usd", "max_tokens"):
        return "budget_exhausted", limit
    j_budget = [e for e in runtime_journal if isinstance(e, dict) and e.get("event") == "budget.exceeded"]
    if runtime_budget_events or j_budget:
        return "budget_exhausted", "runtime_budget_exceeded"
    if limit == "max_execution_duration" or raw.get("interrupted_by_lab") or runtime_task_state == "interrupted":
        return "interrupted", limit or ("runtime_interrupted" if runtime_task_state == "interrupted" else None)
    if raw.get("idle_outcome") == "cancelled":
        return "interrupted", limit or "engine_cancelled"
    if acceptance.get("passed"):
        return "success", limit
    tool_failures = [op for op in tool_ops if _op_failed(op)]
    if tool_failures:
        return "tool_failure", limit
    if raw.get("idle_outcome") in ("failed", "error"):
        return "agent_error", limit
    if runtime_task_state == "blocked":
        return "agent_error", limit or "runtime_blocked"
    if raw.get("session_done") or raw.get("idle_outcome") == "succeeded":
        return "failed_verification", limit
    return "agent_error", limit or "engine_incomplete"


def make_reproducibility_digest(trial: dict[str, Any]) -> str:
    payload = {
        "schema": "athelia.lab.repro.v1",
        "task_id": trial.get("task_id"),
        "task_version": trial.get("task_version"),
        "fixture_revision": trial.get("fixture_revision"),
        "mode": trial.get("mode"),
        "harness": trial.get("harness"),
        "ief_components": trial.get("ief_components"),
        "seed": trial.get("seed"),
        "classification": trial.get("classification"),
        "acceptance": {
            "passed": (trial.get("acceptance") or {}).get("passed"),
            "exit_code": (trial.get("acceptance") or {}).get("exit_code"),
            "timed_out": (trial.get("acceptance") or {}).get("timed_out"),
            "required_changed_paths_ok": (trial.get("acceptance") or {}).get("required_changed_paths_ok"),
        },
        "evaluation": {
            "passed": (trial.get("evaluation") or {}).get("passed"),
            "criteria": [(c.get("id"), c.get("passed")) for c in ((trial.get("evaluation") or {}).get("criteria") or [])],
        },
        "verification": {
            "runtime_task_state": (trial.get("verification") or {}).get("runtime_task_state"),
            "verification": {
                k: ((trial.get("verification") or {}).get("verification") or {}).get(k)
                for k in ["ran", "passed", "exitCode", "timedOut", "cancelled", "skipReason"]
            },
        },
        "workspace": {
            "final_tree_digest": ((trial.get("workspace") or {}).get("final") or {}).get("tree_digest"),
            "added": ((trial.get("workspace") or {}).get("changes") or {}).get("added"),
            "modified": ((trial.get("workspace") or {}).get("changes") or {}).get("modified"),
            "deleted": ((trial.get("workspace") or {}).get("changes") or {}).get("deleted"),
        },
        "tool_operations": [
            {"tool": op.get("tool"), "status": op.get("status"), "exit_code": op.get("exit_code"), "args_sha256": op.get("args_sha256")}
            for op in ((trial.get("measurements") or {}).get("tool_operations") or [])
        ],
        "model_steps_pattern": [
            {"finish": s.get("finish"), "tools": [t.get("tool") for t in s.get("tool_calls", [])]}
            for s in ((trial.get("measurements") or {}).get("model_steps") or [])
        ],
    }
    return sha256_json(payload)


class LabRunner:
    def __init__(self, run_dir: Path, run_doc: dict[str, Any], keep_workspaces_override: bool | None = None):
        self.run_dir = Path(run_dir)
        self.run_doc = run_doc
        self.keep_workspaces_override = keep_workspaces_override
        self.experiment = run_doc["experiment"]
        self.suite = run_doc["suite"]
        self.retention = run_doc.get("retention") or self.experiment.get("retention") or {}
        self.tasks_by_id = {t["id"]: t for t in self.suite["tasks"]}
        self.fixture_roots = {fid: (LAB_ROOT / meta["path"]).resolve() for fid, meta in self.suite["fixtures"].items()}
        if not self.fixture_roots:
            raise ConfigError("suite defines no fixtures")
        self.fixture_root = next(iter(self.fixture_roots.values()))
        self.plugins = (run_doc.get("provenance") or {}).get("plugins") or {}
        self.run_lock = None

    def _fixture_root_for(self, task: dict[str, Any]) -> Path:
        fid = task["fixture"]
        if fid not in self.fixture_roots:
            raise ConfigError(f"task {task['id']}: unknown fixture {fid!r}")
        return self.fixture_roots[fid]

    def _fixture_digest_for(self, task: dict[str, Any]) -> str:
        fid = task["fixture"]
        return self.suite["fixtures"][fid]["digest"]

    def _trial_placeholders(self, trial_id: str, task: dict[str, Any], workspace: Path | None = None, context_file: Path | None = None, check_results: Path | None = None) -> dict[str, str]:
        td = trial_dir_path(self.run_dir, trial_id)
        ws = workspace if workspace is not None else (self.run_dir / "workspaces" / trial_id)
        return {
            "TRIAL_ID": trial_id,
            "TASK_ID": task["id"],
            "WORKSPACE": str(ws),
            "LAB_ROOT": str(LAB_ROOT),
            "BENCH_ROOT": str(LAB_ROOT / "benchmarks"),
            "CONTEXT_FILE": str(context_file if context_file is not None else (td / "eval-context.json")),
            "CHECK_RESULTS": str(check_results if check_results is not None else (td / "bench-check-results.json")),
            "PYTHON": sys.executable,
        }

    # ---- helpers ---------------------------------------------------------------------------
    def _cleanup_previous_attempt(self, trial_id: str) -> None:
        td = trial_dir_path(self.run_dir, trial_id)
        ws = self.run_dir / "workspaces" / trial_id
        kill_recorded_pids(td)
        kill_marker_processes(f"athelia-lab-{trial_id}")
        if td.exists():
            remove_tree(td)
        if ws.exists():
            remove_tree(ws)

    def _safe_persist_artifacts(self, trial_id: str, raw: dict[str, Any] | None, engine_dir: Path, redactor: Redactor) -> dict[str, Any]:
        try:
            return self._persist_artifacts(trial_id, raw, engine_dir, redactor)
        except Exception as e:  # noqa: BLE001
            try:
                remove_tree(engine_dir)
            except Exception:
                pass
            return {"files": {}, "raw_removed": False, "error": redactor.string(f"artifact persistence failed: {type(e).__name__}: {e}")}

    def _persist_artifacts(self, trial_id: str, raw: dict[str, Any] | None, engine_dir: Path, redactor: Redactor) -> dict[str, Any]:
        td = trial_dir_path(self.run_dir, trial_id)
        if not self.retention.get("keep_artifacts", True):
            remove_tree(engine_dir)
            return {"files": {}, "raw_removed": True, "retention": "artifacts_disabled"}
        art_dir = td / "artifacts"
        art_dir.mkdir(parents=True, exist_ok=True)
        max_bytes = int(self.retention.get("max_artifact_bytes", 1048576))
        files: dict[str, dict[str, Any]] = {}

        def put(rel: str, content: str) -> None:
            p = art_dir / rel
            atomic_write_text(p, content)
            files[rel] = {"bytes": p.stat().st_size, "sha256": sha256_file(p)}

        runtime_dir = engine_dir / "runtime"
        journal_p = runtime_dir / "journal.jsonl"
        if journal_p.is_file():
            lines = journal_p.read_text(encoding="utf-8", errors="replace").splitlines()
            clean = redactor.redact_lines(lines, max_bytes=max_bytes)
            put("journal.jsonl", "\n".join(clean) + ("\n" if clean else ""))
        for name in ("recovery.json", "state.json"):
            p = runtime_dir / name
            if p.is_file():
                try:
                    doc = redactor.value(read_json(p))
                    put(name, json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
                except Exception:
                    pass
        ief_p = engine_dir / "ief.jsonl"
        if ief_p.is_file():
            lines = ief_p.read_text(encoding="utf-8", errors="replace").splitlines()
            clean = redactor.redact_lines(lines, max_bytes=max_bytes)
            put("ief.jsonl", "\n".join(clean) + ("\n" if clean else ""))
        routing_p = engine_dir / "provider-routing.json"
        if routing_p.is_file():
            try:
                rdoc = redactor.value(read_json(routing_p))
                put("provider-routing.json", json.dumps(rdoc, indent=1, ensure_ascii=False) + "\n")
            except Exception:
                pass
        proxy_log_p = engine_dir / "velona-proxy.jsonl"
        if proxy_log_p.is_file():
            try:
                lines = proxy_log_p.read_text(encoding="utf-8", errors="replace").splitlines()
                clean = redactor.redact_lines(lines, max_bytes=max_bytes)
                put("velona-proxy.jsonl", "\n".join(clean) + ("\n" if clean else ""))
            except Exception:
                pass
        proxy_cfg_p = engine_dir / "velona-proxy-config.json"
        if proxy_cfg_p.is_file():
            try:
                # Config file has no credential (api_key_env is a variable name only).
                pdoc = redactor.value(read_json(proxy_cfg_p))
                put("velona-proxy-config.json", json.dumps(pdoc, indent=1, ensure_ascii=False) + "\n")
            except Exception:
                pass
        if raw is not None and isinstance(raw.get("velona_ledger"), dict):
            try:
                ldoc = inr.summarize_ledger_doc(raw["velona_ledger"])
                snap = {
                    "summary": ldoc,
                    "entries": redactor.value((raw["velona_ledger"].get("entries") or [])[-200:]),
                    "rejection_count": len(raw["velona_ledger"].get("rejections") or []),
                }
                put("velona-spend-ledger-snapshot.json", json.dumps(snap, indent=1, ensure_ascii=False) + "\n")
            except Exception:
                pass
        if raw is not None and raw.get("velona_proxy_err_tail"):
            try:
                put("velona-proxy-err.txt", redactor.string(raw["velona_proxy_err_tail"], cap=False))
            except Exception:
                pass
        if raw is not None:
            reqs = sanitize_mock_requests(raw.get("mock_requests") or [])
            clean_reqs = [redactor.value(r) for r in reqs]
            if clean_reqs:
                put("mock-requests.jsonl", "\n".join(json.dumps(r, ensure_ascii=False) + "\n" for r in clean_reqs))
        # IEF tool-output evidence (full local evidence referenced by truncation markers) is persisted
        # into the trial artifacts under ief-evidence/ with redaction and bounded per-file size.
        ief_evidence_dir = engine_dir / "ief-evidence"
        if ief_evidence_dir.is_dir():
            candidates = sorted(p for p in ief_evidence_dir.iterdir() if p.is_file())
            for f in candidates[:32]:
                try:
                    txt = f.read_text(encoding="utf-8", errors="replace")[:200000]
                    put(f"ief-evidence/{f.name}", redactor.string(txt, cap=False))
                except Exception:
                    continue
        serve_p = engine_dir / "serve.out"
        if serve_p.is_file():
            tail = serve_p.read_text(encoding="utf-8", errors="replace")[-4000:]
            put("serve-log.txt", redactor.string(tail, cap=False))
        mock_err_p = engine_dir / "mock.err"
        if mock_err_p.is_file():
            tail = mock_err_p.read_text(encoding="utf-8", errors="replace")[-2000:]
            if tail.strip():
                put("mock-err.txt", redactor.string(tail, cap=False))
        if raw is not None and raw.get("serve_log_tail"):
            if "serve-log.txt" not in files:
                put("serve-log.txt", redactor.string(raw["serve_log_tail"], cap=False))
        # Remove raw engine/runtime artifacts after sanitized artifacts are durable.
        remove_tree(engine_dir)
        return {"files": files, "raw_removed": True, "retention": "redacted_artifacts"}

    def _cleanup_workspace(self, workspace: Path) -> tuple[bool, str | None]:
        keep = self.retention.get("keep_workspaces", False)
        if self.keep_workspaces_override is not None:
            keep = bool(self.keep_workspaces_override)
        if keep:
            return True, None
        ok = remove_tree(workspace)
        return False, None if ok else f"workspace cleanup failed: {workspace}"

    def _base_trial(self, entry: dict[str, Any], task: dict[str, Any], started_at: str, t0: float) -> dict[str, Any]:
        exp = self.experiment
        return {
            "schema_version": TRIAL_SCHEMA,
            "run_id": self.run_doc["run_id"],
            "trial_id": entry["trial_id"],
            "trial_key": entry["trial_key"],
            "index": entry["index"],
            "task_id": task["id"],
            "task_version": task["version"],
            "task_title": task.get("title"),
            "suite": {"name": self.suite["name"], "version": self.suite["version"]},
            "fixture_revision": task["fixture"],
            "fixture_digest": self._fixture_digest_for(task),
            "mode": self.run_doc["mode"],
            "harness": exp["harness"],
            "ief_components": [c["id"] for c in exp["ief_components"]],
            "provider_routing": exp.get("provider_routing"),
            "config_fingerprint": self.run_doc["config_fingerprint"],
            "repetition": entry["repetition"],
            "seed": entry["seed"],
            "started_at": started_at,
            "completed_at": None,
            "duration_ms": 0,
            "classification": "infra_error",
            "failure_category": "infrastructure",
            "completed": True,
            "prompt": {"sha256": sha256_text(task["prompt"]), "chars": len(task["prompt"])},
            "task": {"id": task["id"], "version": task["version"], "fixture": task["fixture"]},
            "execution": {
                "session_id": None, "idle_outcome": None, "limit_triggered": None,
                "interrupted_by_lab": False, "forced_termination": False, "permission_decisions": [],
                "engine_died": False, "session_done": False,
            },
            "verification": {
                "runtime_enabled": exp["harness"] == "athelia", "runtime_task_id": None,
                "runtime_task_state": None, "verification": None,
                "executionCompleted": None, "checksPassed": None, "acceptanceSatisfied": None,
                "acceptanceCriteria": None, "last_verification_event": None, "task_finished": None,
            },
            "acceptance": {
                "command": substitute_placeholders(list(task["acceptance"]["command"]), self._trial_placeholders(entry["trial_id"], task)),
                "expected_exit_code": task["acceptance"]["expected_exit_code"], "exit_code": None,
                "timed_out": False, "duration_ms": 0, "output_tail": "", "output_chars": 0,
                "launch_error": None, "required_changed_paths": list(task["acceptance"].get("required_changed_paths", [])),
                "missing_required_changed_paths": [], "required_changed_paths_ok": False, "passed": False,
                "ran": False,
            },
            "evaluation": {"criteria": [], "rule": "all_required_criteria_pass", "passed": False, "detail": ""},
            "workspace": {"initial": None, "final": None, "changes": None, "post_acceptance_tree_digest": None,
                          "acceptance_modified_workspace": None, "kept": False, "path": None, "cleanup_error": None},
            "measurements": {
                "model_steps": [], "usage": {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
                                               "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 0, "cost_usd": 0.0},
                "tool_operations": [], "runtime_usage": [], "runtime_journal_event_counts": {},
                "runtime_budget_events": [], "runtime_cancel_tree_killed": [], "mock_requests": [],
                "velona_accounting": summarize_velona_proxy([], exp.get("accounting"), None),
                "ief": {"components": [c["id"] for c in exp["ief_components"]], "ready": False, "events": [], "summary": summarize_ief(exp["ief_components"], [])},
            },
            "artifacts": {},
            "reproducibility_digest": None,
            "error": None,
            "infra_error": None,
        }

    def _finalize_trial_workspace(self, trial: dict[str, Any], workspace: Path, initial: dict[str, Any] | None,
                                  final: dict[str, Any] | None, post_acc: dict[str, Any] | None, redactor: Redactor, fixture_root: Path | None = None) -> None:
        changes = None
        if initial and final:
            patch_max = max(1000, int(self.retention.get("max_string_chars", 8192)) - 1000)
            changes = changed_files_summary(initial, final, fixture_root or self.fixture_root, workspace, redactor,
                                            store_diff=bool(self.retention.get("store_diff", True)), max_patch_chars=patch_max)
        trial["workspace"]["initial"] = initial
        trial["workspace"]["final"] = final
        trial["workspace"]["changes"] = changes
        if final and post_acc:
            trial["workspace"]["post_acceptance_tree_digest"] = post_acc.get("tree_digest")
            trial["workspace"]["acceptance_modified_workspace"] = post_acc.get("tree_digest") != final.get("tree_digest")
        kept, cleanup_err = self._cleanup_workspace(workspace)
        trial["workspace"]["kept"] = kept
        trial["workspace"]["path"] = str(workspace) if kept else None
        trial["workspace"]["cleanup_error"] = cleanup_err

    # ---- a single trial --------------------------------------------------------------------
    def run_trial(self, entry: dict[str, Any]) -> dict[str, Any]:
        trial_id = entry["trial_id"]
        task = self.tasks_by_id[entry["task_id"]]
        td = trial_dir_path(self.run_dir, trial_id)
        workspace = self.run_dir / "workspaces" / trial_id
        started_at = now_iso()
        t0 = time.time()
        fixture_root = self._fixture_root_for(task)
        trial = self._base_trial(entry, task, started_at, t0)
        if self.retention.get("store_prompt_text"):
            trial["prompt"]["text"] = task["prompt"]
        self._cleanup_previous_attempt(trial_id)
        td.mkdir(parents=True, exist_ok=True)
        redactor = Redactor(max_chars=int(self.retention.get("max_string_chars", 8192)))
        engine_dir = td / "engine"
        engine: EngineTrial | None = None
        raw: dict[str, Any] | None = None
        infra_error: str | None = None
        initial = final = post_acc = None
        changes = None
        acceptance_raw = None

        try:
            prepare_trial_workspace(fixture_root, workspace, task)
            initial = snapshot_workspace(workspace)
            engine = EngineTrial(
                trial_id=trial_id, trial_dir=td, workspace=workspace, task=task,
                experiment=self.experiment, fixture_root=fixture_root, run_dir=self.run_dir, plugins=self.plugins,
            )
            raw = engine.run()
        except EngineSetupError as e:
            infra_error = f"engine_setup_error: {e}"
        except EngineRunError as e:
            infra_error = f"engine_run_error: {e}"
        except Exception as e:  # noqa: BLE001
            infra_error = f"{type(e).__name__}: {e}"
        finally:
            if engine is not None:
                try:
                    engine.close()
                except Exception:
                    pass
            kill_recorded_pids(td)
            kill_marker_processes(f"athelia-lab-{trial_id}")

        # Evaluate workspace even for interrupted/failed agent runs (and if workspace was created).
        if workspace.exists():
            final = snapshot_workspace(workspace)
            try:
                patch_max = max(1000, int(self.retention.get("max_string_chars", 8192)) - 1000)
                changes = changed_files_summary(initial, final, fixture_root, workspace, redactor,
                                                store_diff=bool(self.retention.get("store_diff", True)), max_patch_chars=patch_max) if initial else None
                context_path = td / "eval-context.json"
                check_results_path = td / "bench-check-results.json"
                assistant_texts = []
                if raw is not None:
                    msgs = [m for m in (raw.get("messages") or []) if isinstance(m, dict) and m.get("type") == "assistant"]
                    msgs_sorted = sorted(enumerate(msgs), key=lambda pair: (_msg_created(pair[1]), pair[0]))
                    for _, m in msgs_sorted:
                        texts = []
                        for part in (m.get("parts") or m.get("content") or []):
                            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                                texts.append(part["text"])
                        if texts:
                            assistant_texts.append("\n".join(texts))
                pre_norm = normalize_steps_and_ops(raw) if raw is not None else None
                eval_ctx = {
                    "schema_version": "athelia.bench.context.v1",
                    "trial_id": trial_id, "task_id": task["id"], "run_id": self.run_doc["run_id"],
                    "mode": self.run_doc.get("mode"), "harness": self.experiment.get("harness"),
                    "assistant_messages": assistant_texts,
                    "assistant_text": "\n\n".join(assistant_texts),
                    "final_text": assistant_texts[-1] if assistant_texts else "",
                    "idle_outcome": raw.get("idle_outcome") if raw is not None else None,
                    "limit_triggered": raw.get("limit_triggered") if raw is not None else None,
                    "interrupted_by_lab": bool(raw.get("interrupted_by_lab")) if raw is not None else False,
                    "tool_operations": [
                        {k: op.get(k) for k in ("tool", "status", "exit_code", "error", "args_sha256", "args_preview")}
                        for op in ((pre_norm or {}).get("tool_operations") or [])
                    ],
                    "permission_decisions": (raw.get("permission_decisions") or []) if raw is not None else [],
                }
                atomic_write_json(context_path, redactor.value(eval_ctx))
                acceptance_raw = run_acceptance(workspace, task, redactor, trial_id, extra_placeholders=self._trial_placeholders(trial_id, task, workspace, context_path, check_results_path))
                if acceptance_raw.get("launch_error"):
                    infra_error = infra_error or f"grading_error: {acceptance_raw['launch_error']}"
                post_acc = snapshot_workspace(workspace)
            except Exception as e:  # noqa: BLE001
                infra_error = infra_error or f"grading_error: {type(e).__name__}: {e}"

        trial["completed_at"] = now_iso()
        trial["duration_ms"] = int((time.time() - t0) * 1000)

        if infra_error is not None:
            trial["classification"] = "infra_error"
            trial["failure_category"] = "infrastructure"
            trial["infra_error"] = redactor.string(infra_error)
            trial["error"] = None
            trial["acceptance"]["ran"] = acceptance_raw is not None
            if acceptance_raw is not None and changes is not None:
                trial["acceptance"].update(finalize_acceptance(acceptance_raw, changes, task))
            trial["execution"]["limit_triggered"] = None
            trial["evaluation"] = evaluate_criteria(self.experiment["evaluation"]["criteria"], "infra_error", "infrastructure", trial["acceptance"], None)
            self._finalize_trial_workspace(trial, workspace, initial, final, post_acc, redactor, fixture_root)
            try:
                trial["artifacts"] = self._safe_persist_artifacts(trial_id, raw, engine_dir, redactor)
            except Exception as e:  # noqa: BLE001
                trial["artifacts"] = {"error": redactor.string(str(e))}
            trial = redactor.value(trial)
            write_trial_result(self.run_dir, trial)
            return trial

        assert raw is not None
        norm = normalize_steps_and_ops(raw)
        verification = _verification_from_runtime(raw)
        runtime_journal = (raw.get("runtime") or {}).get("journal") or []
        runtime_budget_events = raw.get("runtime_budget_events") or [
            e for e in runtime_journal if isinstance(e, dict) and e.get("event") == "budget.exceeded"
        ]
        components = self.experiment["ief_components"]
        ief_events = raw.get("ief_events") or []
        ief_summary = summarize_ief(components, ief_events)
        # IEF plugin must be active iff components are configured; otherwise this is an infrastructure defect.
        if components and not ief_summary.get("ready"):
            trial["classification"] = "infra_error"
            trial["failure_category"] = "infrastructure"
            trial["infra_error"] = "IEF components configured but the experimental IEF plugin did not report ready"
            trial["acceptance"]["ran"] = acceptance_raw is not None
            if acceptance_raw is not None and changes is not None:
                trial["acceptance"].update(finalize_acceptance(acceptance_raw, changes, task))
            trial["evaluation"] = evaluate_criteria(self.experiment["evaluation"]["criteria"], "infra_error", "infrastructure", trial["acceptance"], None)
            self._finalize_trial_workspace(trial, workspace, initial, final, post_acc, redactor, fixture_root)
            trial["artifacts"] = self._safe_persist_artifacts(trial_id, raw, engine_dir, redactor)
            trial = redactor.value(trial)
            write_trial_result(self.run_dir, trial)
            return trial
        if not components and ief_events:
            # Without components the IEF plugin should never be installed.
            pass

        acceptance = finalize_acceptance(acceptance_raw, changes, task) if acceptance_raw is not None and changes is not None else dict(trial["acceptance"])
        acceptance["ran"] = acceptance_raw is not None
        velona_events = raw.get("velona_proxy_events") or []
        velona_accounting = summarize_velona_proxy(velona_events, self.experiment.get("accounting"), raw.get("velona_ledger"))
        classification, effective_limit = classify_trial(raw, acceptance, norm["tool_operations"], verification.get("runtime_task_state"), runtime_budget_events, runtime_journal)
        guard_blocked = any(isinstance(e, dict) and (
            e.get("event") in (
                "budget_rejected", "budget_ledger_unavailable",
                "request_usage_unavailable_conservative_charge",
                "request_model_identity_invalid_conservative_charge",
                "request_streaming_ambiguous_conservative_charge",
                "request_failed_conservative_charge",
            )
        ) for e in velona_events)
        if guard_blocked and classification != "success":
            classification = "budget_exhausted"
            effective_limit = "velona_inr_budget_guard_stop"
        failure_category = "none" if classification == "success" else "agent"
        trial["classification"] = classification
        trial["failure_category"] = failure_category
        trial["acceptance"] = acceptance
        trial["execution"] = {
            "session_id": raw.get("session_id"),
            "idle_outcome": raw.get("idle_outcome"),
            "limit_triggered": effective_limit,
            "interrupted_by_lab": bool(raw.get("interrupted_by_lab")),
            "forced_termination": bool(raw.get("forced_termination")),
            "permission_decisions": raw.get("permission_decisions") or [],
            "engine_died": bool(raw.get("engine_died")),
            "session_done": bool(raw.get("session_done")),
        }
        trial["verification"] = {
            "runtime_enabled": self.experiment["harness"] == "athelia",
            "runtime_task_id": verification.get("runtime_task_id"),
            "runtime_task_state": verification.get("runtime_task_state"),
            "verification": verification.get("verification"),
            "executionCompleted": verification.get("executionCompleted"),
            "checksPassed": verification.get("checksPassed"),
            "acceptanceSatisfied": verification.get("acceptanceSatisfied"),
            "acceptanceCriteria": verification.get("acceptanceCriteria"),
            "last_verification_event": verification.get("last_verification_event"),
            "task_finished": verification.get("task_finished"),
        }
        trial["evaluation"] = evaluate_criteria(self.experiment["evaluation"]["criteria"], classification, failure_category, acceptance, effective_limit)
        if classification != "success":
            if classification == "failed_verification":
                trial["error"] = "acceptance criteria failed or verification checks failed"
            elif classification == "tool_failure":
                errs = [op.get("tool") for op in norm["tool_operations"] if _op_failed(op)]
                trial["error"] = f"tool failure(s) observed: {errs}"
            elif classification == "interrupted":
                trial["error"] = f"execution interrupted ({effective_limit or 'interrupted'})"
            elif classification == "budget_exhausted":
                trial["error"] = f"budget/limit exhausted ({effective_limit})"
            elif classification == "agent_error":
                trial["error"] = f"execution did not complete cleanly (idle_outcome={raw.get('idle_outcome')}, runtime_state={verification.get('runtime_task_state')})"
        trial["measurements"] = {
            "model_steps": norm["model_steps"],
            "usage": norm["usage"],
            "tool_operations": norm["tool_operations"],
            "runtime_usage": norm["runtime_usage"],
            "inference_telemetry": norm.get("inference_telemetry", []),
            "mock_requests": sanitize_mock_requests(raw.get("mock_requests") or []),
            "velona_accounting": velona_accounting,
            "runtime_journal_event_counts": dict(sorted(Counter(e.get("event") for e in runtime_journal if isinstance(e, dict)).items())),
            "runtime_budget_events": runtime_budget_events,
            "runtime_cancel_tree_killed": [e for e in runtime_journal if isinstance(e, dict) and e.get("event") == "cancel.tree_killed"],
            "ief": {
                "components": [c["id"] for c in components],
                "ready": ief_summary.get("ready", False),
                "events": ief_events,
                "summary": ief_summary,
            },
        }
        self._finalize_trial_workspace(trial, workspace, initial, final, post_acc, redactor, fixture_root)
        trial["artifacts"] = self._safe_persist_artifacts(trial_id, raw, engine_dir, redactor)
        trial["reproducibility_digest"] = make_reproducibility_digest(trial)
        trial = redactor.value(trial)
        write_trial_result(self.run_dir, trial)
        return trial

    # ---- plan execution --------------------------------------------------------------------
    def _emergency_infra_trial(self, entry: dict[str, Any], err: Exception) -> dict[str, Any]:
        """Record an unexpected per-trial exception as infra_error without aborting unrelated trials."""
        trial_id = entry["trial_id"]
        task = self.tasks_by_id[entry["task_id"]]
        td = trial_dir_path(self.run_dir, trial_id)
        workspace = self.run_dir / "workspaces" / trial_id
        started = now_iso()
        t0 = time.time()
        trial = self._base_trial(entry, task, started, t0)
        redactor = Redactor(max_chars=int(self.retention.get("max_string_chars", 8192)))
        try:
            kill_recorded_pids(td)
            kill_marker_processes(f"athelia-lab-{trial_id}")
            remove_tree(td)
            remove_tree(workspace)
            td.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        trial["completed_at"] = now_iso()
        trial["duration_ms"] = int((time.time() - t0) * 1000)
        trial["classification"] = "infra_error"
        trial["failure_category"] = "infrastructure"
        trial["infra_error"] = redactor.string(f"unexpected trial runner exception: {type(err).__name__}: {err}")
        trial["evaluation"] = evaluate_criteria(self.experiment["evaluation"]["criteria"], "infra_error", "infrastructure", trial["acceptance"], None)
        trial["artifacts"] = {}
        trial = redactor.value(trial)
        try:
            write_trial_result(self.run_dir, trial)
        except Exception:
            pass
        return trial

    def execute(self) -> dict[str, Any]:
        plan = self.run_doc.get("plan", [])
        keys = self.run_doc.get("trial_keys", {})
        total = len(plan)
        for entry in plan:
            tid = entry["trial_id"]
            existing = load_trial_result(self.run_dir, tid, keys.get(tid))
            if existing is not None:
                print(f"[skip] {tid} ({existing.get('classification')})", file=sys.stderr, flush=True)
                continue
            # If a trial dir exists but has no valid terminal result, quarantine corrupt trial.json if present.
            td = trial_dir_path(self.run_dir, tid)
            if td.exists() and (td / "trial.json").is_file():
                quarantine_trial_dir(self.run_dir, tid)
            print(f"[run ] {tid}", file=sys.stderr, flush=True)
            try:
                trial = self.run_trial(entry)
            except Exception as e:  # noqa: BLE001
                trial = self._emergency_infra_trial(entry, e)
            trials_so_far = collect_trials(self.run_dir, self.run_doc)
            summary = build_summary(self.run_doc, trials_so_far)
            summary["status"] = "running"
            write_summary(self.run_dir, summary)
            print(f"       -> {trial.get('classification')} acceptance={trial.get('acceptance', {}).get('passed')} cost=${(trial.get('measurements', {}).get('usage') or {}).get('cost_usd', 0):.6f}", file=sys.stderr, flush=True)
        trials = collect_trials(self.run_dir, self.run_doc)
        infra = sum(1 for t in trials if t.get("classification") == "infra_error")
        self.run_doc["status"] = "completed_with_infrastructure_errors" if infra else "completed"
        save_run(self.run_dir, self.run_doc)
        summary = build_summary(self.run_doc, trials)
        write_summary(self.run_dir, summary)
        return summary


def _new_run(run_doc: dict[str, Any], resolved: dict[str, Any], experiment_path: str | None, experiment_sha: str | None,
             run_id: str | None, runs_dir: Path, keep_workspaces: bool | None) -> Path:
    engine_bin = resolve_engine_bin()
    eng_ver = engine_version(engine_bin)
    run_dir = create_run(
        resolved, runs_dir, run_id=run_id, experiment_path=experiment_path,
        experiment_file_sha256=experiment_sha, engine_info=eng_ver, platform_info=platform_info(),
    )
    return run_dir


def run_experiment(doc: dict[str, Any], *, runs_dir: Path | None = None, run_id: str | None = None,
                   task_filter: list[str] | None = None, repetitions_override: int | None = None,
                   experiment_path: str | None = None, experiment_file_sha256: str | None = None,
                   keep_workspaces: bool | None = None) -> tuple[Path, dict[str, Any]]:
    resolved = resolve_experiment(doc, task_filter=task_filter, repetitions_override=repetitions_override)
    ensure_provider_authorized(resolved["experiment"])
    rd = Path(runs_dir) if runs_dir else default_runs_dir()
    run_dir = _new_run({}, resolved, experiment_path, experiment_file_sha256, run_id, rd, keep_workspaces)
    run_doc = load_run(run_dir)
    with RunLock(run_dir):
        runner = LabRunner(run_dir, run_doc, keep_workspaces_override=keep_workspaces)
        summary = runner.execute()
    return run_dir, summary


def resume_run(run_ref: str, *, runs_dir: Path | None = None, keep_workspaces: bool | None = None) -> tuple[Path, dict[str, Any]]:
    rd = Path(runs_dir) if runs_dir else default_runs_dir()
    run_dir = resolve_run_dir(run_ref, rd)
    run_doc = load_run(run_dir)
    ensure_provider_authorized(run_doc["experiment"])
    # Verify all pinned fixtures remain untouched before continuing.
    suite_fixtures = (run_doc.get("suite") or {}).get("fixtures") or {}
    if not suite_fixtures:
        raise ConfigError("run snapshot has no fixture definitions; refusing to resume")
    for fid, fmeta in suite_fixtures.items():
        fixture_root = (LAB_ROOT / fmeta["path"]).resolve()
        actual = tree_digest(fixture_root)
        expected = fmeta["digest"].split(":", 1)[1] if isinstance(fmeta.get("digest"), str) and ":" in fmeta["digest"] else fmeta.get("digest")
        if actual != expected:
            raise ConfigError(f"fixture digest mismatch during resume for {fid}: expected {expected}, actual {actual}; refusing to run with a modified fixture")
    with RunLock(run_dir):
        run_doc = load_run(run_dir)
        runner = LabRunner(run_dir, run_doc, keep_workspaces_override=keep_workspaces)
        summary = runner.execute()
    return run_dir, summary


def find_trial_result(run_ref: str, trial_id: str, runs_dir: Path | None = None) -> dict[str, Any] | None:
    rd = Path(runs_dir) if runs_dir else default_runs_dir()
    run_dir = resolve_run_dir(run_ref, rd)
    run_doc = load_run(run_dir)
    return load_trial_result(run_dir, trial_id, run_doc.get("trial_keys", {}).get(trial_id))
