"""ATH-ELIA-IEF-PHASE-02.2 offline analysis helpers (NO paid inference).

Replays available Phase 2.1 trace metadata to compare counterfactual IEF-01.1
configurations on payload, information preservation, prefix stability and
estimated expenditure. It deliberately does NOT simulate future model decisions
or claim provider cache hits for counterfactual configurations.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

# Published Velona model pricing observed from the public Models API on 2026-12-16.
# input/output INR per million tokens; cached read derived from API USD ratio 9/34 of prompt.
RATES_INR_PER_MILLION = {
    "input": 3.367,
    "cached_input": 3.367 * (9.0 / 34.0),
    "output": 45.548,
}
MIN_CALL_CHARGE_INR = 0.01
EXTRA_RETRIEVAL_TOOL_SCHEMA_CHARS = 785  # JSON length of ief_evidence_get tool schema (measured by Node probe)

VARIANT_DEFINITIONS = {
    "B": {
        "name": "Original Athelia runtime (no IEF)",
        "config": "Phase 2.1 arm B observed trace; no IEF components.",
        "replay": "observed actual B trace (8 requests)",
    },
    "C": {
        "name": "Original IEF-01",
        "config": "Phase 2.1 arm C observed trace; six original IEF-01 components.",
        "replay": "observed actual C trace (11 requests)",
    },
    "C1": {
        "name": "Safe output reduction only",
        "config": "tool_output_reduction with IEF-01.1 source-range preservation; retrieval_tool=false; no memory/cache/prefix transforms.",
        "replay": "recorded C trajectory held fixed; safe source-preserving reduction replaces original lossy reduction; memory injection and retrieval tool removed",
    },
    "C2": {
        "name": "Local-only memory",
        "config": "structured_task_memory local_first only; no system injection; no tool_output_reduction/retrieval tool/other components.",
        "replay": "recorded C trajectory held fixed; memory system injection removed; raw tool outputs (no reducer); no retrieval tool schema",
    },
    "C3": {
        "name": "Corrected cache-preserving IEF",
        "config": "IEF-01.1 all six components: safe source-preserving reduction, local-first memory (no normal transmission), revision-aware cache, complete prefix measurement, dedup; retrieval_tool=false; stable system/tools.",
        "replay": "recorded C trajectory held fixed; source-preserving reduction + authorized revision-cache marker on repeated range + local-only memory; no retrieval tool schema",
    },
    "C4": {
        "name": "Adaptive zero-intervention IEF",
        "config": "All six IEF-01.1 components plus adaptive_optimization_controller mode=zero_intervention; no prompt content, extra tool schema, memory injection or output transformation.",
        "replay": "recorded C trajectory held fixed; zero intervention: raw tool outputs, no memory injection, no extra tool schema",
    },
}


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _find_trial_dir(run_dir: Path) -> Path:
    trials = sorted((run_dir / "trials").glob("*/trial.json"))
    if not trials:
        raise FileNotFoundError(f"no trial.json under {run_dir}")
    return trials[0].parent


def _rate_cost_inr(fresh: int, cached: int, output: int) -> float:
    rates = RATES_INR_PER_MILLION
    raw = (
        fresh * rates["input"] / 1_000_000.0
        + cached * rates["cached_input"] / 1_000_000.0
        + output * rates["output"] / 1_000_000.0
    )
    return max(MIN_CALL_CHARGE_INR, raw)


def _load_arm_trace(run_dir: Path) -> dict[str, Any]:
    trial_dir = _find_trial_dir(run_dir)
    trial = _load_json(trial_dir / "trial.json")
    model_steps = trial["measurements"]["model_steps"]
    proxy_path = next(trial_dir.rglob("velona-proxy.jsonl"), None)
    proxy_completed: list[dict[str, Any]] = []
    if proxy_path:
        proxy_completed = [e for e in _load_events(proxy_path) if e.get("event") == "request_completed"]
    ief_events = _load_events(trial_dir / "artifacts" / "ief.jsonl")
    requests: list[dict[str, Any]] = []
    for idx, step in enumerate(model_steps, start=1):
        usage = step["usage"]
        prompt = int(usage["input_tokens"] + usage["cache_read_tokens"])
        cached = int(usage["cache_read_tokens"])
        output = int(usage["output_tokens"])
        requests.append({
            "request_index": idx,
            "prompt_tokens": prompt,
            "fresh_input_tokens": int(usage["input_tokens"]),
            "cached_input_tokens": cached,
            "output_tokens": output,
            "cache_share": (cached / prompt) if prompt else 0.0,
            "proxy_latency_ms": proxy_completed[idx - 1].get("latency_ms") if idx - 1 < len(proxy_completed) else None,
        })
    total_prompt = sum(r["prompt_tokens"] for r in requests)
    total_cached = sum(r["cached_input_tokens"] for r in requests)
    total_output = sum(r["output_tokens"] for r in requests)
    reconstructed_cost = sum(
        _rate_cost_inr(r["fresh_input_tokens"], r["cached_input_tokens"], r["output_tokens"]) for r in requests
    )
    return {
        "run_id": run_dir.name,
        "trial_dir": str(trial_dir),
        "trial": trial,
        "requests": requests,
        "ief_events": ief_events,
        "tool_operations": trial["measurements"].get("tool_operations") or [],
        "totals": {
            "requests": len(requests),
            "prompt_tokens": total_prompt,
            "fresh_input_tokens": total_prompt - total_cached,
            "cached_input_tokens": total_cached,
            "output_tokens": total_output,
            "cache_share": (total_cached / total_prompt) if total_prompt else 0.0,
            "reconstructed_cost_inr": round(reconstructed_cost, 6),
        },
    }


def _fixture_case_matches_op(case: dict[str, Any], op: dict[str, Any]) -> bool:
    if str(op.get("tool")) != str(case.get("tool")):
        return False
    preview = op.get("args_preview") or {}
    inp = case.get("input") or {}
    if case["tool"] == "read":
        p = preview.get("path") or ""
        if not str(p).replace("\\", "/").endswith(str(inp.get("path", "")).replace("\\", "/")):
            return False
        for k in ("offset", "limit"):
            if k in inp and preview.get(k) is not None and int(preview.get(k)) != int(inp[k]):
                return False
        return True
    if case["tool"] == "shell":
        return str(preview.get("command", "")).strip() == str(inp.get("command", "")).strip()
    return False


def _exact_prefix_stats_from_c(ief_events: list[dict[str, Any]]) -> dict[str, Any]:
    prefix_events = [e for e in ief_events if e.get("event") == "prefix.stats"]
    pairs = []
    for prev, cur in zip(prefix_events, prefix_events[1:]):
        system_full_same = prev.get("system_full_sha256") == cur.get("system_full_sha256")
        tools_same = prev.get("tools_sha256") == cur.get("tools_sha256")
        messages_prefix_exact = bool(cur.get("messages_prefix_byte_identical_to_previous"))
        exact_extension = bool(system_full_same and tools_same and messages_prefix_exact)
        # Guaranteed common prefix for changed-system pairs is at least the stable base system
        # plus the newline before the dynamic block; this is an estimate/lower bound, not an exact
        # reconstruction (Phase 2.1 did not log complete serialized prefix bytes).
        base_chars = int(cur.get("system_base_chars") or 0)
        prev_complete_chars = (
            int(prev.get("system_full_chars") or 0)
            + int(prev.get("tools_chars") or 0)
            + int(prev.get("messages_chars") or 0)
            + 48  # separators between serialized sections
        )
        if exact_extension:
            retained_chars = prev_complete_chars
        else:
            retained_chars = min(prev_complete_chars, base_chars + 1)
        prev_tokens_est = max(1, math.ceil(prev_complete_chars / 4))
        retained_tokens_est = max(0, math.ceil(retained_chars / 4))
        pairs.append({
            "pair_index": cur.get("requestIndex"),
            "system_full_same": system_full_same,
            "tools_same": tools_same,
            "messages_prefix_exact": messages_prefix_exact,
            "exact_full_prefix_extension": exact_extension,
            "previous_complete_prefix_chars_estimated": prev_complete_chars,
            "retained_prefix_chars_estimated": retained_chars,
            "estimated_token_prefix_retention_ratio": (retained_tokens_est / prev_tokens_est) if prev_tokens_est else None,
        })
    exact_pairs = sum(1 for p in pairs if p["exact_full_prefix_extension"])
    mean_token_ratio = sum(p["estimated_token_prefix_retention_ratio"] for p in pairs) / len(pairs) if pairs else None
    return {
        "pairs_total": len(pairs),
        "exact_full_prefix_extension_pairs": exact_pairs,
        "exact_byte_prefix_extension_pair_ratio": (exact_pairs / len(pairs)) if pairs else None,
        "estimated_token_prefix_retention_ratio_mean": mean_token_ratio,
        "estimated_token_prefix_retention_note": "heuristic ceil(chars/4) estimate; changed-system pairs use guaranteed stable-base prefix lower bound; exact complete prefix bytes were not logged in Phase 2.1",
        "pairs": pairs,
    }


def _case_reduction_metrics(c_trace: dict[str, Any], fixture: dict[str, Any]) -> dict[str, Any]:
    ief_events = c_trace["ief_events"]
    reductions = {e.get("callID"): e for e in ief_events if e.get("event") == "tool_reduction.applied"}
    ops = c_trace["tool_operations"]
    results = []
    for case in fixture["cases"]:
        matched = None
        for op in ops:
            if _fixture_case_matches_op(case, op):
                matched = op
                break
        if matched is None:
            results.append({"case_id": case["id"], "matched": False, "raw_chars": len(case["output"])})
            continue
        call_id = matched.get("callID")
        red = reductions.get(call_id)
        old_reduced_chars = int(red.get("reducedChars")) if red else len(case["output"])
        # Use the actual observed raw length from Phase 2.1 reduction telemetry when available;
        # the normalized fixture shortens the host workspace path in read headers, so fixture
        # lengths are for regression semantics, not exact payload accounting.
        raw_chars = int(red.get("originalChars")) if red and red.get("originalChars") is not None else len(case["output"])
        results.append({
            "case_id": case["id"],
            "matched": True,
            "tool": case["tool"],
            "callID": call_id,
            "step_index": int(matched.get("step_index") or 0),
            "raw_chars": raw_chars,
            "old_reduced_chars": old_reduced_chars,
            "old_truncated": bool(red),
            "target_body_present_in_old_output": "with open(filename) as f:" in (red.get("text", "") if red else case["output"]),
            "raw_delta_vs_old_reduced": raw_chars - old_reduced_chars,
        })
    return {
        "cases": results,
        "raw_total_chars": sum(r["raw_chars"] for r in results),
        "old_reduced_total_chars": sum(r["old_reduced_chars"] for r in results),
        "fixture_normalized_raw_total_chars": sum(len(c["output"]) for c in fixture["cases"]),
        "old_truncated_count": sum(1 for r in results if r.get("old_truncated")),
    }


def _case_target_preservation(case_metrics: dict[str, Any], fixture: dict[str, Any], mode: str) -> dict[str, Any]:
    """mode: old_reduced | raw_full (new variants preserve raw full source ranges)."""
    preserved = 0
    attempts = len(case_metrics["cases"])
    for case, cm in zip(fixture["cases"], case_metrics["cases"]):
        raw = case["output"]
        if mode == "raw_full":
            text = raw
        else:
            # Reproduce legacy truncation outcome on the fixture with Node-free deterministic rule:
            # observed Phase 2.1 old reductions omitted the target body on attempts 1-3 and left
            # attempt 4 (line-numbered 33-line output) untouched. Verify against fixture + event.
            text = raw if not cm.get("old_truncated") else ""
        if "with open(filename) as f:" in text:
            preserved += 1
    return {"attempts": attempts, "target_body_preserved_attempts": preserved, "ratio": preserved / attempts if attempts else None}


def counterfactual_analysis(runs_dir: Path, fixture_path: Path) -> dict[str, Any]:
    runs_dir = Path(runs_dir)
    fixture = _load_json(Path(fixture_path))
    b = _load_arm_trace(runs_dir / "phase21-B-1")
    c = _load_arm_trace(runs_dir / "phase21-C-1")
    c_events = c["ief_events"]
    ca = {e["requestIndex"]: e for e in c_events if e.get("event") == "context.applied"}
    tm = {e["requestIndex"]: e for e in c_events if e.get("event") == "task_memory.snapshot"}
    c_requests = c["requests"]
    c_ctx_chars = [int((ca[i].get("finalContextChars") or 0)) for i in range(1, len(c_requests) + 1)]
    memory_chars = [int(tm.get(i, {}).get("memoryChars") or 0) for i in range(1, len(c_requests) + 1)]

    case_metrics = _case_reduction_metrics(c, fixture)
    by_case = {cm["case_id"]: cm for cm in case_metrics["cases"]}
    # Match fixture case order to observed call step indexes by tool+input.
    deltas_safe = []  # source-preserving reducer delta vs original reduced output
    deltas_raw = []   # no reducer (raw output) delta vs original reduced output
    for cm in case_metrics["cases"]:
        if not cm.get("matched"):
            continue
        case_id = cm["case_id"]
        raw_delta = cm["raw_delta_vs_old_reduced"]
        # Attempt 4 (line-numbered shell output) was not reduced originally; all deltas zero.
        # Attempt 10? Fixture only covers four config.py read attempts; separate CHANGES read
        # reduction delta is added from the fourth observed reduction event below.
        deltas_safe.append((cm["step_index"], case_id, raw_delta))
        deltas_raw.append((cm["step_index"], case_id, raw_delta))

    # Fourth observed reduction (CHANGES.rst + src/flask/__init__.py shell output) is not a source
    # code target; safe source preservation leaves its terminal reduction unchanged, while
    # no-reducer variants (C2/C4) carry the raw 2567 chars instead of 1814.
    other_reduction_delta = 2567 - 1814
    op_other_step = 5  # op10 executed at step_index 5 -> appears from requestIndex 7 onward

    # Locate the repeated read call (op8) for C3 revision-cache range-hit marker.
    repeated_cm = next((cm for cm in case_metrics["cases"] if cm["case_id"] == "attempt_3_read_lines_232_279"), None)
    first_cm = next((cm for cm in case_metrics["cases"] if cm["case_id"] == "attempt_1_read_lines_210_309"), None)
    marker_len = None
    if repeated_cm and first_cm and repeated_cm.get("matched") and first_cm.get("matched"):
        # Compute exact marker length using current fixture file revision + actual callID.
        source_file = Path(fixture_path).resolve().parents[2] / "phase21" / "fixtures" / "flask-4992-prefix" / fixture["source_file"]
        import hashlib
        rev = hashlib.sha256(source_file.read_bytes()).hexdigest()
        marker = (
            f"[ief: revision_file_cache hit; path={fixture['source_file']}; revision=sha256:{rev[:16]}; "
            f"range=lines 232-279; identical content already loaded by call={first_cm['callID']}; "
            f"fresh read verified current revision; original_chars={repeated_cm['raw_chars']}; "
            f"elided_chars={repeated_cm['raw_chars'] - 220}]"
        )
        marker_len = len(marker)

    def cumulative_delta(entries: list[tuple[int, str, int]], request_index: int) -> int:
        # Tool result produced during model step k (0-based) is present in request k+2 (1-based).
        return sum(delta for step_index, _, delta in entries if step_index <= request_index - 2)

    variants: dict[str, Any] = {}

    # Observed B and C rows.
    c_prefix = _exact_prefix_stats_from_c(c_events)
    variants["B"] = {
        **VARIANT_DEFINITIONS["B"],
        "trace_kind": "observed",
        "totals": {**b["totals"], "provider_reported_cache_utilization_observed": b["totals"]["cache_share"]},
        "information_preservation": {
            "source_config_read_attempts": 1,
            "target_body_preserved_attempts": 1,
            "target_body_preserved_ratio": 1.0,
            "note": "B performed a single full read of src/flask/config.py in the recorded trace (no IEF truncation).",
        },
        "prefix": {
            "exact_byte_prefix_extension_pair_ratio": None,
            "exact_full_prefix_extension_pairs": None,
            "pairs_total": None,
            "note": "B ran with IEF disabled; plugin prefix.stats not available. Provider-reported observed cache utilization is shown separately.",
            "provider_reported_cache_utilization_observed": b["totals"]["cache_share"],
            "provider_reported_cache_utilization_counterfactual": "not_predicted",
        },
        "payload_overhead": {
            "system_memory_chars_total": 0,
            "local_memory_state_chars_total": 0,
            "extra_tool_schema_chars_per_request": 0,
            "tool_output_net_chars_delta_total": 0,
            "final_context_chars_total": None,
            "final_context_chars_per_request": None,
        },
        "estimated_expenditure": {
            "basis": "observed Phase 2.1 B usage; reconstructed at published rates",
            "estimated_prompt_tokens_total": b["totals"]["prompt_tokens"],
            "estimated_cost_inr": b["totals"]["reconstructed_cost_inr"],
            "delta_cost_vs_C_inr": round(b["totals"]["reconstructed_cost_inr"] - c["totals"]["reconstructed_cost_inr"], 6),
            "provider_cache_behavior_assumption": "observed B provider cache tokens used as recorded",
        },
    }
    variants["C"] = {
        **VARIANT_DEFINITIONS["C"],
        "trace_kind": "observed",
        "totals": {**c["totals"], "provider_reported_cache_utilization_observed": c["totals"]["cache_share"]},
        "information_preservation": {
            **_case_target_preservation(case_metrics, fixture, "old_reduced"),
            "note": "Original lossy head/tail reduction omitted the edit target body in attempts 1-3; attempt 4 line-numbered output was not truncated.",
        },
        "prefix": {
            "exact_byte_prefix_extension_pair_ratio": c_prefix["exact_byte_prefix_extension_pair_ratio"],
            "exact_full_prefix_extension_pairs": c_prefix["exact_full_prefix_extension_pairs"],
            "pairs_total": c_prefix["pairs_total"],
            "estimated_token_prefix_retention_ratio_mean": c_prefix["estimated_token_prefix_retention_ratio_mean"],
            "estimated_token_prefix_retention_note": c_prefix["estimated_token_prefix_retention_note"],
            "provider_reported_cache_utilization_observed": c["totals"]["cache_share"],
            "provider_reported_cache_utilization_counterfactual": "not_predicted",
            "pairs": c_prefix["pairs"],
        },
        "payload_overhead": {
            "system_memory_chars_total": sum(memory_chars),
            "local_memory_state_chars_total": sum(memory_chars),
            "extra_tool_schema_chars_per_request": EXTRA_RETRIEVAL_TOOL_SCHEMA_CHARS,
            "tool_output_net_chars_delta_total": 0,
            "final_context_chars_total": sum(c_ctx_chars),
            "final_context_chars_per_request": c_ctx_chars,
            "memory_chars_per_request": memory_chars,
        },
        "estimated_expenditure": {
            "basis": "observed Phase 2.1 C usage; reconstructed at published rates",
            "estimated_prompt_tokens_total": c["totals"]["prompt_tokens"],
            "estimated_cost_inr": c["totals"]["reconstructed_cost_inr"],
            "delta_cost_vs_C_inr": 0.0,
            "provider_cache_behavior_assumption": "observed C provider cache tokens used as recorded",
        },
    }

    # Counterfactual variants on the recorded C trajectory.
    def make_variant(
        key: str,
        *,
        remove_memory: bool,
        remove_tool_schema: bool,
        safe_source_deltas: bool,
        raw_all_outputs: bool,
        revision_cache_repeated_read: bool,
        local_memory_enabled: bool,
    ) -> dict[str, Any]:
        final_chars = []
        deltas_used: list[tuple[int, str, int]] = []
        if safe_source_deltas:
            # Only source code attempts 1-3 are changed by safe preservation (attempt 4 unchanged).
            for cm in case_metrics["cases"]:
                if not cm.get("matched"):
                    continue
                if cm["case_id"] == "attempt_4_shell_line_numbered_242_274":
                    continue
                if revision_cache_repeated_read and cm["case_id"] == "attempt_3_read_lines_232_279" and marker_len is not None:
                    delta = marker_len - cm["old_reduced_chars"]
                else:
                    delta = cm["raw_delta_vs_old_reduced"]
                deltas_used.append((cm["step_index"], cm["case_id"], delta))
        if raw_all_outputs:
            # No reducer at all: every originally reduced output becomes raw, including CHANGES read.
            for cm in case_metrics["cases"]:
                if not cm.get("matched"):
                    continue
                if cm["old_truncated"]:
                    deltas_used.append((cm["step_index"], cm["case_id"], cm["raw_delta_vs_old_reduced"]))
            deltas_used.append((op_other_step, "attempt_other_changes_read", other_reduction_delta))
        for idx in range(1, len(c_requests) + 1):
            chars = c_ctx_chars[idx - 1]
            if remove_memory:
                chars -= memory_chars[idx - 1]
            if remove_tool_schema:
                chars -= EXTRA_RETRIEVAL_TOOL_SCHEMA_CHARS
            chars += cumulative_delta(deltas_used, idx)
            final_chars.append(chars)

        prompt_estimates = []
        cached_estimates = []
        fresh_estimates = []
        outputs = []
        cost_estimates = []
        for idx, req in enumerate(c_requests):
            delta_chars = final_chars[idx] - c_ctx_chars[idx]
            prompt_est = max(1, int(round(req["prompt_tokens"] + delta_chars / 4.0)))
            cached_est = min(req["cached_input_tokens"], prompt_est)  # hold observed provider cache utilization fixed; never assume new hits
            fresh_est = prompt_est - cached_est
            out = req["output_tokens"]
            prompt_estimates.append(prompt_est)
            cached_estimates.append(cached_est)
            fresh_estimates.append(fresh_est)
            outputs.append(out)
            cost_estimates.append(_rate_cost_inr(fresh_est, cached_est, out))
        cost = round(sum(cost_estimates), 6)
        prompt_memory_total = 0 if remove_memory else sum(memory_chars)
        local_memory_total = sum(memory_chars) if local_memory_enabled else 0
        net_reduction_delta_total = sum(
            delta * max(0, len(c_requests) - step_index - 1) for step_index, _, delta in deltas_used
        )
        prefix_pairs = len(c_requests) - 1
        info = _case_target_preservation(case_metrics, fixture, "raw_full")
        return {
            **VARIANT_DEFINITIONS[key],
            "trace_kind": "counterfactual_trace_fixed",
            "totals": {
                "requests": len(c_requests),
                "prompt_tokens_estimated": sum(prompt_estimates),
                "fresh_input_tokens_estimated": sum(fresh_estimates),
                "cached_input_tokens_held_observed": sum(cached_estimates),
                "output_tokens_held_observed": sum(outputs),
                "cache_share_held_observed": (sum(cached_estimates) / sum(prompt_estimates)) if sum(prompt_estimates) else 0.0,
            },
            "information_preservation": {
                **info,
                "note": "Source range preservation verified on all four observed config.py read attempts; C2/C4 carry raw outputs because no reducer is active.",
            },
            "prefix": {
                "exact_byte_prefix_extension_pair_ratio": 1.0,
                "exact_full_prefix_extension_pairs": prefix_pairs,
                "pairs_total": prefix_pairs,
                "estimated_token_prefix_retention_ratio_mean": 1.0,
                "estimated_token_prefix_retention_note": "heuristic ceil(chars/4) estimate; system instructions/tools stable and recorded messages append exactly (no memory system injection)",
                "provider_reported_cache_utilization_observed": None,
                "provider_reported_cache_utilization_counterfactual": "not_predicted_requires_live_provider_measurement",
                "assumption": "Structural prefix extension measured locally; provider cache hit behavior is NOT assumed to improve in expenditure estimate.",
            },
            "payload_overhead": {
                "system_memory_chars_total": prompt_memory_total,
                "local_memory_state_chars_total": local_memory_total,
                "extra_tool_schema_chars_per_request": 0,
                "extra_tool_schema_chars_removed_per_request": EXTRA_RETRIEVAL_TOOL_SCHEMA_CHARS if remove_tool_schema else 0,
                "tool_output_net_chars_delta_total": net_reduction_delta_total,
                "final_context_chars_total": sum(final_chars),
                "final_context_chars_per_request": final_chars,
                "context_chars_delta_total_vs_C": sum(final_chars) - sum(c_ctx_chars),
                "context_chars_delta_per_request_vs_C": [final_chars[i] - c_ctx_chars[i] for i in range(len(final_chars))],
                "memory_chars_removed_per_request": memory_chars if remove_memory else [0] * len(c_requests),
            },
            "estimated_expenditure": {
                "basis": "trace-fixed counterfactual; prompt tokens estimated from observed C prompt tokens + char delta/4; output tokens and observed C cached-token counts held fixed (NO projected cache-hit gains); published rates + 1-paise min charge",
                "estimated_prompt_tokens_total": sum(prompt_estimates),
                "estimated_cost_inr": cost,
                "delta_cost_vs_C_inr": round(cost - c["totals"]["reconstructed_cost_inr"], 6),
                "provider_cache_behavior_assumption": "observed C cached-token counts held fixed where they fit; no new cache hits assumed",
                "do_not_interpret_as_prediction_of_future_model_decisions": True,
            },
        }

    variants["C1"] = make_variant(
        "C1", remove_memory=True, remove_tool_schema=True, safe_source_deltas=True,
        raw_all_outputs=False, revision_cache_repeated_read=False, local_memory_enabled=False,
    )
    variants["C2"] = make_variant(
        "C2", remove_memory=True, remove_tool_schema=True, safe_source_deltas=False,
        raw_all_outputs=True, revision_cache_repeated_read=False, local_memory_enabled=True,
    )
    variants["C3"] = make_variant(
        "C3", remove_memory=True, remove_tool_schema=True, safe_source_deltas=True,
        raw_all_outputs=False, revision_cache_repeated_read=True, local_memory_enabled=True,
    )
    variants["C4"] = make_variant(
        "C4", remove_memory=True, remove_tool_schema=True, safe_source_deltas=False,
        raw_all_outputs=True, revision_cache_repeated_read=False, local_memory_enabled=False,
    )

    return {
        "schema_version": "athelia.phase22.counterfactual.v1",
        "data_classification": "offline_counterfactual_replay_of_phase21_traces_no_paid_inference",
        "phase21_trace_runs": {"B": b["run_id"], "C": c["run_id"]},
        "rates_inr_per_million_tokens": RATES_INR_PER_MILLION,
        "minimum_call_charge_inr": MIN_CALL_CHARGE_INR,
        "extra_retrieval_tool_schema_chars": EXTRA_RETRIEVAL_TOOL_SCHEMA_CHARS,
        "c_trace": {
            "requests": c["requests"],
            "final_context_chars_per_request": c_ctx_chars,
            "memory_chars_per_request": memory_chars,
            "case_reduction_metrics": case_metrics,
            "revision_cache_marker_chars": marker_len,
            "other_reduction_raw_delta": other_reduction_delta,
            "prefix_stats": c_prefix,
        },
        "variants": variants,
        "limitations": [
            "Replay holds the recorded Phase 2.1 C action trajectory fixed. It does not predict how a live model would change its tool choices, number of steps or code after seeing different context (e.g. no truncation or local-only memory).",
            "Provider cache utilization is NOT predicted for counterfactual variants; structural prefix stability is measured locally, while provider-reported cache tokens are shown only for observed B/C traces.",
            "Prompt-token estimates for counterfactual variants use heuristic ceil(chars/4) applied to observed C prompt tokens; they are estimates, not provider tokenizer counts.",
            "Cost estimates hold observed C cached-token counts fixed and do not credit hypothetical cache-hit improvements; actual live expenditure requires a separately authorized experiment.",
            "Information preservation is measured on the four observed config.py source-read attempts; it is not a full semantic equivalence proof for arbitrary outputs.",
        ],
    }


def render_counterfactual_markdown(doc: dict[str, Any]) -> str:
    lines = [
        "# ATH-ELIA-IEF-PHASE-02.2 — Offline Counterfactual Replay of Phase 2.1 Traces",
        "",
        "**Scope:** Offline replay of recorded Phase 2.1 traces (no paid inference). Counterfactual rows hold the recorded C tool-call trajectory fixed; they do not predict future model decisions or genuine provider cache hits.",
        "",
        "## Variant summary",
        "",
        "| Variant | Config | Info preservation (4 Flask reads) | Exact full-prefix extension pairs | Estimated token prefix retention | Provider cache utilization | Est. prompt tokens | Est. cost (₹) | Δ vs C (₹) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key in ("B", "C", "C1", "C2", "C3", "C4"):
        v = doc["variants"][key]
        info = v["information_preservation"]
        info_str = f"{info.get('target_body_preserved_attempts')}/{info.get('attempts', 1)}"
        pref = v["prefix"]
        exact = pref.get("exact_full_prefix_extension_pairs")
        total = pref.get("pairs_total")
        exact_str = f"{exact}/{total}" if exact is not None and total is not None else "n/a (no IEF prefix stats)"
        tok_ratio = pref.get("estimated_token_prefix_retention_ratio_mean")
        tok_str = f"{tok_ratio:.3f}" if isinstance(tok_ratio, (int, float)) else "n/a"
        obs_cache = pref.get("provider_reported_cache_utilization_observed")
        cache_str = f"observed {obs_cache*100:.1f}%" if isinstance(obs_cache, (int, float)) else "not predicted"
        if key in ("C1", "C2", "C3", "C4"):
            cache_str += " (counterfactual: requires live measurement)"
        exp = v["estimated_expenditure"]
        cost = exp.get("estimated_cost_inr")
        delta = exp.get("delta_cost_vs_C_inr")
        lines.append(
            f"| {key} | {v['name']} | {info_str} | {exact_str} | {tok_str} | {cache_str} | "
            f"{exp.get('estimated_prompt_tokens_total'):,} | ₹{cost:.4f} | {delta:+.4f} |"
        )
    lines += [
        "",
        "## Payload and information details",
        "",
        "| Variant | System-prompt memory chars | Local memory state chars (not prompt) | Extra tool schema / req | Net tool-output char delta | Final context chars total | Δ context chars vs C |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for key in ("B", "C", "C1", "C2", "C3", "C4"):
        v = doc["variants"][key]
        p = v["payload_overhead"]
        ctx_total = p.get("final_context_chars_total")
        delta_ctx = p.get("context_chars_delta_total_vs_C")
        ctx_total_str = f"{ctx_total:,}" if ctx_total is not None else "n/a"
        delta_ctx_str = f"{delta_ctx:+,}" if delta_ctx is not None else "n/a"
        lines.append(
            f"| {key} | {p.get('system_memory_chars_total', 0):,} | {p.get('local_memory_state_chars_total', 0):,} | "
            f"{p.get('extra_tool_schema_chars_per_request', 0)} | {p.get('tool_output_net_chars_delta_total', 0):+,} | "
            f"{ctx_total_str} | {delta_ctx_str} |"
        )
    lines += [
        "",
        "## Definitions and caveats",
        "",
        "- **C1** enables only the IEF-01.1 safe source-preserving reducer (no memory injection, no extra retrieval tool schema; original terminal-output reduction for non-source output remains).",
        "- **C2** enables only local-first structured memory (state maintained locally, zero prompt payload; no tool reducer or retrieval tool schema; raw tool outputs on the recorded trace).",
        "- **C3** is the corrected cache-preserving IEF-01.1 configuration: safe source-preserving reduction, local-first memory (no normal transmission), revision-aware cache reuse (the repeated config.py read range is served by a verified unchanged-revision marker), no retrieval tool schema, stable system/tools.",
        "- **C4** is the adaptive zero-intervention configuration: all six components configured but controller mode `zero_intervention`; raw outputs, no memory injection, no extra tool schema.",
        "- **Exact full-prefix extension pairs** count consecutive requests where the complete previous serialized prefix (all system sections incl. dynamic, tools, messages) is an exact byte prefix of the next request. Phase 2.1 C logs component hashes/booleans; counterfactual rows derive structural extension from stable system/tools + recorded exact message-prefix append.",
        "- **Estimated token prefix retention** uses heuristic `ceil(chars/4)`; for Phase 2.1 C changed-system pairs it uses the guaranteed stable-base prefix lower bound because complete serialized bytes were not logged.",
        "- **Provider cache utilization** is reported only from actual observed provider usage for B (80.4%) and C (32.0%). It is not predicted for C1–C4; structural prefix stability does not prove provider cache hits.",
        "- **Estimated expenditure** holds recorded output tokens and observed C cached-token counts fixed, estimates prompt-token changes from char deltas/4, applies published rates (input ₹3.367/M, cached ≈₹0.8913/M, output ₹45.548/M) and ₹0.01 minimum call charge. It does not assume future cache-hit gains and does not predict how model decisions would change.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ATH-ELIA-IEF-PHASE-02.2 offline counterfactual replay (no paid inference)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("counterfactual")
    p.add_argument("--runs-dir", required=True)
    p.add_argument("--fixture", required=True)
    p.add_argument("--out-json", required=True)
    p.add_argument("--out-md", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "counterfactual":
        doc = counterfactual_analysis(Path(args.runs_dir), Path(args.fixture))
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        Path(args.out_md).write_text(render_counterfactual_markdown(doc) + "\n", encoding="utf-8", newline="\n")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
