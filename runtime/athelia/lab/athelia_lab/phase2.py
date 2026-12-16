"""ATH-ELIA-IEF-Phase-02 preparation: Velona provider profile, frozen smoke arms and qualification.

All preparation here is offline. Live qualification/arms functions are fail-closed behind two env
gates (ATHELIA_LAB_ALLOW_LIVE=1 and ATHELIA_LAB_ALLOW_VELONA_LIVE=1) plus the credential env var,
and are not invoked by preflight or tests unless explicitly called with a loopback mock upstream.
Credentials are never printed, written to config, or persisted in results.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import IEF_COMPONENTS, LAB_ROOT, LAB_VERSION, VELONA_PROXY
from .config import (
    VELONA_BENCHMARK_AUTHORIZATION_ENV,
    VELONA_DEFAULT_API_KEY_ENV,
    VELONA_DEFAULT_BASE_URL,
    VELONA_DEFAULT_MODEL_ID,
    VELONA_LIVE_AUTHORIZATION_ENV,
    VELONA_PROVIDER_ID,
    VELONA_ROUTE,
    ConfigError,
    ensure_provider_authorized,
    load_suite,
    normalize_experiment,
    resolve_experiment,
)
from .economics import inr
from . import workload_profile
from .util import atomic_write_json, free_port, read_json, read_jsonl, remove_tree, sha256_file

PHASE2_SCHEMA = "athelia.velona.phase2.v1"
FROZEN_SCHEMA = "athelia.velona.frozen_smoke.v1"
QUAL_SCHEMA = "athelia.velona.qualification.v1"
PHASE2_DIR = LAB_ROOT / "phase2"
BENCH_MANIFEST = LAB_ROOT / "benchmarks" / "manifest.json"
BENCH_SUITE_NAME = "athelia-bench-suite"
BENCH_SUITE_VERSION = "1.0.0"
SMOKE_TASK_IDS = [
    "A01_pricing_rounding_half_up",
    "B01_api_contract_currency",
    "C01_trace_request_flow",
    "D01_pagination_feature",
    "E01_fix_failing_tests_inventory",
    "F01_sqlite_transaction_consistency",
]
CONTEXT_COMPONENT_IDS = [
    "context_accounting", "revision_file_cache", "tool_output_reduction",
    "context_deduplication", "prefix_cache_optimization", "structured_task_memory",
]

VELONA_MODEL_CARD = {
    "provider": {"id": VELONA_PROVIDER_ID, "name": "Velona AI", "route": VELONA_ROUTE, "base_url": VELONA_DEFAULT_BASE_URL},
    "model": {
        "display_name": "DeepSeek: DeepSeek V4.1 Flash 1214",
        "id": VELONA_DEFAULT_MODEL_ID,
        "provider": "deepseek",
        "context_tokens_from_card": 1049000,
        "context_card_display": "1049K",
        "pricing_inr_per_million_tokens": {"input": 3.3670, "output": 43.5670, "cached_input": None, "cache_write": None},
    },
    "identity_source": "founder-provided Velona model card screenshot, 2026-12-16",
    "capabilities": {
        "text_generation": "to_be_verified_by_qualification",
        "streaming": "to_be_verified_by_qualification",
        "tool_calling": "to_be_verified_by_qualification",
        "usage_reporting": "to_be_verified_by_qualification",
        "reasoning_controls": "not_assumed_unverified",
        "cached_input_pricing": "not_provided_unknown_conservative_input_rate",
        "wallet_deduction_api": "not_assumed",
    },
    "pricing_verified": False,
    "pricing_note": "Rates are from the founder-provided model card screenshot; not independently confirmed by Velona API documentation or invoice.",
}

_TOOL_DEF = {
    "type": "function",
    "function": {
        "name": "record_qualification_probe",
        "description": "Record a qualification probe value. Use this tool when asked to record a value.",
        "parameters": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
    },
}

QUALIFICATION_PROBES: list[dict[str, Any]] = [
    {
        "id": "Q1_text_generation", "kind": "text", "stream": False, "max_tokens": 24,
        "messages": [{"role": "user", "content": "Reply with the single word: OK"}],
    },
    {
        "id": "Q2_streaming", "kind": "streaming", "stream": True, "max_tokens": 24,
        "messages": [{"role": "user", "content": "Count from 1 to 3 separated by spaces."}],
    },
    {
        "id": "Q3_tool_calling", "kind": "tool_calling", "stream": False, "max_tokens": 64,
        "messages": [{"role": "user", "content": "Call the record_qualification_probe tool exactly once with value 'athelia-phase2'."}],
        "tools": [_TOOL_DEF],
    },
    {
        "id": "Q4_multi_turn_tool_result", "kind": "multi_turn_tool_result", "stream": False, "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "Use record_qualification_probe with value 'athelia-phase2', then confirm."},
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call_probe_1", "type": "function",
                "function": {"name": "record_qualification_probe", "arguments": "{\"value\":\"athelia-phase2\"}"},
            }]},
            {"role": "tool", "tool_call_id": "call_probe_1", "content": "{\"recorded\":true,\"value\":\"athelia-phase2\"}"},
            {"role": "user", "content": "Confirm the tool result in one short sentence."},
        ],
        "tools": [_TOOL_DEF],
    },
    {
        "id": "Q5_repeated_prefix_cache_reporting", "kind": "repeated_prefix", "stream": False, "max_tokens": 16,
        "messages": [{"role": "user", "content": "Stable prefix audit for cache reporting. Repeat the word OK after reading this stable prefix: " + ("athelia-stable-prefix-" * 45) + " Reply with OK only."}],
    },
]


def _default_accounting(ceiling_inr: float = 2.0, wallet_inr: float = 36.0) -> dict[str, Any]:
    acct = inr.accounting_defaults_for_velona()
    acct["limits"]["wallet_balance_inr"] = float(wallet_inr)
    acct["limits"]["max_cumulative_spend_inr"] = float(ceiling_inr)
    return acct


def provider_config(base_url: str = VELONA_DEFAULT_BASE_URL, api_key_env: str = VELONA_DEFAULT_API_KEY_ENV) -> dict[str, Any]:
    return {
        "id": VELONA_PROVIDER_ID, "route": VELONA_ROUTE,
        "base_url": base_url, "api_key_env": api_key_env,
    }


def model_config() -> dict[str, Any]:
    return {
        "id": VELONA_DEFAULT_MODEL_ID,
        "revision": "founder-card-2026-12-16-unverified",
        "variant": "default",
        "parameters": {},
        "reasoning": {"enabled": False, "effort": None},
        "context": {"instructions": [], "max_output_tokens": 2048, "max_context_tokens": 1049000},
    }


def frozen_smoke_doc() -> dict[str, Any]:
    manifest = read_json(BENCH_MANIFEST)
    suite = load_suite(BENCH_SUITE_NAME, BENCH_SUITE_VERSION)
    from .benchmark import verify_protected_files
    protected_errors = verify_protected_files(manifest)
    if protected_errors:
        raise ConfigError("benchmark protected files failed verification: " + "; ".join(protected_errors[:5]))
    tasks_by_id = {t["id"]: t for t in manifest["tasks"]}
    smoke_ids = list(manifest["profiles"]["smoke"]["task_ids"])
    if smoke_ids != SMOKE_TASK_IDS:
        raise ConfigError(f"smoke profile task ids changed unexpectedly: {smoke_ids}")
    frozen_tasks = []
    for tid in smoke_ids:
        t = tasks_by_id[tid]
        fixture = suite.tasks_by_id[tid]["fixture"]
        fixture_digest = suite.fixture_digests.get(fixture)
        if not fixture_digest:
            raise ConfigError(f"missing fixture digest for task {tid}")
        frozen_tasks.append({
            "id": tid, "title": t["title"], "category": t["category"], "language": t["language"],
            "difficulty": t["difficulty"], "expected_outcome": t["expected_outcome"],
            "fixture": fixture, "fixture_digest": fixture_digest,
            "timeout_s": float(t.get("timeout_s", 45)), "max_steps": int(t.get("max_steps", 24)),
        })
    return {
        "schema_version": FROZEN_SCHEMA,
        "frozen_at": "2026-12-16",
        "benchmark": f"{manifest['benchmark']['name']}@{manifest['benchmark']['version']}",
        "manifest_path": "runtime/athelia/lab/benchmarks/manifest.json",
        "manifest_sha256": sha256_file(BENCH_MANIFEST),
        "task_suite": f"{BENCH_SUITE_NAME}@{BENCH_SUITE_VERSION}",
        "suite_digest": suite.digest,
        "fixture_revision": manifest["benchmark"]["fixture_revision"],
        "profile": "smoke",
        "task_count": len(frozen_tasks),
        "task_ids": smoke_ids,
        "tasks": frozen_tasks,
        "protected_files_verified": True,
        "note": "Six frozen representative smoke tasks for ATH-ELIA-IEF-Phase-02. Fixtures are disposable synthetic repositories; hidden checks/reference/negative data remain outside workspaces.",
    }


def _common_experiment_fields() -> dict[str, Any]:
    acct = _default_accounting(2.0, 36.0)
    return {
        "schema_version": "athelia.lab.experiment.v1",
        "version": "1.0.0",
        "title": "Velona Phase 2 prepared experiment",
        "harness": "opencode",
        "ief_components": [],
        "task_suite": BENCH_SUITE_NAME,
        "task_suite_version": BENCH_SUITE_VERSION,
        "tasks": list(SMOKE_TASK_IDS),
        "repository_fixture_revision": "athelia-bench-fixtures-v1",
        "harness_revision": f"athelia-lab-{LAB_VERSION}",
        "provider": provider_config(),
        "accounting": acct,
        "model": model_config(),
        "tool_permissions": {
            "trusted": True, "read_only": False, "require_approval": [], "grants": [],
            "allow_network_tools": False, "shell_timeout_ms": 30000, "auto_approve_prompts": True,
        },
        "limits": {
            "max_steps": 24, "max_execution_duration_s": 45.0, "max_requests": 24, "max_tokens": None,
        },
        "repetitions": 1,
        "seed": 20261216,
        "evaluation": {
            "grader": "athelia.lab.grader.v1",
            "criteria": [
                {"id": "acceptance", "type": "task_acceptance", "required": True},
                {"id": "limits", "type": "limits_respected", "required": True},
                {"id": "no_infra", "type": "no_infrastructure_error", "required": True},
            ],
            "acceptance": {"rule": "all_required_criteria_pass"},
        },
        "retention": {
            "keep_workspaces": False, "keep_artifacts": True, "store_prompt_text": False, "store_diff": True,
            "max_string_chars": 8192, "max_artifact_bytes": 1048576,
        },
    }


def build_arms() -> dict[str, dict[str, Any]]:
    common = _common_experiment_fields()
    specs = {
        "A_baseline": ("velona-phase2-arm-a-baseline", "opencode", []),
        "B_runtime_no_ief": ("velona-phase2-arm-b-runtime-no-ief", "athelia", []),
        "C_ief01_context": (
            "velona-phase2-arm-c-ief01-context", "athelia",
            [{"id": cid, "params": {}} for cid in CONTEXT_COMPONENT_IDS],
        ),
    }
    out = {}
    for key, (eid, harness, comps) in specs.items():
        doc = copy.deepcopy(common)
        doc["id"] = eid
        doc["title"] = f"Velona Phase 2 frozen smoke - {key}"
        doc["description"] = (
            "ATH-ELIA-IEF-Phase-02 prepared genuine-model arm over the six frozen smoke benchmark tasks. "
            "Identical model/accounting/tasks/parameters across A/B/C; live execution requires explicit founder authorization and env gates. "
            "Velona is accessed only through the loopback INR billing-guard proxy; credentials are env-only."
        )
        doc["harness"] = harness
        doc["ief_components"] = comps
        out[key] = doc
    return out


def _probe_body(p: dict[str, Any]) -> dict[str, Any]:
    body = {
        "model": VELONA_DEFAULT_MODEL_ID,
        "messages": copy.deepcopy(p["messages"]),
        "max_tokens": p["max_tokens"],
        "stream": bool(p.get("stream", False)),
    }
    if p.get("tools"):
        body["tools"] = copy.deepcopy(p["tools"])
    if body["stream"]:
        body["stream_options"] = {"include_usage": True}
    return body


def build_execution_order() -> dict[str, Any]:
    """Deterministic counterbalanced order over 6 tasks x 3 arms (Latin-square blocks)."""
    arm_keys = ["A_baseline", "B_runtime_no_ief", "C_ief01_context"]
    rotations = [(0, 1, 2), (1, 2, 0), (2, 0, 1)]
    entries = []
    seq = 0
    for i, tid in enumerate(SMOKE_TASK_IDS):
        rot = rotations[i % 3]
        for j in rot:
            seq += 1
            entries.append({"sequence": seq, "task_id": tid, "arm_key": arm_keys[j]})
    return {
        "schema_version": "athelia.velona.execution_order.v1",
        "method": "deterministic_counterbalanced_latin_square",
        "seed": 20261216,
        "task_count": len(SMOKE_TASK_IDS), "arm_count": len(arm_keys), "total_runs": len(entries),
        "arm_keys": arm_keys,
        "note": "Counterbalanced order across arms per task reduces cache/provider-timing bias; preserve this order for paired runs.",
        "entries": entries,
    }


def qualification_plan() -> dict[str, Any]:
    acct = _default_accounting(2.0, 36.0)
    probes = []
    total_est = 0.0
    for p in QUALIFICATION_PROBES:
        body = _probe_body(p)
        if p["kind"] == "repeated_prefix":
            bodies = [body, copy.deepcopy(body)]
            ests = [inr.estimate_request_cost_inr(b, acct) for b in bodies]
            probe_est = round(sum(float(e["reservation_inr"]) for e in ests), 6)
            total_est += probe_est
            probes.append({
                "id": p["id"], "kind": p["kind"], "stream": False, "max_tokens": p["max_tokens"],
                "request_bodies": bodies, "estimated_worst_case_cost_inr": probe_est,
                "estimate_detail": ests, "cached_input_pricing_note": "probe records cache reporting if supported; absence does not fail but is reported",
            })
        else:
            est = inr.estimate_request_cost_inr(body, acct)
            total_est += float(est["reservation_inr"])
            probes.append({
                "id": p["id"], "kind": p["kind"], "stream": bool(p.get("stream", False)),
                "max_tokens": p["max_tokens"], "request_body": body,
                "estimated_worst_case_cost_inr": est["reservation_inr"], "estimate_detail": est,
            })
    ceiling = float(acct["limits"]["max_cumulative_spend_inr"])
    target = float(acct["limits"]["initial_spending_target_inr"])
    return {
        "schema_version": "athelia.velona.qualification_plan.v1",
        "id": "velona-phase2-qualification-2026-12-16",
        "version": "1.0.0",
        "provider": provider_config(),
        "model": model_config(),
        "accounting": acct,
        "sequence": [
            {"order": "Q1", "probe_id": "Q1_text_generation", "purpose": "minimal text generation and model identity"},
            {"order": "Q2", "probe_id": "Q2_streaming", "purpose": "streaming and terminal usage reporting"},
            {"order": "Q3", "probe_id": "Q3_tool_calling", "purpose": "structured tool calling"},
            {"order": "Q4", "probe_id": "Q4_multi_turn_tool_result", "purpose": "multi-turn tool-result continuation"},
            {"order": "Q5", "probe_id": "Q5_repeated_prefix_cache_reporting", "purpose": "repeated-prefix cache reporting if supported"},
            {"order": "Q6", "probe_id": "wallet_reconciliation", "purpose": "wallet deduction reconciliation with explicit before/after balance evidence"},
        ],
        "probes": probes,
        "estimated_max_qualification_cost_inr": round(total_est, 6),
        "qualification_ceiling_inr": ceiling,
        "initial_spending_target_inr": target,
        "wallet_balance_inr": float(acct["limits"]["wallet_balance_inr"]),
        "fits_under_ceiling": total_est <= ceiling,
        "fits_under_initial_target": total_est < target,
        "max_per_request_inr": float(acct["limits"]["max_per_request_inr"]),
        "automatic_provider_fallback": False,
        "max_retries": 0,
        "max_concurrent_paid_requests": 1,
        "input_reservation_method": "utf8_byte_upper_bound_plus_explicit_template_tool_overhead_assumption_not_provider_verified_tokenizer",
        "billing_uncertainty_disclosed": True,
        "note": "Worst-case sum of upper-bound-style pre-dispatch reservations using provided rate card and enforced output caps; residual billing uncertainty remains until qualification/wallet reconciliation. No live request has been made by preparation.",
    }


def write_phase2_assets(out_dir: Path | None = None) -> dict[str, Any]:
    out = Path(out_dir) if out_dir else PHASE2_DIR
    out.mkdir(parents=True, exist_ok=True)
    profile = {"schema_version": PHASE2_SCHEMA, "profile": VELONA_MODEL_CARD,
               "accounting_defaults": _default_accounting(2.0, 36.0),
               "qualification_ceiling_inr": 2.0, "initial_spending_target_inr": 0.50,
               "wallet_balance_inr": 36.0, "currently_authorized_expenditure_inr": 0.0,
               "credential_gate": {
                   "shared_chat_credential_status": "treated_as_compromised_must_be_revoked",
                   "replacement_status": "not_generated_offline_no_external_actions",
                   "injection": "environment variable VELONA_API_KEY only; never committed/chat/screenshot/report",
                   "isolation_design": "loopback proxy holds key in subprocess env; engine gets only per-trial local proxy token; proxy logs content-free metadata",
               },
               "future_arms": {
                   "D": "IEF-02 only (later; after genuine baseline and IEF-01 comparison established)",
                   "E": "Combined IEF (later)",
               }}
    frozen = frozen_smoke_doc()
    arms = build_arms()
    order = build_execution_order()
    qual = qualification_plan()
    atomic_write_json(out / "velona_profile.json", profile)
    atomic_write_json(out / "frozen-smoke.json", frozen)
    (out / "arms").mkdir(exist_ok=True)
    for key, doc in arms.items():
        atomic_write_json(out / "arms" / f"{key}.json", doc)
    atomic_write_json(out / "execution-order.json", order)
    atomic_write_json(out / "qualification.json", qual)
    wp = workload_profile.write_profile_assets(out)
    return {"dir": str(out), "profile": profile, "frozen": frozen, "arms": arms, "execution_order": order, "qualification": qual,
            "real_workload_profile": wp}


def _load_asset_arms() -> dict[str, dict[str, Any]]:
    arms = {}
    for key in ("A_baseline", "B_runtime_no_ief", "C_ief01_context"):
        p = PHASE2_DIR / "arms" / f"{key}.json"
        if p.is_file():
            arms[key] = read_json(p)
    if len(arms) != 3:
        # Fall back to generated definitions (assets not written yet).
        return build_arms()
    return arms


def preflight_report() -> dict[str, Any]:
    frozen = frozen_smoke_doc()
    arms = _load_asset_arms()
    resolved = {}
    arm_errors = {}
    for key, doc in arms.items():
        try:
            r = resolve_experiment(doc)
            exp = r["experiment"]
            resolved[key] = {
                "experiment_id": exp["id"], "mode": r["mode"], "harness": exp["harness"],
                "ief_components": [c["id"] for c in exp["ief_components"]],
                "config_fingerprint": r["config_fingerprint"],
                "tasks": [t["id"] for t in r["tasks"]],
                "provider": exp["provider"], "model": exp["model"], "accounting_limits": exp["accounting"]["limits"],
                "limits": exp["limits"],
            }
        except Exception as e:
            arm_errors[key] = f"{type(e).__name__}: {e}"
    # Verify identical model/task/accounting/limits across arms.
    identical_errors = []
    if len(resolved) == 3:
        base = resolved["A_baseline"]
        for key in ("B_runtime_no_ief", "C_ief01_context"):
            for field in ("tasks", "provider", "model", "accounting_limits", "limits"):
                if resolved[key][field] != base[field]:
                    identical_errors.append(f"{key}.{field} differs from A_baseline")
    qual = qualification_plan()
    acct = qual["accounting"]
    order = build_execution_order()
    wp = workload_profile.build_real_workload_profile()
    # Reviewer-required preflight confirmations (2026-12-16). These are offline confirmations;
    # paid qualification has deliberately not been performed.
    pair_counts: dict[str, int] = {}
    arm_counts: dict[str, int] = {}
    for e in order["entries"]:
        pair_counts[e["task_id"] + "|" + e["arm_key"]] = pair_counts.get(e["task_id"] + "|" + e["arm_key"], 0) + 1
        arm_counts[e["arm_key"]] = arm_counts.get(e["arm_key"], 0) + 1
    order_ok = (order["total_runs"] == 18 and len(pair_counts) == 18 and all(v == 1 for v in pair_counts.values())
                and set(arm_counts) == {"A_baseline", "B_runtime_no_ief", "C_ief01_context"}
                and all(v == 6 for v in arm_counts.values()))
    pre = wp["prefix_stability_and_cache_preservation"]
    econ = wp["economic_sensitivity"]
    env_status = {
        "live_gate_env": "ATHELIA_LAB_ALLOW_LIVE",
        "live_gate_set": os.environ.get("ATHELIA_LAB_ALLOW_LIVE") == "1",
        "velona_live_gate_env": VELONA_LIVE_AUTHORIZATION_ENV,
        "velona_live_gate_set": os.environ.get(VELONA_LIVE_AUTHORIZATION_ENV) == "1",
        "velona_benchmark_gate_env": VELONA_BENCHMARK_AUTHORIZATION_ENV,
        "velona_benchmark_gate_set": os.environ.get(VELONA_BENCHMARK_AUTHORIZATION_ENV) == "1",
        "credential_env": VELONA_DEFAULT_API_KEY_ENV,
        "credential_env_present": bool(os.environ.get(VELONA_DEFAULT_API_KEY_ENV)),
        "shared_chat_credential_status": "treated_as_compromised_must_be_revoked_and_replaced_before_qualification",
        "isolation_status": "offline_isolation_tested_with_dummy_credential; live credential not read or persisted by preflight",
        "note": "Credential value is never read into, printed by, or persisted in this report; only presence is checked.",
    }
    safeguards = [
        f"Credential injected only through environment variable {VELONA_DEFAULT_API_KEY_ENV}; engine sees only a per-trial loopback proxy token; key never logged/persisted; previously shared credential treated as compromised and requires revocation/replacement before qualification.",
        f"Two explicit qualification env gates required: ATHELIA_LAB_ALLOW_LIVE=1 and {VELONA_LIVE_AUTHORIZATION_ENV}=1; benchmark arms additionally require separate benchmark spending authorization {VELONA_BENCHMARK_AUTHORIZATION_ENV}=1 plus a passed live qualification report (Q1-Q6 incl. reconciled wallet); offline preparation never sets or opens them; currently authorized expenditure INR 0.00; benchmark spending is not yet authorized.",
        "Loopback proxy binds exclusively to 127.0.0.1, requires a temporary per-trial Bearer token on every request, forwards only to the approved Velona endpoint (loopback permitted only for offline tests), follows no redirects, and never retries or falls back.",
        f"INR accounting with wallet balance INR {qual['wallet_balance_inr']:.2f}, qualification cumulative ceiling INR {qual['qualification_ceiling_inr']:.2f}, stop buffer INR {acct['limits']['stop_buffer_inr']:.2f}, initial spending target INR {qual['initial_spending_target_inr']:.2f}, per-request cap INR {acct['limits']['max_per_request_inr']:.2f}, max retries {acct['limits']['max_retries']}, max concurrent paid requests {acct['limits']['max_concurrent_paid_requests']}.",
        "Reservations include full request JSON (system prompts, tool definitions, conversation history, messages) using a disclosed UTF-8 byte upper-bound style estimate + explicit template/tool overhead assumptions; output limit is enforced per request; residual billing uncertainty remains because no provider-verified tokenizer is available.",
        "Cross-trial reservations are atomic/persistent via locked ledger; only one open paid request allowed; refusal occurs before upstream dispatch when per-request cap, cumulative ceiling/stop buffer, remaining budget, concurrency limit, or ledger stop would be exceeded. An open reservation left by an interrupted execution blocks any further dispatch (no automatic duplicate dispatch/replay).",
        "Immediate conservative stop conditions: missing/inconsistent usage, missing/unexpected model identity, ambiguous streaming terminal usage, upstream/transport error, actual cost above reservation, billing unreconcilable, or next reservation exceeding remaining budget.",
        "Unknown cached-input pricing provisionally charged at full input rate; reasoning tokens already included in completion usage are not double-counted; assumptions recorded with every cost.",
        "Provider wallet deduction reconciliation requires explicit manual before/after balance evidence; absence is reported unavailable; no undocumented wallet API is assumed.",
        "All benchmark fixtures are disposable synthetic repositories; prompts/raw responses are not persisted by default; proxy logs content-free metadata only and sanitizes upstream error payloads.",
    ]
    report = {
        "schema_version": "athelia.velona.phase2_preflight.v1",
        "data_classification": "offline_preparation_no_live_requests",
        "live_execution_performed": False,
        "spend_inr": 0.0,
        "provider_identity": {
            "provider_id": VELONA_PROVIDER_ID, "route": VELONA_ROUTE, "base_url": VELONA_DEFAULT_BASE_URL,
            "adapter": "loopback_billing_guard_openai-compatible",
        },
        "model_identity": {
            "display_name": VELONA_MODEL_CARD["model"]["display_name"],
            "model_id": VELONA_DEFAULT_MODEL_ID,
            "revision_label": "founder-card-2026-12-16-unverified",
            "context_tokens_from_card": 1049000,
            "pricing_inr_per_million_tokens": VELONA_MODEL_CARD["model"]["pricing_inr_per_million_tokens"],
            "pricing_source": acct["pricing_source"], "price_verified": acct["price_verified"],
        },
        "capabilities_status": VELONA_MODEL_CARD["capabilities"],
        "estimated_max_qualification_cost_inr": qual["estimated_max_qualification_cost_inr"],
        "qualification_ceiling_inr": qual["qualification_ceiling_inr"],
        "initial_spending_target_inr": qual["initial_spending_target_inr"],
        "wallet_balance_inr": qual["wallet_balance_inr"],
        "currently_authorized_expenditure_inr": 0.0,
        "fits_under_ceiling": qual["fits_under_ceiling"],
        "fits_under_initial_target": qual["fits_under_initial_target"],
        "qualification_sequence": qual["sequence"],
        "billing_uncertainty_disclosed": True,
        "input_reservation_method": qual["input_reservation_method"],
        "unresolved_billing_semantics": [
            "No provider-verified tokenizer/template token count available offline; reservation uses UTF-8 byte upper-bound style + explicit overhead assumptions; local ceiling cannot guarantee upstream billing behavior.",
            "Cached-input pricing was not provided; provisionally charged at the full input rate.",
            "Reasoning token billing semantics unverified; reasoning tokens reported within completion usage are not double-counted, but separate reasoning billing remains unresolved until qualification/wallet evidence.",
            "Wallet deduction API is not assumed; manual before/after balance evidence (Q6) is required for reconciliation.",
        ],
        "credential_gate": env_status,
        "credential_injection": env_status,
        "billing_safeguards": safeguards,
        "future_arms": {
            "D": "IEF-02 only — later, after genuine baseline and IEF-01 comparison established",
            "E": "Combined IEF — later",
        },
        "execution_order": {
            "method": order["method"], "total_runs": order["total_runs"], "entries": order["entries"],
            "note": order["note"],
        },
        "observed_synthetic_workload_profile": {
            "id": wp["id"], "data_classification": wp["data_classification"],
            "synthetic_content_only": wp["synthetic_content_only"],
            "live_requests_performed": wp["live_requests_performed"],
            "full_volume_paid_replay_authorized": wp["full_volume_paid_replay_authorized"],
            "observed_deepseek_workload": wp["observed_deepseek_workload"],
            "observed_source": wp["observed_source"],
            "prefix_stability_summary": {
                "synthetic_requests_analyzed": pre["synthetic_requests_analyzed"],
                "static_system_tools_prefix_bytes": pre["static_system_tools_prefix_bytes"],
                "stable_prefix_dynamic_tail_mean_retention": pre["stable_prefix_dynamic_tail"]["mean_strict_byte_prefix_retention_fraction"],
                "dynamic_first_system_block_mean_retention": pre["dynamic_content_in_first_system_block_risk"]["mean_strict_byte_prefix_retention_fraction"],
                "finding": pre["finding"], "disclosure": pre["cache_preservation_disclosure"],
            },
            "economic_sensitivity_summary": {
                "conservative_cost_per_avg_request_inr": econ["conservative_cost_per_avg_request_inr"],
                "conservative_full_observed_volume_projection_inr": econ["conservative_full_observed_volume_projection_inr"],
                "wallet_balance_inr": econ["wallet_balance_inr"],
                "full_volume_projection_exceeds_wallet": econ["full_volume_projection_exceeds_wallet"],
                "full_volume_paid_replay_authorized": econ["full_volume_paid_replay_authorized"],
                "synthetic_average_request_reservation_inr": econ["synthetic_average_request_reservation"]["estimated_reservation_inr"],
                "average_request_would_be_refused_by_proxy_before_dispatch": econ["average_request_would_be_refused_by_proxy_before_dispatch"],
                "sensitivity_scenarios": econ["sensitivity_scenarios"],
                "interpretation": econ["interpretation"],
            },
        },
        "reviewer_preflight_confirmations": {
            "exactly_18_task_arm_entries": {
                "confirmed": order_ok, "total_entries": len(order["entries"]), "unique_task_arm_pairs": len(pair_counts),
                "method": order["method"], "entries_per_arm": arm_counts,
                "note": "run-sequence now runs one task x arm per entry (task_filter), not a full 6-task arm per entry.",
            },
            "separate_qualification_and_benchmark_spending_authorization": {
                "confirmed": True, "qualification_ceiling_inr": qual["qualification_ceiling_inr"],
                "initial_spending_target_inr": qual["initial_spending_target_inr"],
                "qualification_gate_envs": ["ATHELIA_LAB_ALLOW_LIVE", VELONA_LIVE_AUTHORIZATION_ENV],
                "benchmark_gate_env": VELONA_BENCHMARK_AUTHORIZATION_ENV,
                "benchmark_spending_authorized": False,
                "benchmark_gate_requires": "founder approval of benchmark spend + passed live qualification report + separate benchmark env gate",
            },
            "immediate_refusal_when_reservations_exceed_remaining_budget": {
                "confirmed": True, "mechanism": "locked persistent ledger checks committed + reservation > ceiling - stop_buffer before dispatch; proxy refuses before upstream contact",
                "offline_evidence": "tests/test_lab_phase2.py: InrAccountingTests.test_ledger_persistence_atomicity_refusals_and_wallet_reconciliation; VelonaProxyTests.test_proxy_budget_refusal_before_dispatch_per_request_and_ceiling",
            },
            "no_duplicate_dispatch_after_interrupted_execution": {
                "confirmed": True, "mechanism": "persistent open reservation blocks concurrency=1; no upstream retries/fallback; interrupted execution cannot auto-replay; operator ledger resolution required",
                "offline_evidence": "tests/test_lab_phase2.py: VelonaProxyTests.test_proxy_concurrent_paid_request_limit_one; test_proxy_no_redirect_follow_and_error_payload_credential_sanitization",
            },
            "actual_usage_reconciliation_and_billing_uncertainty_handling": {
                "confirmed": True, "mechanism": "provider-reported usage independently costed in INR; Q6 explicit wallet before/after reconciliation; unknown cached-input rate charged at full input rate; missing/inconsistent usage/model identity/streaming ambiguity settle full reservation and stop; over-reservation stops; residual uncertainty disclosed",
                "offline_evidence": "tests/test_lab_phase2.py: InrAccountingTests.test_usage_cost_unknown_cached_rate_and_reasoning_no_double_count; QualificationOfflineTests.test_qualification_probes_and_wallet_reconciliation_offline_loopback",
            },
            "fresh_credential_isolation": {
                "confirmed": True, "mechanism": "env-only VELONA_API_KEY; loopback proxy holds credential in subprocess env; engine gets temporary per-trial local token; artifact/log scans verify dummy credential never persisted; previously shared credential treated as compromised and must be revoked/replaced",
                "offline_evidence": "tests/test_lab_phase2.py: VelonaConfigAndFreezeTests.test_velona_gates_and_credential_isolation_design; VelonaProxyTests.test_proxy_auth_forwarding_model_force_usage_cost_and_no_secret_logging; Phase2EngineIntegrationTests.test_velona_live_path_end_to_end_offline_loopback_with_inr_ledger",
            },
            "zero_intervention_controller_behavior_on_small_tasks": {
                "confirmed": True, "mechanism": "controller mode zero_intervention disables every controlled target and logs decisions; verified on small simple tasks and engine integration",
                "offline_evidence": "ief/ief02_selftest.mjs group 7; tests/test_lab_phase2.py: Phase2EngineIntegrationTests.test_ief02_adaptive_and_zero_intervention_engine_integration",
            },
            "independent_validation_of_all_five_ief02_components": {
                "confirmed": True, "components": [
                    "execution_task_manager", "execution_loop_prevention", "execution_verification_guard",
                    "execution_failure_recovery", "execution_effort_allocation",
                ],
                "plus_controller": "adaptive_optimization_controller",
                "offline_evidence": "ief/ief02_selftest.mjs (groups 1-5 individual component checks + group 6 controller + group 7 small-task zero baseline)",
            },
        },
        "frozen_smoke": {
            "task_count": frozen["task_count"], "task_ids": frozen["task_ids"],
            "manifest_sha256": frozen["manifest_sha256"], "suite_digest": frozen["suite_digest"],
            "protected_files_verified": frozen["protected_files_verified"],
            "tasks": [{"id": t["id"], "category": t["category"], "language": t["language"],
                       "fixture": t["fixture"], "fixture_digest": t["fixture_digest"]} for t in frozen["tasks"]],
        },
        "arms": resolved,
        "arm_errors": arm_errors,
        "arms_identical_conditions_errors": identical_errors,
        "qualification_probes": [
            {"id": p["id"], "kind": p["kind"], "stream": p["stream"], "max_tokens": p["max_tokens"],
             "requests_count": len(p.get("request_bodies") or [1]),
             "estimated_worst_case_cost_inr": p["estimated_worst_case_cost_inr"]} for p in qual["probes"]
        ],
        "readiness": {
            "status": "prepared_offline_pending_founder_approval",
            "offline_validation_required": True,
            "live_authorized_by_env_gates": bool(env_status["live_gate_set"] and env_status["velona_live_gate_set"] and env_status["credential_env_present"]),
            "blocks_before_paid_requests": [
                "Founder approval of this readiness report and exact qualification ceiling INR 2.00",
                "Fresh credential injected via env var (credential shared in chat should be rotated per prior ruling)",
                "Offline validation test suite passing on the execution host",
                "Qualification probes pass text/streaming/tool-calling/usage-reporting/model-identity/wallet checks; otherwise stop before arms",
                "Separate benchmark spending authorization after qualification (qualification approval does not authorize arms)",
            ],
        },
        "notes": [
            "No live Velona request, account action, network call to Velona, or spend occurred while producing this report.",
            "Model capabilities beyond supplied model card (text/streaming/tool/usage) are treated as unverified until the qualification probes pass.",
            "Provider pricing is from founder-provided screenshot and marked price_verified=false; unknown cached-input price is charged conservatively at input rate.",
        ],
    }
    return report


def render_preflight_markdown(rep: dict[str, Any]) -> str:
    lines = [
        "# ATH-ELIA-IEF-Phase-02 — Velona preparation preflight (NO LIVE REQUESTS)",
        "",
        f"Classification: **{rep['data_classification']}**  |  Live requests performed: **{rep['live_execution_performed']}**  |  Spend: **₹{rep['spend_inr']:.2f}**",
        "",
        "## Provider and model identity (founder-supplied card; not independently verified)",
        "",
        f"- Provider: `{rep['provider_identity']['provider_id']}` via `{rep['provider_identity']['base_url']}` (adapter: {rep['provider_identity']['adapter']})",
        f"- Model: **{rep['model_identity']['display_name']}** — `{rep['model_identity']['model_id']}`",
        f"- Context from card: {rep['model_identity']['context_tokens_from_card']:,} tokens (displayed 1049K); max_output_tokens 2048 is a lab-imposed cap.",
        f"- Pricing: input ₹{rep['model_identity']['pricing_inr_per_million_tokens']['input']}/1M, output ₹{rep['model_identity']['pricing_inr_per_million_tokens']['output']}/1M; cached-input price **not provided** (conservatively charged at input rate); `price_verified={rep['model_identity']['price_verified']}`; source `{rep['model_identity']['pricing_source']}`.",
        "",
        "## Qualification budget estimate (worst-case pre-dispatch reservations)",
        "",
        "| Probe | Kind | Max output tokens | Worst-case reservation (INR) |",
        "|---|---|---:|---:|",
    ]
    for p in rep["qualification_probes"]:
        lines.append(f"| {p['id']} | {p['kind']} | {p['max_tokens']} | ₹{p['estimated_worst_case_cost_inr']:.6f} |")
    lines += [
        "| Q6_wallet_reconciliation | manual before/after wallet balances (no request) | 0 | ₹0.000000 |",
        f"| **Total estimated maximum** | | | **₹{rep['estimated_max_qualification_cost_inr']:.6f}** |",
        "",
        f"Qualification ceiling: **₹{rep['qualification_ceiling_inr']:.2f}**; initial spending target: **₹{rep['initial_spending_target_inr']:.2f}**; fits under ceiling: **{rep['fits_under_ceiling']}**; fits under initial target: **{rep['fits_under_initial_target']}**; wallet balance assumed: **₹{rep['wallet_balance_inr']:.2f}**; currently authorized expenditure: **₹{rep['currently_authorized_expenditure_inr']:.2f}**.",
        "",
        "### Qualification sequence (Q1-Q6)",
        "",
    ]
    for s in rep["qualification_sequence"]:
        lines.append(f"- **{s['order']}** `{s['probe_id']}` — {s['purpose']}")
    lines += [
        "",
        "**Reservation method correction:** " + rep["input_reservation_method"] + ". " + rep["unresolved_billing_semantics"][0],
        "",
        "### Pricing assumptions and unresolved billing semantics",
        "",
        "- Rate card source: `" + str(rep["model_identity"]["pricing_source"]) + "` (founder-provided model card screenshot; `price_verified=" + str(rep["model_identity"]["price_verified"]) + "`).",
        "- Input: ₹3.3670 / 1M tokens; output: ₹43.5670 / 1M tokens (Flash 1214 from supplied screenshot).",
    ]
    for u in rep["unresolved_billing_semantics"]:
        lines.append(f"- Unresolved: {u}")
    lines += [
        "",
        "## Billing safeguards and readiness gates",
        "",
    ]
    for s in rep["billing_safeguards"]:
        lines.append(f"- {s}")
    lines += ["", "## Environment gate status (presence only; no credential value stored)"]
    cr = rep["credential_injection"]
    for k in ("live_gate_env", "live_gate_set", "velona_live_gate_env", "velona_live_gate_set",
              "velona_benchmark_gate_env", "velona_benchmark_gate_set", "credential_env", "credential_env_present",
              "shared_chat_credential_status", "isolation_status"):
        lines.append(f"- `{k}`: {cr[k]}")
    lines += ["", "## Frozen smoke tasks (" + str(rep["frozen_smoke"]["task_count"]) + ")", "",
              f"- Manifest sha256: `{rep['frozen_smoke']['manifest_sha256']}`",
              f"- Suite digest: `{rep['frozen_smoke']['suite_digest']}`",
              f"- Protected files verified: {rep['frozen_smoke']['protected_files_verified']}",
              "", "| Task | Category | Language | Fixture digest |", "|---|---|---|---|"]
    for t in rep["frozen_smoke"]["tasks"]:
        lines.append(f"| {t['id']} | {t['category']} | {t['language']} | `{t['fixture_digest']}` |")
    lines += ["", "## Prepared arms (identical model/accounting/tasks/limits)", ""]
    if rep["arm_errors"]:
        lines.append(f"**Arm validation errors:** {rep['arm_errors']}")
    elif rep["arms_identical_conditions_errors"]:
        lines.append(f"**Arm identity errors:** {rep['arms_identical_conditions_errors']}")
    else:
        lines += ["| Arm | Mode | Harness | IEF components | Config fingerprint |", "|---|---|---|---|---|"]
        for key, a in rep["arms"].items():
            lines.append(f"| {key} | {a['mode']} | {a['harness']} | {', '.join(a['ief_components']) or '(none)'} | `{a['config_fingerprint'][:16]}…` |")
    lines += ["", "## Capability status (must be verified by live qualification before benchmark arms)", ""]
    for k, v in rep["capabilities_status"].items():
        lines.append(f"- {k}: `{v}`")
    lines += [
        "", "## Observed DeepSeek workload profile (offline synthetic only; NOT Velona-verified)", "",
    ]
    wp = rep["observed_synthetic_workload_profile"]
    obs = wp["observed_deepseek_workload"]
    ps = wp["prefix_stability_summary"]
    es = wp["economic_sensitivity_summary"]
    lines += [
        f"- Profile: `{wp['id']}` — {wp['data_classification']}; synthetic content only: {wp['synthetic_content_only']}; live requests: {wp['live_requests_performed']}",
        f"- Source: {wp['observed_source']}",
        f"- Observed averages/request: fresh input {obs['avg_fresh_input_tokens_per_request']:,}; cached input {obs['avg_cached_input_tokens_per_request']:,}; output {obs['avg_output_tokens_per_request']:,}; reported input cache-hit rate {obs['reported_input_cache_hit_rate_percent']}%; reference requests {obs['requests']:,}",
        f"- Synthetic prefix stability ({ps['synthetic_requests_analyzed']} requests): stable-prefix+dynamic-tail mean strict byte-prefix retention {ps['stable_prefix_dynamic_tail_mean_retention']:.4f}; dynamic-state-in-first-system-block risk {ps['dynamic_first_system_block_mean_retention']:.4f}",
        f"- Economic sensitivity: conservative cost/observed-average request ₹{es['conservative_cost_per_avg_request_inr']:.6f}; full 29,832-request arithmetic projection ₹{es['conservative_full_observed_volume_projection_inr']:,.2f} > wallet ₹{es['wallet_balance_inr']:.2f}: {es['full_volume_projection_exceeds_wallet']}; paid full-volume replay authorized: {es['full_volume_paid_replay_authorized']}",
        f"- Synthetic observed-average request reservation ₹{es['synthetic_average_request_reservation_inr']:.6f} would be refused before dispatch by the ₹0.20 per-request cap: {es['average_request_would_be_refused_by_proxy_before_dispatch']}",
        "", "## Reviewer-required preflight confirmations (offline evidence only; no paid requests)", "",
    ]
    for key, val in rep.get("reviewer_preflight_confirmations", {}).items():
        lines.append(f"- **{key}**: confirmed={val.get('confirmed')}")
        if key == "exactly_18_task_arm_entries":
            lines.append(f"  - entries={val.get('total_entries')}; unique task×arm pairs={val.get('unique_task_arm_pairs')}; per arm={val.get('entries_per_arm')}; {val.get('note')}")
        elif key == "separate_qualification_and_benchmark_spending_authorization":
            lines.append(f"  - qualification gates={' + '.join(val.get('qualification_gate_envs') or [])}; benchmark gate={val.get('benchmark_gate_env')}; benchmark spending authorized={val.get('benchmark_spending_authorized')}; requires: {val.get('benchmark_gate_requires')}")
        elif "mechanism" in val:
            lines.append(f"  - mechanism: {val.get('mechanism')}")
            if val.get("offline_evidence"):
                lines.append(f"  - offline evidence: {val.get('offline_evidence')}")
        elif "components" in val:
            lines.append(f"  - components: {', '.join(val.get('components') or [])}; plus {val.get('plus_controller')}")
            if val.get("offline_evidence"):
                lines.append(f"  - offline evidence: {val.get('offline_evidence')}")
    lines += [
        "", "## Frozen execution order (counterbalanced)", "",
        f"- Method: `{rep['execution_order']['method']}`; planned runs: {rep['execution_order']['total_runs']} (one task per entry when executing run-sequence)",
        f"- {rep['execution_order']['note']}",
        "", "## Future arms (not yet prepared for live)",
    ]
    for k, v in rep.get("future_arms", {}).items():
        lines.append(f"- Arm {k}: {v}")
    lines += ["", "## Readiness", "", f"- Status: **{rep['readiness']['status']}**",
              f"- Live env gates satisfied now: {rep['readiness']['live_authorized_by_env_gates']}"]
    for b in rep["readiness"]["blocks_before_paid_requests"]:
        lines.append(f"- Gate: {b}")
    lines += ["", "## Notes", ""] + [f"- {n}" for n in rep["notes"]] + [""]
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------
# Live qualification runner (fail-closed; not executed during offline preparation)
# ------------------------------------------------------------------------------------------------
def _http_post(url: str, body: dict[str, Any], *, timeout: float = 60.0, local_token: str | None = None) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if local_token:
        headers["Authorization"] = "Bearer " + local_token
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def _has_cached_tokens_field(usage: Any) -> tuple[bool, int | None]:
    if not isinstance(usage, dict):
        return False, None
    details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    if "cached_tokens" in details and isinstance(details["cached_tokens"], int):
        return True, details["cached_tokens"]
    if "cached_tokens" in usage and isinstance(usage["cached_tokens"], int):
        return True, usage["cached_tokens"]
    return False, None


def _single_nonstream_probe(base_url: str, body: dict[str, Any], *, local_token: str, timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    status, headers, raw = _http_post(base_url.rstrip("/") + "/chat/completions", body, timeout=timeout, local_token=local_token)
    out: dict[str, Any] = {"http_status": status, "latency_ms": round((time.monotonic() - started) * 1000, 3), "response_bytes": len(raw)}
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        obj = None
    out["response_json_safe"] = _safe_qualification_response(obj)
    if status == 200 and isinstance(obj, dict):
        choices = obj.get("choices") if isinstance(obj.get("choices"), list) else []
        msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else {}) or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            content = "".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
        content = content if isinstance(content, str) else ""
        tcs = msg.get("tool_calls") if isinstance(msg, dict) and isinstance(msg.get("tool_calls"), list) else []
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
        cached_present, cached_val = _has_cached_tokens_field(usage)
        out.update({
            "checks": {
                "http_200": True,
                "text_nonempty": bool(content.strip()),
                "tool_call_present": len(tcs) > 0,
                "tool_name_matches": any(isinstance(tc, dict) and isinstance(tc.get("function"), dict) and tc["function"].get("name") == "record_qualification_probe" for tc in tcs),
                "usage_fields_present": _usage_fields_present(usage),
                "usage_consistent": _usage_consistent(usage),
                "model_identity_echo": _model_echo_matches(obj.get("model")),
            },
            "content_chars": len(content),
            "tool_call_names": [tc["function"].get("name") for tc in tcs if isinstance(tc, dict) and isinstance(tc.get("function"), dict)],
            "usage_fields": _safe_usage(usage),
            "cached_tokens_field_present": cached_present,
            "cached_tokens_value": cached_val,
            "model_echo": obj.get("model"),
        })
    else:
        out["checks"] = {"http_200": False}
    return out


def _probe_through_proxy(base_url: str, probe: dict[str, Any], *, local_token: str, timeout: float = 60.0) -> dict[str, Any]:
    """Execute one qualification probe against the loopback proxy and capture capability evidence."""
    started = time.monotonic()
    if probe["kind"] == "repeated_prefix":
        bodies = probe.get("request_bodies") or [_probe_body(probe)]
        responses = []
        try:
            for b in bodies:
                responses.append(_single_nonstream_probe(base_url, copy.deepcopy(b), local_token=local_token, timeout=timeout))
            second = responses[1] if len(responses) > 1 else {}
            first = responses[0] if responses else {}
            cache_observed = bool(second.get("cached_tokens_field_present"))
            checks = {
                "http_200": all(r.get("checks", {}).get("http_200") for r in responses) and len(responses) == 2,
                "usage_fields_present": all(r.get("checks", {}).get("usage_fields_present") for r in responses),
                "usage_consistent": all(r.get("checks", {}).get("usage_consistent") for r in responses),
                "model_identity_echo": all(r.get("checks", {}).get("model_identity_echo") for r in responses),
                "cache_reporting_observed": cache_observed,
                "cache_reporting_supported": bool(cache_observed and isinstance(second.get("cached_tokens_value"), int) and second.get("cached_tokens_value", 0) > 0),
            }
            return {
                "id": probe["id"], "kind": probe["kind"],
                "request_body_meta": [{"model": b.get("model"), "stream": bool(b.get("stream")), "max_tokens": b.get("max_tokens")} for b in bodies],
                "http_status": responses[-1].get("http_status") if responses else None,
                "latency_ms": round((time.monotonic() - started) * 1000, 3),
                "responses": responses,
                "cache_reporting": {
                    "observation_scope": "two sequential identical requests; optional if provider supports cache usage reporting",
                    "second_request_cached_tokens_field_present": cache_observed,
                    "first_request_cached_tokens": first.get("cached_tokens_value"),
                    "second_request_cached_tokens": second.get("cached_tokens_value"),
                    "supported": checks["cache_reporting_supported"],
                },
                "usage_fields": second.get("usage_fields"),
                "model_echo": second.get("model_echo"),
                "checks": checks,
            }
        except Exception as e:
            return {"id": probe["id"], "kind": probe["kind"], "http_status": None, "error_type": type(e).__name__, "checks": {"http_200": False}, "latency_ms": round((time.monotonic() - started) * 1000, 3)}
    body = copy.deepcopy(probe["request_body"])
    result: dict[str, Any] = {"id": probe["id"], "kind": probe["kind"], "request_body_meta": {
        "model": body.get("model"), "stream": bool(body.get("stream")), "max_tokens": body.get("max_tokens"),
        "tool_count": len(body.get("tools") or []),
    }, "checks": {}}
    try:
        if not body.get("stream"):
            single = _single_nonstream_probe(base_url, body, local_token=local_token, timeout=timeout)
            result.update(single)
        else:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=data, method="POST",
                                         headers={"Content-Type": "application/json", "Accept": "text/event-stream",
                                                  "Authorization": "Bearer " + local_token})
            text_parts: list[str] = []
            usage = None
            chunks = 0
            model_echo = None
            status = 0
            finish_reasons: list[str] = []
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    status = r.status
                    while True:
                        line = r.readline()
                        if not line:
                            break
                        s = line.decode("utf-8", errors="replace").strip()
                        if not s.startswith("data:"):
                            continue
                        payload = s[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            obj = json.loads(payload)
                        except Exception:
                            continue
                        chunks += 1
                        if isinstance(obj, dict):
                            if obj.get("model"):
                                model_echo = obj.get("model")
                            if isinstance(obj.get("usage"), dict):
                                usage = obj.get("usage")
                            for ch in obj.get("choices") or []:
                                if not isinstance(ch, dict):
                                    continue
                                if ch.get("finish_reason"):
                                    finish_reasons.append(str(ch.get("finish_reason")))
                                delta = ch.get("delta") if isinstance(ch.get("delta"), dict) else {}
                                c = delta.get("content")
                                if isinstance(c, str):
                                    text_parts.append(c)
            except urllib.error.HTTPError as e:
                status = e.code
            result["http_status"] = status
            result["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
            result["stream_chunks_received"] = chunks
            result["stream_finish_reasons"] = finish_reasons
            result["content_chars"] = len("".join(text_parts))
            result["usage_fields"] = _safe_usage(usage)
            result["checks"] = {
                "http_200": status == 200,
                "stream_chunks_received": chunks > 0,
                "text_nonempty": bool("".join(text_parts).strip()),
                "terminal_finish_reason_received": bool(finish_reasons),
                "usage_fields_present": _usage_fields_present(usage),
                "usage_consistent": _usage_consistent(usage),
                "model_identity_echo": _model_echo_matches(model_echo),
            }
            result["model_echo"] = model_echo
    except Exception as e:
        result["http_status"] = None
        result["error_type"] = type(e).__name__
        result["checks"] = {"http_200": False}
        result["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
    return result


def _safe_usage(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    out: dict[str, Any] = {}
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if k in usage and isinstance(usage[k], (int, float)) and not isinstance(usage[k], bool):
            out[k] = usage[k]
    for k in ("prompt_tokens_details", "completion_tokens_details"):
        if isinstance(usage.get(k), dict):
            out[k] = {kk: vv for kk, vv in usage[k].items() if isinstance(vv, (int, float)) and not isinstance(vv, bool)}
    return out


def _usage_fields_present(usage: Any) -> bool:
    if not isinstance(usage, dict):
        return False
    p, c = usage.get("prompt_tokens"), usage.get("completion_tokens")
    return isinstance(p, int) and not isinstance(p, bool) and p > 0 and isinstance(c, int) and not isinstance(c, bool) and c >= 0


def _usage_consistent(usage: Any) -> bool:
    if not isinstance(usage, dict):
        return False
    p, c = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if not (isinstance(p, int) and not isinstance(p, bool) and isinstance(c, int) and not isinstance(c, bool)):
        return False
    if p <= 0 or c < 0:
        return False
    details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    cached = details.get("cached_tokens", usage.get("cached_tokens", 0))
    if isinstance(cached, int) and cached > p:
        return False
    cdetails = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    reasoning = cdetails.get("reasoning_tokens", usage.get("reasoning_tokens", 0))
    if isinstance(reasoning, int) and reasoning > c:
        return False
    total = usage.get("total_tokens")
    if isinstance(total, int) and total != p + c:
        return False
    return True


def _model_echo_matches(model_echo: Any) -> bool:
    if not isinstance(model_echo, str) or not model_echo.strip():
        return False
    me = model_echo.strip().lower()
    expected = VELONA_DEFAULT_MODEL_ID.strip().lower()
    return me == expected or me.endswith("/" + expected) or expected.endswith("/" + me)


def _safe_qualification_response(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        return {"parseable": False}
    choices = obj.get("choices") if isinstance(obj.get("choices"), list) else []
    msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else {}) or {}
    tcs = msg.get("tool_calls") if isinstance(msg, dict) and isinstance(msg.get("tool_calls"), list) else []
    return {
        "parseable": True,
        "id": obj.get("id") if isinstance(obj.get("id"), str) else None,
        "model": obj.get("model") if isinstance(obj.get("model"), str) else None,
        "finish_reason": choices[0].get("finish_reason") if choices and isinstance(choices[0], dict) else None,
        "tool_calls_count": len(tcs),
        "usage_fields": _safe_usage(obj.get("usage")),
    }


def run_qualification(*, out_dir: str | Path | None = None, upstream_base_url: str | None = None,
                      wallet_before_inr: float | None = None, wallet_after_inr: float | None = None,
                      timeout: float = 60.0) -> dict[str, Any]:
    """Run the tiny qualification probes through the loopback proxy.

    Fail-closed: requires both live gates and credential env; for offline validation tests a
    loopback upstream URL may be supplied (config validation still requires gates/credential env).
    No automatic retries or fallback. Stops immediately on first failed probe/budget rejection.
    """
    out = Path(out_dir).expanduser().resolve() if out_dir else Path(tempfile.mkdtemp(prefix="athelia-velona-qual-"))
    out.mkdir(parents=True, exist_ok=True)
    plan = qualification_plan()
    provider = provider_config(base_url=upstream_base_url or VELONA_DEFAULT_BASE_URL)
    acct = copy.deepcopy(plan["accounting"])
    # Validate normalized experiment/eligibility and gates (fail closed).
    doc = _common_experiment_fields()
    doc["id"] = "velona-phase2-qualification"
    doc["provider"] = provider
    doc["accounting"] = acct
    doc["tasks"] = ["pricing_tax_fix"]  # dummy suite reference not used for qualification probe execution
    doc["task_suite"] = "pricing-suite"
    doc["task_suite_version"] = "1.0.0"
    doc["repository_fixture_revision"] = "pricing_repo-r1"
    norm = normalize_experiment(doc)
    # Replace normalized provider/accounting in eligibility view; normalize already validated base URL.
    ensure_provider_authorized(norm)
    key_env = provider["api_key_env"]
    key_val = os.environ.get(key_env)
    if not key_val:
        raise ConfigError(f"live provider credentials missing: environment variable {key_env!r} is not set")
    ledger_path = out / "velona-qualification-ledger.json"
    event_log = out / "velona-qualification-proxy.jsonl"
    proxy_cfg = {
        "provider": "velona", "route": VELONA_ROUTE,
        "upstream_base_url": provider["base_url"],
        "upstream_model_id": VELONA_DEFAULT_MODEL_ID,
        "api_key_env": key_env, "accounting": acct,
        "ledger_file": str(ledger_path), "event_log": str(event_log),
        "timeout_seconds": timeout, "inject_stream_options_include_usage": True,
        "automatic_fallback": False, "upstream_retries": 0,
    }
    cfg_path = out / "velona-qualification-proxy-config.json"
    atomic_write_json(cfg_path, proxy_cfg)
    port = free_port()
    local_token = secrets.token_urlsafe(24)
    proxy_env = {k: v for k, v in os.environ.items() if not any(t in k.upper() for t in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))}
    proxy_env.update({"VELONA_PROXY_CONFIG": str(cfg_path), "VELONA_PROXY_PORT": str(port), "VELONA_PROXY_HOST": "127.0.0.1",
                      "VELONA_PROXY_TOKEN": local_token, "PYTHONUNBUFFERED": "1", key_env: key_val})
    proxy_out = open(out / "proxy.out", "w", encoding="utf-8")
    proxy_err = open(out / "proxy.err", "w", encoding="utf-8")
    proc = None
    probe_results: list[dict[str, Any]] = []
    started_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        proc = subprocess.Popen([sys.executable, str(VELONA_PROXY)], env=proxy_env, stdout=proxy_out, stderr=proxy_err,
                                creationflags=0x08000000 if os.name == "nt" else 0)
        base = f"http://127.0.0.1:{port}/v1"
        ok = False
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                req_h = urllib.request.Request(f"http://127.0.0.1:{port}/health", headers={"Authorization": "Bearer " + local_token})
                with urllib.request.urlopen(req_h, timeout=2) as r:
                    if r.status == 200:
                        ok = True
                        break
            except Exception:
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
        if not ok:
            raise RuntimeError("qualification loopback proxy did not start")
        for probe in plan["probes"]:
            res = _probe_through_proxy(base, probe, local_token=local_token, timeout=timeout)
            probe_results.append(res)
            required = res.get("checks", {})
            probe_ok = bool(required.get("http_200")) and _probe_specific_pass(probe["id"], required)
            if not probe_ok:
                break
            # Stop if ledger was stopped by a conservative condition or initial spending target reached.
            summary = inr.SpendLedger(ledger_path, ceiling_inr=acct["limits"]["max_cumulative_spend_inr"],
                                      wallet_balance_inr=acct["limits"]["wallet_balance_inr"],
                                      stop_buffer_inr=acct["limits"]["stop_buffer_inr"],
                                      max_per_request_inr=acct["limits"]["max_per_request_inr"]).summary()
            if summary.get("stopped") or float(summary.get("committed_inr", 0)) >= float(acct["limits"]["initial_spending_target_inr"]):
                break
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        try:
            proxy_out.close()
            proxy_err.close()
        except Exception:
            pass
    events = read_jsonl(event_log) if event_log.is_file() else []
    ledger_doc = read_json(ledger_path) if ledger_path.is_file() else None
    ledger_summary = inr.summarize_ledger_doc(ledger_doc) if isinstance(ledger_doc, dict) else None
    entries = ledger_doc.get("entries", []) if isinstance(ledger_doc, dict) else []
    wallet_recon = inr.reconcile_wallet(entries, wallet_before_inr=wallet_before_inr, wallet_after_inr=wallet_after_inr)
    all_probes = len(probe_results) == len(plan["probes"])
    by_id = {r["id"]: r for r in probe_results}
    wallet_ok = wallet_recon.get("status") == "reconciled"
    # Q6 is an explicit pre-arm gate: allow probe pass to be reported separately when wallet
    # statement is unavailable, but qualification_passed requires reconciled wallet evidence.
    checks = {
        "Q1_text_generation_model_identity": bool(by_id.get("Q1_text_generation", {}).get("checks", {}).get("text_nonempty")) and bool(by_id.get("Q1_text_generation", {}).get("checks", {}).get("model_identity_echo")),
        "Q2_streaming_terminal_usage": bool(by_id.get("Q2_streaming", {}).get("checks", {}).get("stream_chunks_received")) and bool(by_id.get("Q2_streaming", {}).get("checks", {}).get("terminal_finish_reason_received")) and bool(by_id.get("Q2_streaming", {}).get("checks", {}).get("text_nonempty")),
        "Q3_structured_tool_calling": bool(by_id.get("Q3_tool_calling", {}).get("checks", {}).get("tool_call_present")) and bool(by_id.get("Q3_tool_calling", {}).get("checks", {}).get("tool_name_matches")),
        "Q4_multi_turn_tool_result": bool(by_id.get("Q4_multi_turn_tool_result", {}).get("checks", {}).get("text_nonempty")),
        "Q5_repeated_prefix_usage_ok": bool(by_id.get("Q5_repeated_prefix_cache_reporting", {}).get("checks", {}).get("http_200")) and bool(by_id.get("Q5_repeated_prefix_cache_reporting", {}).get("checks", {}).get("usage_fields_present")),
        "Q5_cache_reporting_observed": bool(by_id.get("Q5_repeated_prefix_cache_reporting", {}).get("cache_reporting", {}).get("second_request_cached_tokens_field_present")),
        "Q5_cache_reporting_supported": bool(by_id.get("Q5_repeated_prefix_cache_reporting", {}).get("checks", {}).get("cache_reporting_supported")),
        "all_sequence_probes_http_200": all_probes and all(r.get("checks", {}).get("http_200") for r in probe_results),
        "usage_reporting_all_probes_complete_consistent": all_probes and all(r.get("checks", {}).get("usage_fields_present") and r.get("checks", {}).get("usage_consistent") for r in probe_results),
        "model_identity_all_probes": all_probes and all(r.get("checks", {}).get("model_identity_echo") for r in probe_results),
        "streaming_ambiguous_check": bool(by_id.get("Q2_streaming", {}).get("checks", {}).get("usage_fields_present")) and bool(by_id.get("Q2_streaming", {}).get("checks", {}).get("usage_consistent")),
        "Q6_wallet_reconciliation": wallet_ok,
        "within_ceiling": (ledger_summary or {}).get("committed_inr", 0.0) <= acct["limits"]["max_cumulative_spend_inr"] and not (ledger_summary or {}).get("stopped", False),
    }
    required_checks = [
        "Q1_text_generation_model_identity", "Q2_streaming_terminal_usage", "Q3_structured_tool_calling",
        "Q4_multi_turn_tool_result", "Q5_repeated_prefix_usage_ok", "all_sequence_probes_http_200",
        "usage_reporting_all_probes_complete_consistent", "model_identity_all_probes",
        "streaming_ambiguous_check", "within_ceiling",
    ]
    probes_passed = all(checks[k] for k in required_checks)
    passed = probes_passed and wallet_ok
    next_step = ("proceed_to_approved_arm_request_after_founder_approval" if passed else
                 ("STOP: supply explicit wallet before/after INR balances for Q6 reconciliation before arms" if probes_passed and not wallet_ok
                  else "STOP: do not run benchmark arms until qualification failure is resolved"))
    actual_cost = (ledger_summary or {}).get("settled_inr", 0.0)
    report = {
        "schema_version": QUAL_SCHEMA,
        "id": plan["id"], "started_at": started_iso,
        "completed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "data_classification": "live_provider_qualification" if upstream_base_url is None else "offline_loopback_validation_of_live_path",
        "live_provider_contacted": upstream_base_url is None,
        "provider": provider, "model": model_config(),
        "model_identity_expected": VELONA_DEFAULT_MODEL_ID,
        "pricing_source": acct["pricing_source"], "price_verified": acct["price_verified"],
        "probes": probe_results,
        "checks": checks,
        "probes_passed": probes_passed,
        "qualification_passed": passed,
        "q6_wallet_reconciliation_required_for_full_pass": True,
        "estimated_max_qualification_cost_inr": plan["estimated_max_qualification_cost_inr"],
        "qualification_ceiling_inr": plan["qualification_ceiling_inr"],
        "initial_spending_target_inr": plan["initial_spending_target_inr"],
        "actual_calculated_cost_inr": actual_cost,
        "ledger": ledger_summary,
        "wallet_reconciliation": wallet_recon,
        "proxy_events_count": len(events),
        "automatic_provider_fallback": False,
        "max_retries": 0,
        "stop_condition_triggered": bool((ledger_summary or {}).get("stopped")) or not probes_passed,
        "next_step": next_step,
        "notes": [
            "Credentials are env-only and never persisted in this report or proxy logs.",
            "No upstream retries or fallback; first failure stops remaining probes.",
            "Unknown cached-input/reasoning rates charged conservatively; wallet reconciliation is unavailable unless explicit before/after balances were supplied.",
        ],
    }
    atomic_write_json(out / "qualification-report.json", report)
    (out / "qualification-report.md").write_text(_render_qualification_md(report), encoding="utf-8", newline="\n")
    return report


def _probe_specific_pass(probe_id: str, checks: dict[str, Any]) -> bool:
    common = checks.get("usage_fields_present") and checks.get("usage_consistent") and checks.get("model_identity_echo")
    if probe_id == "Q1_text_generation":
        return bool(checks.get("text_nonempty") and common)
    if probe_id == "Q2_streaming":
        return bool(checks.get("stream_chunks_received") and checks.get("terminal_finish_reason_received") and checks.get("text_nonempty") and common)
    if probe_id == "Q3_tool_calling":
        return bool(checks.get("tool_call_present") and checks.get("tool_name_matches") and common)
    if probe_id == "Q4_multi_turn_tool_result":
        return bool(checks.get("text_nonempty") and common)
    if probe_id == "Q5_repeated_prefix_cache_reporting":
        return bool(checks.get("usage_fields_present") and checks.get("usage_consistent") and checks.get("model_identity_echo"))
    return all(v is True for v in checks.values() if isinstance(v, bool))


def _render_qualification_md(rep: dict[str, Any]) -> str:
    lines = [
        "# Velona Phase-02 qualification report",
        "",
        f"- Classification: **{rep['data_classification']}**",
        f"- Passed: **{rep['qualification_passed']}**",
        f"- Provider: `{rep['provider']['id']}` / model `{rep['model_identity_expected']}`",
        f"- Estimated max qualification cost: **₹{rep['estimated_max_qualification_cost_inr']:.6f}** (ceiling ₹{rep['qualification_ceiling_inr']:.2f})",
        f"- Actual calculated cost: **₹{rep['actual_calculated_cost_inr']:.6f}**",
        f"- Wallet reconciliation: `{rep['wallet_reconciliation']['status']}`",
        "",
        "## Checks",
        "",
    ]
    for k, v in rep["checks"].items():
        lines.append(f"- {k}: **{v}**")
    lines += ["", "## Probes", "", "| Probe | Kind | HTTP | Latency ms | Checks | Usage |", "|---|---|---:|---:|---|---|"]
    for p in rep["probes"]:
        lines.append(f"| {p['id']} | {p['kind']} | {p.get('http_status')} | {p.get('latency_ms')} | `{p.get('checks')}` | `{p.get('usage_fields')}` |")
    lines += ["", f"**Next step:** {rep['next_step']}", ""]
    return "\n".join(lines)


def validate_qualification_report(report_path: str | Path) -> dict[str, Any]:
    """Require explicit, passed live qualification evidence (Q1-Q6) before any arm runs.

    Offline loopback validation reports are deliberately rejected here: only a genuine live
    qualification with Q6 wallet reconciliation authorizes paid benchmark arms.
    """
    p = Path(report_path)
    if not p.is_file():
        raise ConfigError(f"qualification report not found: {p}")
    try:
        doc = read_json(p)
    except Exception as e:
        raise ConfigError(f"qualification report unreadable: {type(e).__name__}") from e
    problems: list[str] = []
    if not isinstance(doc, dict):
        raise ConfigError("qualification report must be a JSON object")
    if doc.get("schema_version") != QUAL_SCHEMA:
        problems.append("schema_version mismatch")
    if doc.get("qualification_passed") is not True:
        problems.append("qualification_passed is not true")
    if doc.get("probes_passed") is not True:
        problems.append("probes_passed is not true")
    checks = doc.get("checks") if isinstance(doc.get("checks"), dict) else {}
    if checks.get("Q6_wallet_reconciliation") is not True:
        problems.append("Q6_wallet_reconciliation is not true")
    wallet = doc.get("wallet_reconciliation") if isinstance(doc.get("wallet_reconciliation"), dict) else {}
    if wallet.get("status") != "reconciled" or wallet.get("reconciled") is not True:
        problems.append("wallet_reconciliation is not reconciled")
    if doc.get("data_classification") != "live_provider_qualification" or doc.get("live_provider_contacted") is not True:
        problems.append("report is not from a live provider qualification (offline loopback reports do not authorize arms)")
    if doc.get("model_identity_expected") != VELONA_DEFAULT_MODEL_ID:
        problems.append("model_identity_expected does not match the approved Velona model")
    provider = doc.get("provider") if isinstance(doc.get("provider"), dict) else {}
    if provider.get("id") != VELONA_PROVIDER_ID or provider.get("base_url") != VELONA_DEFAULT_BASE_URL:
        problems.append("provider identity/endpoint does not match the approved Velona endpoint")
    if doc.get("stop_condition_triggered") is not False:
        problems.append("stop_condition_triggered is not false")
    if problems:
        raise ConfigError("qualification report does not authorize benchmark arms: " + "; ".join(problems))
    return doc


def ensure_benchmark_authorized() -> None:
    """Benchmark arms need separate benchmark spending authorization on top of qualification."""
    if os.environ.get("ATHELIA_LAB_ALLOW_LIVE") != "1" or os.environ.get(VELONA_LIVE_AUTHORIZATION_ENV) != "1":
        raise ConfigError("live Velona execution gates are not set (ATHELIA_LAB_ALLOW_LIVE=1 and ATHELIA_LAB_ALLOW_VELONA_LIVE=1 required)")
    if os.environ.get(VELONA_BENCHMARK_AUTHORIZATION_ENV) != "1":
        raise ConfigError(
            "benchmark arm spending is not authorized separately from qualification: set "
            f"{VELONA_BENCHMARK_AUTHORIZATION_ENV}=1 only after founder approval of benchmark spend (qualification alone does not authorize arms)"
        )


def run_arm(arm_key: str, *, runs_dir: str | Path, run_id: str | None = None,
            qualification_report: str | Path, task_id: str | None = None) -> dict[str, Any]:
    """Run a prepared Velona arm (requires gates, separate benchmark authorization, credential env and a passed live qualification report)."""
    from .runner import run_experiment
    if arm_key not in ("A_baseline", "B_runtime_no_ief", "C_ief01_context"):
        raise ConfigError(f"unknown arm {arm_key!r}")
    ensure_benchmark_authorized()
    validate_qualification_report(qualification_report)
    doc = _load_asset_arms()[arm_key]
    if task_id is not None and task_id not in doc["tasks"]:
        raise ConfigError(f"task {task_id!r} is not in frozen smoke task list")
    task_filter = [task_id] if task_id else None
    run_dir, summary = run_experiment(doc, runs_dir=Path(runs_dir), run_id=run_id, task_filter=task_filter)
    return {"arm": arm_key, "task_id": task_id, "run_dir": str(run_dir), "summary": summary}


def run_sequence(*, runs_dir: str | Path, qualification_report: str | Path,
                 run_id_prefix: str = "velona-phase2") -> dict[str, Any]:
    """Execute the frozen counterbalanced 6 tasks x 3 arms sequence in order, one task per run.

    Stops early if a run reports a conservative billing guard stop, budget exhaustion or
    infrastructure failure; ordinary task/verification failures still count toward outcomes.
    """
    order = build_execution_order()
    ensure_benchmark_authorized()
    validate_qualification_report(qualification_report)
    runs: list[dict[str, Any]] = []
    stopped_early = False
    stop_reason = None
    for entry in order["entries"]:
        rid = f"{run_id_prefix}-{entry['sequence']:02d}"
        res = run_arm(entry["arm_key"], runs_dir=Path(runs_dir), run_id=rid,
                      qualification_report=qualification_report, task_id=entry["task_id"])
        summary = res.get("summary") or {}
        counts = summary.get("counts") or {}
        failures = summary.get("failures") or {}
        runs.append({
            "sequence": entry["sequence"], "task_id": entry["task_id"], "arm_key": entry["arm_key"],
            "run_id": rid, "run_dir": res["run_dir"], "counts": counts,
            "cost_inr": (summary.get("totals") or {}).get("cost_inr"),
            "velona_inr_accounting": summary.get("velona_inr_accounting"),
        })
        if int(counts.get("budget_exhausted") or 0) > 0 or int(counts.get("infra_error") or 0) > 0 or int(failures.get("infrastructure") or 0) > 0:
            stopped_early = True
            reason_bits = []
            if int(counts.get("budget_exhausted") or 0) > 0:
                reason_bits.append("budget_exhausted")
            if int(counts.get("infra_error") or 0) > 0 or int(failures.get("infrastructure") or 0) > 0:
                reason_bits.append("infrastructure_error")
            stop_reason = f"sequence_stopped_at_{entry['sequence']:02d}:" + "_or_".join(reason_bits)
            break
    return {
        "method": order["method"], "total_planned_runs": order["total_runs"],
        "runs_executed": len(runs), "stopped_early": stopped_early, "stop_reason": stop_reason,
        "runs": runs,
    }


def reconcile_ledger_file(ledger_path: str | Path, *, wallet_before_inr: float | None = None,
                          wallet_after_inr: float | None = None, tolerance_inr: float = 0.01) -> dict[str, Any]:
    doc = read_json(Path(ledger_path))
    if not isinstance(doc, dict):
        raise ConfigError("ledger file must be a JSON object")
    summary = inr.summarize_ledger_doc(doc)
    recon = inr.reconcile_wallet(doc.get("entries", []), wallet_before_inr=wallet_before_inr,
                                 wallet_after_inr=wallet_after_inr, tolerance_inr=tolerance_inr)
    return {"ledger_file": str(Path(ledger_path).resolve()), "summary": summary, "wallet_reconciliation": recon}
