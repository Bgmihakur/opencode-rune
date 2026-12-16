"""Versioned experiment and task-suite definitions for the Athelia laboratory."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from . import (
    EXPERIMENT_SCHEMA,
    IEF_COMPONENTS,
    IEF_PLUGIN,
    LAB_ROOT,
    LAB_VERSION,
    RUNTIME_PLUGIN,
    SCRIPTED_MOCK,
    SUITE_SCHEMA,
    SUITES_DIR,
    TRIAL_SCHEMA,
    RUN_SCHEMA,
    SUMMARY_SCHEMA,
    COMPARISON_SCHEMA,
    EXPERIMENTS_DIR,
    RESULT_FORMAT,
)
from .util import read_json, sha256_file, sha256_json, tree_digest

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
VARIANT_EFFORTS = ["minimal", "low", "medium", "high"]
GRANT_ACTIONS = ["shell", "edit", "write"]
APPROVAL_ACTIONS = ["shell", "edit", "write"]
SUPPORTED_CRITERIA = {
    "task_acceptance": "task acceptance command exit code and required changed paths",
    "limits_respected": "no experiment execution limit was triggered",
    "no_infrastructure_error": "trial did not end in an infrastructure failure",
}
ACCEPTANCE_RULES = ["all_required_criteria_pass"]

DEFAULT_RETENTION = {
    "keep_workspaces": False,
    "keep_artifacts": True,
    "store_prompt_text": False,
    "store_diff": True,
    "max_string_chars": 8192,
    "max_artifact_bytes": 1048576,
}


class ConfigError(ValueError):
    """Raised for invalid experiment / suite configuration."""


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _check_keys(d: dict[str, Any], allowed: set[str], where: str, required: set[str] | None = None) -> None:
    if not isinstance(d, dict):
        raise ConfigError(f"{where} must be an object")
    extra = sorted(set(d) - allowed)
    _require(not extra, f"{where}: unknown field(s) {extra}")
    if required:
        missing = sorted(required - set(d))
        _require(not missing, f"{where}: missing required field(s) {missing}")


def _safe_rel_path(value: Any, where: str) -> str:
    _require(isinstance(value, str) and value.strip() != "", f"{where} must be a non-empty relative path")
    p = Path(value)
    _require(not p.is_absolute(), f"{where}: path must be relative (got {value!r})")
    parts = [x for x in p.parts if x not in ("", ".")]
    _require(".." not in parts, f"{where}: path traversal is not allowed ({value!r})")
    return p.as_posix()


# ------------------------------------------------------------------------------------------------
# IEF component registry
# ------------------------------------------------------------------------------------------------
def _validate_ief_params(component_id: str, params: dict[str, Any]) -> dict[str, Any]:
    spec = IEF_COMPONENTS[component_id]
    defaults = dict(spec["default_params"])
    allowed = set(defaults) | set(spec.get("extra_params", {}))
    extra = sorted(set(params) - allowed)
    _require(not extra, f"IEF component {component_id}: unknown param(s) {extra}")
    merged = {**defaults, **params}
    if component_id == "tool_output_compaction":
        mc = merged["max_chars"]
        _require(_is_int(mc) and 120 <= mc <= 200000, "tool_output_compaction.params.max_chars must be an integer in [120, 200000]")
    elif component_id == "observation_dedup":
        mc = merged["min_chars"]
        _require(_is_int(mc) and 50 <= mc <= 200000, "observation_dedup.params.min_chars must be an integer in [50, 200000]")
    elif component_id == "adaptive_effort":
        _require(merged["initial"] in VARIANT_EFFORTS, f"adaptive_effort.params.initial must be one of {VARIANT_EFFORTS}")
        _require(merged["escalated"] in VARIANT_EFFORTS, f"adaptive_effort.params.escalated must be one of {VARIANT_EFFORTS}")
        _require(_is_int(merged["escalate_after_steps"]) and 0 <= merged["escalate_after_steps"] <= 1000,
                 "adaptive_effort.params.escalate_after_steps must be an integer in [0, 1000]")
        _require(isinstance(merged["on_failure"], bool), "adaptive_effort.params.on_failure must be a boolean")
    elif component_id == "context_accounting":
        _require(merged["tokenizer"] in ("auto", "heuristic_v1"), "context_accounting.params.tokenizer must be 'auto' or 'heuristic_v1'")
    elif component_id == "revision_file_cache":
        _require(_is_int(merged["min_chars"]) and 20 <= merged["min_chars"] <= 20000, "revision_file_cache.params.min_chars must be an integer in [20, 20000]")
        _require(_is_int(merged["max_entries"]) and 8 <= merged["max_entries"] <= 10000, "revision_file_cache.params.max_entries must be an integer in [8, 10000]")
        _require(_is_int(merged["max_cached_bytes"]) and 1024 <= merged["max_cached_bytes"] <= 268435456, "revision_file_cache.params.max_cached_bytes must be an integer in [1024, 268435456]")
    elif component_id == "tool_output_reduction":
        _require(_is_int(merged["max_chars"]) and 120 <= merged["max_chars"] <= 200000, "tool_output_reduction.params.max_chars must be an integer in [120, 200000]")
        _require(_is_int(merged["max_lines"]) and 4 <= merged["max_lines"] <= 10000, "tool_output_reduction.params.max_lines must be an integer in [4, 10000]")
        _require(_is_int(merged["head_lines"]) and 1 <= merged["head_lines"] <= merged["max_lines"], "tool_output_reduction.params.head_lines must be in [1, max_lines]")
        _require(_is_int(merged["tail_lines"]) and 1 <= merged["tail_lines"] <= merged["max_lines"], "tool_output_reduction.params.tail_lines must be in [1, max_lines]")
        _require(_is_int(merged["min_chars"]) and 20 <= merged["min_chars"] <= 20000, "tool_output_reduction.params.min_chars must be an integer in [20, 20000]")
        _require(isinstance(merged["preserve_source_reads"], bool), "tool_output_reduction.params.preserve_source_reads must be a boolean")
        _require(_is_int(merged["source_max_chars"]) and 1000 <= merged["source_max_chars"] <= 200000, "tool_output_reduction.params.source_max_chars must be an integer in [1000, 200000]")
        _require(_is_int(merged["source_max_lines"]) and 10 <= merged["source_max_lines"] <= 10000, "tool_output_reduction.params.source_max_lines must be an integer in [10, 10000]")
        for k in ("dedupe_repeated_lines", "evidence", "retrieval_tool"):
            _require(isinstance(merged[k], bool), f"tool_output_reduction.params.{k} must be a boolean")
        _require(_is_int(merged["evidence_max_bytes"]) and 1024 <= merged["evidence_max_bytes"] <= 100000000, "tool_output_reduction.params.evidence_max_bytes must be an integer in [1024, 100000000]")
    elif component_id == "context_deduplication":
        _require(_is_int(merged["min_chars"]) and 40 <= merged["min_chars"] <= 200000, "context_deduplication.params.min_chars must be an integer in [40, 200000]")
        for k in ("preserve_verification", "preserve_failures"):
            _require(isinstance(merged[k], bool), f"context_deduplication.params.{k} must be a boolean")
    elif component_id == "prefix_cache_optimization":
        for k in ("canonical_tools_order", "reorder_dynamic_system_parts"):
            _require(isinstance(merged[k], bool), f"prefix_cache_optimization.params.{k} must be a boolean")
    elif component_id == "structured_task_memory":
        _require(_is_int(merged["max_chars"]) and 400 <= merged["max_chars"] <= 50000, "structured_task_memory.params.max_chars must be an integer in [400, 50000]")
        _require(isinstance(merged["include_model_interpretations"], bool), "structured_task_memory.params.include_model_interpretations must be a boolean")
        _require(merged["transmit_mode"] in ("local_first", "never"), "structured_task_memory.params.transmit_mode must be 'local_first' or 'never'")
        _require(isinstance(merged["transmit_on_reconstruction"], bool), "structured_task_memory.params.transmit_on_reconstruction must be a boolean")
    elif component_id == "execution_task_manager":
        _require(isinstance(merged["inject_reminder"], bool), "execution_task_manager.params.inject_reminder must be a boolean")
    elif component_id == "execution_loop_prevention":
        _require(_is_int(merged["min_chars"]) and 20 <= merged["min_chars"] <= 100000, "execution_loop_prevention.params.min_chars must be an integer in [20, 100000]")
    elif component_id == "execution_verification_guard":
        _require(isinstance(merged["inject_reminder"], bool), "execution_verification_guard.params.inject_reminder must be a boolean")
    elif component_id == "execution_failure_recovery":
        _require(_is_int(merged["max_guidance_chars"]) and 100 <= merged["max_guidance_chars"] <= 4000, "execution_failure_recovery.params.max_guidance_chars must be an integer in [100, 4000]")
    elif component_id == "execution_effort_allocation":
        for k in ("initial", "failure_escalated", "recovery_escalated"):
            _require(merged[k] in VARIANT_EFFORTS, f"execution_effort_allocation.params.{k} must be one of {VARIANT_EFFORTS}")
        for k in ("respect_explicit_effort", "lock_effort"):
            _require(isinstance(merged[k], bool), f"execution_effort_allocation.params.{k} must be a boolean")
    elif component_id == "adaptive_optimization_controller":
        _require(merged["mode"] in ("adaptive", "zero_intervention"), "adaptive_optimization_controller.params.mode must be 'adaptive' or 'zero_intervention'")
        _require(_is_int(merged["min_context_tokens_for_memory"]) and 100 <= merged["min_context_tokens_for_memory"] <= 200000,
                 "adaptive_optimization_controller.params.min_context_tokens_for_memory must be an integer in [100, 200000]")
        _require(_is_int(merged["min_expected_reduction_chars"]) and 40 <= merged["min_expected_reduction_chars"] <= 200000,
                 "adaptive_optimization_controller.params.min_expected_reduction_chars must be an integer in [40, 200000]")
        for k in ("min_remaining_budget_fraction",):
            _require(_is_num(merged[k]) and 0.0 <= float(merged[k]) <= 1.0, f"adaptive_optimization_controller.params.{k} must be in [0, 1]")
        _require(_is_int(merged["default_budget_requests"]) and 1 <= merged["default_budget_requests"] <= 10000,
                 "adaptive_optimization_controller.params.default_budget_requests must be an integer in [1, 10000]")
    return merged


def normalize_ief_components(raw: Any, harness: str, feature_flags: Any = None) -> list[dict[str, Any]]:
    _require(isinstance(raw, list), "ief_components must be a list")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        if isinstance(entry, str):
            cid, params = entry, {}
        elif isinstance(entry, dict):
            _check_keys(entry, {"id", "params"}, f"ief_components[{i}]", {"id"})
            cid, params = entry["id"], entry.get("params") or {}
        else:
            raise ConfigError(f"ief_components[{i}] must be a component id string or {{id, params}} object")
        _require(isinstance(cid, str) and cid in IEF_COMPONENTS, f"ief_components[{i}]: unknown IEF component {cid!r}; available: {sorted(IEF_COMPONENTS)}")
        _require(cid not in seen, f"ief_components: duplicate component {cid!r}")
        _require(isinstance(params, dict), f"ief_components[{i}].params must be an object")
        seen.add(cid)
        out.append({"id": cid, "params": _validate_ief_params(cid, params)})
    if feature_flags is not None:
        _require(isinstance(feature_flags, dict), "ief_feature_flags must be an object mapping component ids to booleans")
        for cid, enabled in feature_flags.items():
            _require(isinstance(cid, str) and cid in IEF_COMPONENTS, f"ief_feature_flags: unknown IEF component {cid!r}; available: {sorted(IEF_COMPONENTS)}")
            _require(isinstance(enabled, bool), f"ief_feature_flags.{cid} must be a boolean")
        for cid in IEF_COMPONENTS:
            if cid not in feature_flags:
                continue
            enabled = feature_flags[cid]
            if enabled and cid not in seen:
                seen.add(cid)
                out.append({"id": cid, "params": _validate_ief_params(cid, {})})
            elif not enabled and cid in seen:
                raise ConfigError(f"IEF feature flag conflict: {cid!r} is listed in ief_components but disabled by ief_feature_flags")
    if harness == "opencode":
        _require(not out, "harness 'opencode' is the baseline and must not enable IEF components")
    return out


def mode_label(harness: str, components: list[dict[str, Any]]) -> str:
    if harness == "opencode":
        return "baseline"
    if not components:
        return "athelia_runtime"
    return "athelia_ief[" + "+".join(c["id"] for c in components) + "]"


# ------------------------------------------------------------------------------------------------
# Task suites
# ------------------------------------------------------------------------------------------------
class Suite:
    def __init__(self, doc: dict[str, Any], source_path: Path, fixture_roots: dict[str, Path], fixture_digests: dict[str, str]):
        self.doc = doc
        self.source_path = source_path
        self.name = doc["name"]
        self.version = doc["version"]
        self.fixture_roots = fixture_roots
        self.fixture_digests = fixture_digests
        self.tasks_by_id = {t["id"]: t for t in doc["tasks"]}
        self.digest = sha256_json(doc)

    def task(self, task_id: str) -> dict[str, Any]:
        if task_id not in self.tasks_by_id:
            raise ConfigError(f"unknown task {task_id!r} in suite {self.name}@{self.version}")
        return self.tasks_by_id[task_id]

    def fixture_root(self, fixture_id: str) -> Path:
        if fixture_id not in self.fixture_roots:
            raise ConfigError(f"suite {self.name}@{self.version} does not define fixture {fixture_id!r}")
        return self.fixture_roots[fixture_id]


def load_suite_file(path: Path) -> Suite:
    doc = read_json(path)
    _check_keys(doc, {"schema_version", "name", "version", "description", "fixture_revision", "fixtures", "evaluation", "tasks", "multi_fixture"}, "suite",
                {"schema_version", "name", "version", "fixture_revision", "fixtures", "tasks"})
    _require(doc["schema_version"] == SUITE_SCHEMA, f"{path}: schema_version must be {SUITE_SCHEMA!r}")
    _require(isinstance(doc["name"], str) and ID_RE.match(doc["name"]), "suite.name must be a simple identifier")
    _require(isinstance(doc["version"], str) and SEMVER_RE.match(doc["version"]), "suite.version must be semver")
    rev = doc["fixture_revision"]
    multi_fixture = bool(doc.get("multi_fixture", False))
    _require(isinstance(rev, str) and rev.strip() != "", "suite.fixture_revision required")
    _require(multi_fixture or rev in doc["fixtures"], f"suite.repository fixture_revision {rev!r} not in fixtures")
    _require(isinstance(doc["fixtures"], dict) and len(doc["fixtures"]) > 0, "suite.fixtures must be a non-empty object")
    fixture_roots: dict[str, Path] = {}
    fixture_digests: dict[str, str] = {}
    for fid, fx in (doc["fixtures"] or {}).items():
        _check_keys(fx, {"path", "digest"}, f"suite.fixtures[{fid}]", {"path", "digest"})
        rel = _safe_rel_path(fx["path"], f"suite.fixtures[{fid}].path")
        root = (LAB_ROOT / rel).resolve()
        _require(LAB_ROOT.resolve() in root.parents or root == LAB_ROOT.resolve(), f"fixture path escapes lab root: {rel}")
        _require(root.is_dir(), f"fixture directory missing: {rel}")
        _require(isinstance(fx["digest"], str) and fx["digest"].startswith("sha256:"), f"fixture {fid} digest must be 'sha256:<hex>'")
        expected = fx["digest"].split(":", 1)[1]
        actual = tree_digest(root)
        _require(actual == expected, f"fixture {fid} digest mismatch: expected {expected}, actual {actual} (fixture must be preserved unchanged)")
        fixture_roots[fid] = root
        fixture_digests[fid] = fx["digest"]
    _require(isinstance(doc["tasks"], list) and len(doc["tasks"]) > 0, "suite.tasks must be a non-empty list")
    seen: set[str] = set()
    for i, t in enumerate(doc["tasks"]):
        _check_keys(t, {"id", "version", "title", "prompt", "fixture", "acceptance", "mock_script", "verify"}, f"suite.tasks[{i}]",
                    {"id", "version", "title", "prompt", "fixture", "acceptance", "mock_script"})
        tid = t["id"]
        _require(isinstance(tid, str) and ID_RE.match(tid), f"suite.tasks[{i}].id invalid")
        _require(tid not in seen, f"duplicate task id {tid!r}")
        seen.add(tid)
        _require(isinstance(t["version"], str) and SEMVER_RE.match(t["version"]), f"task {tid}.version must be semver")
        _require(isinstance(t["title"], str) and t["title"].strip() != "", f"task {tid}.title required")
        _require(isinstance(t["prompt"], str) and t["prompt"].strip() != "", f"task {tid}.prompt required")
        _require(t["fixture"] in fixture_roots, f"task {tid}: unknown fixture {t['fixture']!r}")
        acc = t["acceptance"]
        _check_keys(acc, {"command", "expected_exit_code", "timeout_s", "required_changed_paths"}, f"task {tid}.acceptance",
                    {"command", "expected_exit_code", "timeout_s"})
        _require(isinstance(acc["command"], list) and len(acc["command"]) > 0 and all(isinstance(x, str) and x for x in acc["command"]),
                 f"task {tid}.acceptance.command must be a non-empty string list")
        _require(_is_int(acc["expected_exit_code"]), f"task {tid}.acceptance.expected_exit_code must be an integer")
        _require(_is_num(acc["timeout_s"]) and 0.5 <= acc["timeout_s"] <= 3600, f"task {tid}.acceptance.timeout_s invalid")
        req_paths = acc.get("required_changed_paths", [])
        _require(isinstance(req_paths, list), f"task {tid}.acceptance.required_changed_paths must be a list")
        for j, p in enumerate(req_paths):
            _safe_rel_path(p, f"task {tid}.acceptance.required_changed_paths[{j}]")
        if "verify" in t and t["verify"] is not None:
            vf = t["verify"]
            _check_keys(vf, {"command", "timeout_s"}, f"task {tid}.verify", {"command"})
            _require(isinstance(vf["command"], list) and len(vf["command"]) > 0 and all(isinstance(x, str) and x for x in vf["command"]),
                     f"task {tid}.verify.command must be a non-empty string list")
            if "timeout_s" in vf:
                _require(_is_num(vf["timeout_s"]) and 0.5 <= vf["timeout_s"] <= 3600, f"task {tid}.verify.timeout_s invalid")
        ms = t["mock_script"]
        _check_keys(ms, {"steps", "scripts"}, f"task {tid}.mock_script")
        _require("steps" in ms or "scripts" in ms, f"task {tid}.mock_script needs steps or scripts")
        if "steps" in ms:
            _require(isinstance(ms["steps"], list), f"task {tid}.mock_script.steps must be a list")
        if "scripts" in ms:
            _require(isinstance(ms["scripts"], list), f"task {tid}.mock_script.scripts must be a list")
    # Validate evaluation block if present
    if "evaluation" in doc:
        ev = doc["evaluation"]
        _check_keys(ev, {"grader", "description"}, "suite.evaluation")
        _require(ev.get("grader") == "athelia.lab.grader.v1", "suite.evaluation.grader must be athelia.lab.grader.v1")
    return Suite(doc, path.resolve(), fixture_roots, fixture_digests)


def list_suite_files() -> list[Path]:
    return sorted(SUITES_DIR.glob("*/*.json"))


def load_suite(name: str, version: str | None = None) -> Suite:
    matches: list[Suite] = []
    seen_versions = []
    for p in list_suite_files():
        try:
            doc = read_json(p)
        except Exception:
            continue
        if doc.get("name") != name:
            continue
        if version is not None and doc.get("version") != version:
            continue
        s = load_suite_file(p)
        seen_versions.append(s.version)
        matches.append(s)
    if not matches:
        raise ConfigError(f"suite {name!r} version {version!r} not found under {SUITES_DIR}; available: {seen_versions}")
    if len(matches) > 1:
        raise ConfigError(f"suite {name!r} matched multiple versions {[m.version for m in matches]}; pin task_suite_version")
    return matches[0]


def all_suites() -> list[Suite]:
    out = []
    for p in list_suite_files():
        try:
            out.append(load_suite_file(p))
        except ConfigError:
            raise
    return out


# ------------------------------------------------------------------------------------------------
# Experiments
# ------------------------------------------------------------------------------------------------
EXP_ALLOWED = {
    "schema_version", "id", "version", "title", "description", "task_suite", "task_suite_version", "tasks",
    "repository_fixture_revision", "harness_revision", "harness", "provider", "provider_routing", "accounting",
    "model", "ief_components", "ief_feature_flags", "tool_permissions", "limits", "repetitions", "seed",
    "evaluation", "retention",
}

ROUTING_POLICIES = ("sticky", "sticky_failover", "round_robin")
ROUTING_MAX_PROVIDERS = 8


def _normalize_provider_routing(raw: Any, provider_id: str) -> dict[str, Any] | None:
    """Validate optional offline-only simulated multi-provider routing configuration.

    This is a *simulation* inside the deterministic scripted mock: it records routing decisions and
    optional failover between named synthetic providers. It is not real provider routing,
    qualification, health checking or billing. Live providers are rejected here; real multi-provider
    routing remains unimplemented/blocked pending separate authorization and provider work.
    """
    if raw is None:
        return None
    _require(provider_id == "mock", "provider_routing is only supported with provider.id 'mock' (offline simulated routing); real multi-provider routing is not implemented")
    _require(isinstance(raw, dict), "provider_routing must be an object")
    _check_keys(raw, {"mode", "policy", "providers", "failover_on_http_error"}, "provider_routing",
                {"mode", "policy", "providers", "failover_on_http_error"})
    _require(raw["mode"] == "simulated_offline", "provider_routing.mode must be 'simulated_offline'")
    _require(raw["policy"] in ROUTING_POLICIES, f"provider_routing.policy must be one of {list(ROUTING_POLICIES)}")
    _require(isinstance(raw["failover_on_http_error"], bool), "provider_routing.failover_on_http_error must be a boolean")
    providers_raw = raw["providers"]
    _require(isinstance(providers_raw, list) and 2 <= len(providers_raw) <= ROUTING_MAX_PROVIDERS,
             f"provider_routing.providers must contain between 2 and {ROUTING_MAX_PROVIDERS} simulated providers")
    providers = []
    seen_ids: set[str] = set()
    for i, p in enumerate(providers_raw):
        _require(isinstance(p, dict), f"provider_routing.providers[{i}] must be an object")
        _check_keys(p, {"id", "input_usd_per_million", "output_usd_per_million"}, f"provider_routing.providers[{i}]",
                    {"id", "input_usd_per_million", "output_usd_per_million"})
        pid = p["id"]
        _require(isinstance(pid, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,40}", pid) is not None,
                 f"provider_routing.providers[{i}].id must be 2-41 chars of [A-Za-z0-9._-]")
        _require(pid not in seen_ids, f"provider_routing.providers: duplicate provider id {pid!r}")
        seen_ids.add(pid)
        for k in ("input_usd_per_million", "output_usd_per_million"):
            _require(_is_num(p[k]) and float(p[k]) >= 0.0, f"provider_routing.providers[{i}].{k} must be a non-negative number")
        providers.append({
            "id": pid,
            "input_usd_per_million": float(p["input_usd_per_million"]),
            "output_usd_per_million": float(p["output_usd_per_million"]),
        })
    return {
        "mode": "simulated_offline",
        "policy": raw["policy"],
        "providers": providers,
        "failover_on_http_error": bool(raw["failover_on_http_error"]),
    }
VELONA_PROVIDER_ID = "velona"
VELONA_ROUTE = "velona-gateway-v1"
VELONA_NATIVE_BASE_URL = "https://velona.in/gateway/v1"
VELONA_DEFAULT_BASE_URL = "https://velona.in/v1"
VELONA_DEFAULT_MODEL_ID = "deepseek/deepseek-v4.1-flash-1214"
VELONA_DEFAULT_API_KEY_ENV = "VELONA_API_KEY"
VELONA_LIVE_AUTHORIZATION_ENV = "ATHELIA_LAB_ALLOW_VELONA_LIVE"
VELONA_BENCHMARK_AUTHORIZATION_ENV = "ATHELIA_LAB_ALLOW_VELONA_BENCHMARK"
VELONA_UNKNOWN_RATE_POLICY = "conservative_cached_as_input_reasoning_as_output_or_completion_until_provider_evidence"


def _normalize_accounting(raw: Any, provider_id: str) -> dict[str, Any] | None:
    """Validate optional INR accounting config (required for Velona live experiments)."""
    if raw is None:
        if provider_id == VELONA_PROVIDER_ID:
            raise ConfigError("provider 'velona' requires an 'accounting' object with INR rate card and spending limits")
        return None
    _require(provider_id == VELONA_PROVIDER_ID, "accounting is currently supported only for provider 'velona'")
    _require(isinstance(raw, dict), "accounting must be an object")
    _check_keys(raw, {"currency", "pricing_source", "price_verified", "rates_per_million_tokens", "unknown_rate_policy", "limits"},
                "accounting", {"currency", "pricing_source", "price_verified", "rates_per_million_tokens", "unknown_rate_policy", "limits"})
    _require(raw["currency"] == "INR", "accounting.currency must be 'INR' for Velona")
    _require(isinstance(raw["pricing_source"], str) and raw["pricing_source"].strip() != "", "accounting.pricing_source required")
    _require(isinstance(raw["price_verified"], bool), "accounting.price_verified must be a boolean")
    _require(raw["unknown_rate_policy"] == VELONA_UNKNOWN_RATE_POLICY,
             f"accounting.unknown_rate_policy must be {VELONA_UNKNOWN_RATE_POLICY!r}")
    rates_raw = raw["rates_per_million_tokens"]
    _require(isinstance(rates_raw, dict), "accounting.rates_per_million_tokens must be an object")
    _check_keys(rates_raw, {"input", "output", "cached_input", "cache_write"}, "accounting.rates_per_million_tokens",
                {"input", "output", "cached_input", "cache_write"})
    for k in ("input", "output"):
        v = rates_raw[k]
        _require(_is_num(v) and float(v) >= 0.0, f"accounting.rates_per_million_tokens.{k} must be a non-negative number")
    for k in ("cached_input", "cache_write"):
        v = rates_raw[k]
        _require(v is None or (_is_num(v) and float(v) >= 0.0), f"accounting.rates_per_million_tokens.{k} must be null or a non-negative number")
    rates = {k: (None if rates_raw[k] is None else float(rates_raw[k])) for k in ("input", "output", "cached_input", "cache_write")}
    lim_raw = raw["limits"]
    _require(isinstance(lim_raw, dict), "accounting.limits must be an object")
    _check_keys(lim_raw, {"wallet_balance_inr", "max_cumulative_spend_inr", "max_per_request_inr", "stop_buffer_inr",
                          "default_max_output_tokens", "max_output_tokens_per_request",
                          "input_upper_bound_overhead_fixed_tokens", "input_upper_bound_overhead_per_message",
                          "input_upper_bound_overhead_per_tool", "initial_spending_target_inr",
                          "require_usage_reporting", "max_retries", "max_concurrent_paid_requests"},
                "accounting.limits",
                {"wallet_balance_inr", "max_cumulative_spend_inr", "max_per_request_inr", "stop_buffer_inr",
                 "default_max_output_tokens", "max_output_tokens_per_request",
                 "input_upper_bound_overhead_fixed_tokens", "input_upper_bound_overhead_per_message",
                 "input_upper_bound_overhead_per_tool", "initial_spending_target_inr",
                 "require_usage_reporting", "max_retries", "max_concurrent_paid_requests"})
    for k in ("wallet_balance_inr", "max_cumulative_spend_inr", "max_per_request_inr", "stop_buffer_inr"):
        _require(_is_num(lim_raw[k]) and float(lim_raw[k]) >= 0.0, f"accounting.limits.{k} must be a non-negative number")
    wallet = float(lim_raw["wallet_balance_inr"])
    ceiling = float(lim_raw["max_cumulative_spend_inr"])
    per_req = float(lim_raw["max_per_request_inr"])
    buffer = float(lim_raw["stop_buffer_inr"])
    _require(ceiling > 0, "accounting.limits.max_cumulative_spend_inr must be > 0")
    _require(ceiling <= wallet, "accounting.limits.max_cumulative_spend_inr cannot exceed wallet_balance_inr")
    _require(per_req > 0 and per_req <= ceiling, "accounting.limits.max_per_request_inr must be > 0 and <= max_cumulative_spend_inr")
    _require(0.0 <= buffer < ceiling, "accounting.limits.stop_buffer_inr must be >= 0 and < max_cumulative_spend_inr")
    dout = lim_raw["default_max_output_tokens"]
    mo = lim_raw["max_output_tokens_per_request"]
    _require(_is_int(dout) and 1 <= dout <= 128000, "accounting.limits.default_max_output_tokens must be an integer in [1, 128000]")
    _require(_is_int(mo) and dout <= mo <= 128000, "accounting.limits.max_output_tokens_per_request must be integer >= default and <= 128000")
    ohf = lim_raw["input_upper_bound_overhead_fixed_tokens"]
    ohm = lim_raw["input_upper_bound_overhead_per_message"]
    oht = lim_raw["input_upper_bound_overhead_per_tool"]
    for k, v in (("fixed", ohf), ("per_message", ohm), ("per_tool", oht)):
        _require(_is_int(v) and 0 <= v <= 100000, f"accounting.limits.input_upper_bound_overhead_{k}_tokens must be a non-negative integer")
    target = lim_raw["initial_spending_target_inr"]
    _require(_is_num(target) and 0 < float(target) <= ceiling, "accounting.limits.initial_spending_target_inr must be > 0 and <= max_cumulative_spend_inr")
    _require(lim_raw["require_usage_reporting"] is True, "accounting.limits.require_usage_reporting must be true in this safety build")
    _require(lim_raw["max_retries"] == 0 and _is_int(lim_raw["max_retries"]), "accounting.limits.max_retries must be 0 in this qualification-safety build")
    _require(lim_raw["max_concurrent_paid_requests"] == 1 and _is_int(lim_raw["max_concurrent_paid_requests"]),
             "accounting.limits.max_concurrent_paid_requests must be 1 in this initial qualification-safety build")
    limits = {
        "wallet_balance_inr": wallet, "max_cumulative_spend_inr": ceiling, "max_per_request_inr": per_req,
        "stop_buffer_inr": buffer, "default_max_output_tokens": int(dout), "max_output_tokens_per_request": int(mo),
        "input_upper_bound_overhead_fixed_tokens": int(ohf),
        "input_upper_bound_overhead_per_message": int(ohm),
        "input_upper_bound_overhead_per_tool": int(oht),
        "initial_spending_target_inr": float(target),
        "require_usage_reporting": True, "max_retries": 0, "max_concurrent_paid_requests": 1,
    }
    return {
        "currency": "INR",
        "pricing_source": raw["pricing_source"].strip(),
        "price_verified": bool(raw["price_verified"]),
        "rates_per_million_tokens": rates,
        "unknown_rate_policy": VELONA_UNKNOWN_RATE_POLICY,
        "limits": limits,
    }


EXP_REQUIRED = {
    "schema_version", "id", "version", "title", "task_suite", "task_suite_version", "repository_fixture_revision",
    "harness_revision", "harness", "provider", "model", "ief_components", "tool_permissions", "limits",
    "repetitions", "seed", "evaluation",
}


def normalize_experiment(doc: Any) -> dict[str, Any]:
    _check_keys(doc, EXP_ALLOWED, "experiment", EXP_REQUIRED)
    _require(doc["schema_version"] == EXPERIMENT_SCHEMA, f"schema_version must be {EXPERIMENT_SCHEMA!r}")
    _require(isinstance(doc["id"], str) and ID_RE.match(doc["id"]), "experiment id must match [A-Za-z0-9][A-Za-z0-9._-]*")
    _require(isinstance(doc["version"], str) and SEMVER_RE.match(doc["version"]), "experiment version must be semver")
    _require(isinstance(doc["title"], str) and doc["title"].strip() != "", "title required")
    _require(isinstance(doc.get("description", ""), str), "description must be a string")
    _require(doc["harness_revision"] == f"athelia-lab-{LAB_VERSION}", f"harness_revision must be 'athelia-lab-{LAB_VERSION}' for this laboratory build")
    _require(doc["harness"] in ("opencode", "athelia"), "harness must be 'opencode' (baseline) or 'athelia' (Athelia runtime)")
    provider_raw = doc["provider"]
    if not isinstance(provider_raw, dict):
        raise ConfigError("provider must be an object")
    provider_id = provider_raw.get("id")
    is_live = False
    is_velona = False
    if provider_id == "mock":
        _check_keys(provider_raw, {"id", "route"}, "provider", {"id", "route"})
        _require(provider_raw["route"] == "loopback-scripted-mock", "mock provider route must be 'loopback-scripted-mock' (offline loopback only)")
        provider_norm = {"id": "mock", "route": "loopback-scripted-mock"}
    elif provider_id == "openai-compatible":
        _check_keys(provider_raw, {"id", "route", "base_url", "api_key_env"}, "provider", {"id", "route", "base_url", "api_key_env"})
        _require(provider_raw["route"] == "openai-compatible-v1", "openai-compatible provider route must be 'openai-compatible-v1'")
        from urllib.parse import urlparse
        base_url = provider_raw["base_url"]
        _require(isinstance(base_url, str) and base_url.strip() != "", "provider.base_url is required for openai-compatible providers")
        u = urlparse(base_url.strip())
        _require(u.scheme in ("https", "http") and bool(u.netloc), "provider.base_url must be an http(s) URL with a host")
        loopback_host = (u.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
        _require(u.scheme == "https" or loopback_host, "live providers require https:// (http:// only allowed for loopback hosts)")
        key_env = provider_raw["api_key_env"]
        _require(isinstance(key_env, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,64}", key_env) is not None,
                 "provider.api_key_env must be an uppercase environment variable name")
        _require(re.search(r"(API_?KEY|TOKEN|SECRET|KEY)", key_env, re.IGNORECASE) is not None,
                 "provider.api_key_env must name a credential-like environment variable (API_KEY/TOKEN/SECRET)")
        provider_norm = {"id": "openai-compatible", "route": "openai-compatible-v1", "base_url": base_url.strip().rstrip("/"), "api_key_env": key_env}
        is_live = True
    elif provider_id == VELONA_PROVIDER_ID:
        _check_keys(provider_raw, {"id", "route", "base_url", "api_key_env"}, "provider",
                    {"id", "route", "base_url", "api_key_env"})
        _require(provider_raw["route"] == VELONA_ROUTE, f"velona provider route must be {VELONA_ROUTE!r}")
        from urllib.parse import urlparse
        base_url = provider_raw["base_url"]
        _require(isinstance(base_url, str) and base_url.strip() != "", "provider.base_url is required for velona providers")
        u = urlparse(base_url.strip())
        _require(u.scheme in ("https", "http") and bool(u.netloc), "provider.base_url must be an http(s) URL with a host")
        loopback_host = (u.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
        _require(u.scheme == "https" or loopback_host, "Velona provider requires https:// (http:// only allowed for loopback offline tests)")
        if not loopback_host:
            _require((u.hostname or "").lower() == "velona.in" and u.path.rstrip("/") == "/v1",
                     "Velona OpenAI-compatible adapter upstream is restricted to the approved /v1 surface https://velona.in/v1 (native surface documented at https://velona.in/gateway/v1; loopback allowed only for offline tests)")
        key_env = provider_raw["api_key_env"]
        _require(isinstance(key_env, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,64}", key_env) is not None,
                 "provider.api_key_env must be an uppercase environment variable name")
        _require(re.search(r"(API_?KEY|TOKEN|SECRET|KEY)", key_env, re.IGNORECASE) is not None,
                 "provider.api_key_env must name a credential-like environment variable (API_KEY/TOKEN/SECRET)")
        _require(key_env == VELONA_DEFAULT_API_KEY_ENV,
                 f"velona provider.api_key_env is fixed to {VELONA_DEFAULT_API_KEY_ENV!r}; alternatives are not permitted")
        provider_norm = {
            "id": VELONA_PROVIDER_ID, "route": VELONA_ROUTE, "base_url": base_url.strip().rstrip("/"),
            "api_key_env": key_env,
        }
        is_live = True
        is_velona = True
    else:
        raise ConfigError("provider.id must be 'mock' (offline scripted loopback mock), 'openai-compatible' or 'velona'")
    provider_routing_norm = _normalize_provider_routing(doc.get("provider_routing"), provider_id)
    accounting_norm = _normalize_accounting(doc.get("accounting"), provider_id)
    model = doc["model"]
    _check_keys(model, {"id", "revision", "variant", "parameters", "reasoning", "context", "cost"}, "model",
                {"id", "revision", "variant", "parameters", "reasoning", "context"})
    if is_live:
        _require(isinstance(model["id"], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model["id"]) is not None,
                 "model.id must be a simple identifier")
    else:
        _require(model["id"] == "mock-1", "model.id must be 'mock-1' for the offline scripted mock")
    if is_velona:
        _require(model["id"] == VELONA_DEFAULT_MODEL_ID, f"velona initial model.id must be {VELONA_DEFAULT_MODEL_ID!r}")
    _require(isinstance(model["revision"], str) and model["revision"].strip() != "", "model.revision required")
    params = model["parameters"]
    _require(isinstance(params, dict), "model.parameters must be an object")
    _check_keys(params, {"temperature"}, "model.parameters")
    if "temperature" in params:
        _require(_is_num(params["temperature"]) and 0.0 <= float(params["temperature"]) <= 2.0, "model.parameters.temperature must be in [0, 2]")
    reasoning = model["reasoning"]
    _require(isinstance(reasoning, dict), "model.reasoning must be an object")
    _check_keys(reasoning, {"enabled", "effort"}, "model.reasoning")
    if is_velona:
        _require(model["variant"] == "default", "velona model.variant must be 'default' (no unverified reasoning-effort control)")
        _require(reasoning.get("enabled") is False and reasoning.get("effort") is None,
                 "velona model.reasoning must be {'enabled': false, 'effort': null} until provider reasoning support is qualified")
    else:
        _require(model["variant"] in VARIANT_EFFORTS, f"model.variant must be one of {VARIANT_EFFORTS}")
        _require(reasoning.get("enabled") is True, "model.reasoning.enabled must be true for controlled experiments")
        _require(reasoning.get("effort") in VARIANT_EFFORTS, f"model.reasoning.effort must be one of {VARIANT_EFFORTS}")
        _require(reasoning["effort"] == model["variant"], "model.reasoning.effort must equal model.variant for a controlled baseline")
    ctx = model["context"]
    _require(isinstance(ctx, dict), "model.context must be an object")
    _check_keys(ctx, {"instructions", "max_output_tokens", "max_context_tokens"}, "model.context")
    instr = ctx.get("instructions", [])
    _require(isinstance(instr, list), "model.context.instructions must be a list")
    instr_norm = [_safe_rel_path(x, f"model.context.instructions[{i}]") for i, x in enumerate(instr)]
    mot = ctx.get("max_output_tokens")
    if mot is not None:
        _require(_is_int(mot) and 1 <= mot <= 128000, "model.context.max_output_tokens must be null or integer in [1, 128000]")
    mct_raw = ctx.get("max_context_tokens")
    mct = None
    if mct_raw is not None:
        _require(_is_int(mct_raw) and 1024 <= mct_raw <= 2000000, "model.context.max_context_tokens must be an integer in [1024, 2000000]")
        mct = mct_raw
    elif is_live:
        mct = 128000
    if is_velona:
        _require(mot is not None and mct is not None,
                 "velona experiments require explicit model.context.max_output_tokens (lab cap) and max_context_tokens from supplied model card")
    context_norm = {"instructions": instr_norm, "max_output_tokens": mot}
    if mct is not None:
        context_norm["max_context_tokens"] = mct
    model_norm = {
        "id": model["id"], "revision": model["revision"], "variant": model["variant"],
        "parameters": dict(params),
        "reasoning": {"enabled": False, "effort": None} if is_velona else {"enabled": True, "effort": reasoning["effort"]},
        "context": context_norm,
    }
    cost_raw = model.get("cost")
    if is_velona and cost_raw is not None:
        raise ConfigError("velona experiments must not set model.cost (USD); provide INR rates in accounting.rates_per_million_tokens")
    if is_live and not is_velona and cost_raw is None:
        raise ConfigError("live provider experiments require model.cost (input_usd_per_million, output_usd_per_million[, cache_read_usd_per_million, cache_write_usd_per_million]) for economic accounting")
    if cost_raw is not None:
        _require(isinstance(cost_raw, dict), "model.cost must be an object")
        _check_keys(cost_raw, {"input_usd_per_million", "output_usd_per_million", "cache_read_usd_per_million", "cache_write_usd_per_million"},
                    "model.cost", {"input_usd_per_million", "output_usd_per_million"})
        for k, v in cost_raw.items():
            _require(_is_num(v) and float(v) >= 0.0, f"model.cost.{k} must be a non-negative number")
        model_norm["cost"] = {
            "input_usd_per_million": float(cost_raw["input_usd_per_million"]),
            "output_usd_per_million": float(cost_raw["output_usd_per_million"]),
            "cache_read_usd_per_million": float(cost_raw.get("cache_read_usd_per_million", 0.0)),
            "cache_write_usd_per_million": float(cost_raw.get("cache_write_usd_per_million", 0.0)),
        }
    raw_flags = doc.get("ief_feature_flags")
    flags_norm: dict[str, bool] = {}
    if raw_flags is not None:
        _require(isinstance(raw_flags, dict), "ief_feature_flags must be an object")
        for cid, enabled in raw_flags.items():
            _require(isinstance(cid, str) and cid in IEF_COMPONENTS, f"ief_feature_flags: unknown IEF component {cid!r}; available: {sorted(IEF_COMPONENTS)}")
            _require(isinstance(enabled, bool), f"ief_feature_flags.{cid} must be a boolean")
            flags_norm[cid] = enabled
    ief = normalize_ief_components(doc["ief_components"], doc["harness"], feature_flags=flags_norm if raw_flags is not None else None)

    tp = doc["tool_permissions"]
    _check_keys(tp, {"trusted", "read_only", "require_approval", "grants", "allow_network_tools", "shell_timeout_ms", "auto_approve_prompts"},
                "tool_permissions")
    _require(isinstance(tp, dict), "tool_permissions must be an object")
    trusted = tp.get("trusted", True)
    read_only = tp.get("read_only", False)
    _require(isinstance(trusted, bool), "tool_permissions.trusted must be a boolean")
    _require(isinstance(read_only, bool), "tool_permissions.read_only must be a boolean")
    req_appr = tp.get("require_approval", [])
    _require(isinstance(req_appr, list) and all(isinstance(x, str) and x in APPROVAL_ACTIONS for x in req_appr),
             f"tool_permissions.require_approval entries must be in {APPROVAL_ACTIONS}")
    grants_raw = tp.get("grants", [])
    _require(isinstance(grants_raw, list), "tool_permissions.grants must be a list")
    grants = []
    for i, g in enumerate(grants_raw):
        _check_keys(g, {"id", "action", "resources"}, f"tool_permissions.grants[{i}]", {"action", "resources"})
        _require(g["action"] in GRANT_ACTIONS, f"tool_permissions.grants[{i}].action must be one of {GRANT_ACTIONS}")
        _require(isinstance(g["resources"], list) and len(g["resources"]) > 0 and all(isinstance(r, str) and r for r in g["resources"]),
                 f"tool_permissions.grants[{i}].resources must be non-empty strings")
        grants.append({"id": g.get("id") or f"labgrant-{i}", "action": g["action"], "resources": list(g["resources"])})
    allow_net = tp.get("allow_network_tools", False)
    auto_approve = tp.get("auto_approve_prompts", True)
    _require(isinstance(allow_net, bool), "tool_permissions.allow_network_tools must be a boolean")
    _require(isinstance(auto_approve, bool), "tool_permissions.auto_approve_prompts must be a boolean")
    shell_timeout = tp.get("shell_timeout_ms", 30000)
    _require(_is_int(shell_timeout) and 1000 <= shell_timeout <= 600000, "tool_permissions.shell_timeout_ms must be in [1000, 600000]")
    tp_norm = {
        "trusted": trusted, "read_only": read_only, "require_approval": list(req_appr), "grants": grants,
        "allow_network_tools": allow_net, "shell_timeout_ms": shell_timeout, "auto_approve_prompts": auto_approve,
    }

    lim = doc["limits"]
    if is_velona:
        _check_keys(lim, {"max_steps", "max_execution_duration_s", "max_estimated_cost_usd", "max_requests", "max_tokens"},
                    "limits", {"max_steps", "max_execution_duration_s"})
        _require(lim.get("max_estimated_cost_usd") is None,
                 "velona experiments must use accounting.limits.max_cumulative_spend_inr instead of limits.max_estimated_cost_usd")
        max_cost_usd = None
    else:
        _check_keys(lim, {"max_steps", "max_execution_duration_s", "max_estimated_cost_usd", "max_requests", "max_tokens"},
                    "limits", {"max_steps", "max_execution_duration_s", "max_estimated_cost_usd"})
        _require(_is_num(lim["max_estimated_cost_usd"]) and lim["max_estimated_cost_usd"] > 0, "limits.max_estimated_cost_usd must be > 0")
        max_cost_usd = float(lim["max_estimated_cost_usd"])
    _require(_is_int(lim["max_steps"]) and 1 <= lim["max_steps"] <= 10000, "limits.max_steps must be an integer in [1, 10000]")
    _require(_is_num(lim["max_execution_duration_s"]) and 0.5 <= lim["max_execution_duration_s"] <= 86400, "limits.max_execution_duration_s must be in [0.5, 86400]")
    max_req = lim.get("max_requests", lim["max_steps"])
    _require(_is_int(max_req) and 1 <= max_req <= 100000, "limits.max_requests must be a positive integer")
    max_tok = lim.get("max_tokens")
    if max_tok is not None:
        _require(_is_int(max_tok) and max_tok >= 1, "limits.max_tokens must be null or a positive integer")
    limits_norm = {
        "max_steps": lim["max_steps"], "max_execution_duration_s": float(lim["max_execution_duration_s"]),
        "max_estimated_cost_usd": max_cost_usd, "max_requests": max_req, "max_tokens": max_tok,
    }

    reps = doc["repetitions"]
    _require(_is_int(reps) and 1 <= reps <= 1000, "repetitions must be an integer in [1, 1000]")
    _require(_is_int(doc["seed"]), "seed must be an integer")
    tasks = doc.get("tasks")
    if tasks is not None:
        _require(isinstance(tasks, list) and len(tasks) > 0 and all(isinstance(x, str) for x in tasks), "tasks must be a non-empty list of task ids")
        _require(len(set(tasks)) == len(tasks), "tasks must not contain duplicates")
    ev = doc["evaluation"]
    _check_keys(ev, {"grader", "criteria", "acceptance"}, "evaluation", {"grader", "criteria", "acceptance"})
    _require(ev["grader"] == "athelia.lab.grader.v1", "evaluation.grader must be athelia.lab.grader.v1")
    crit_raw = ev["criteria"]
    _require(isinstance(crit_raw, list) and len(crit_raw) > 0, "evaluation.criteria must be a non-empty list")
    criteria = []
    cids: set[str] = set()
    for i, c in enumerate(crit_raw):
        _check_keys(c, {"id", "type", "required"}, f"evaluation.criteria[{i}]", {"id", "type"})
        _require(isinstance(c["id"], str) and ID_RE.match(c["id"]), f"evaluation.criteria[{i}].id invalid")
        _require(c["id"] not in cids, f"duplicate evaluation criterion id {c['id']!r}")
        cids.add(c["id"])
        _require(c["type"] in SUPPORTED_CRITERIA, f"evaluation.criteria[{i}].type must be one of {sorted(SUPPORTED_CRITERIA)}")
        req = c.get("required", True)
        _require(isinstance(req, bool), f"evaluation.criteria[{i}].required must be a boolean")
        criteria.append({"id": c["id"], "type": c["type"], "required": req})
    acc_ev = ev["acceptance"]
    _check_keys(acc_ev, {"rule"}, "evaluation.acceptance", {"rule"})
    _require(acc_ev["rule"] in ACCEPTANCE_RULES, f"evaluation.acceptance.rule must be one of {ACCEPTANCE_RULES}")
    eval_norm = {"grader": ev["grader"], "criteria": criteria, "acceptance": {"rule": acc_ev["rule"]}}

    ret_raw = doc.get("retention") or {}
    _check_keys(ret_raw, set(DEFAULT_RETENTION), "retention")
    _require(isinstance(ret_raw, dict), "retention must be an object")
    ret = dict(DEFAULT_RETENTION)
    for k in ["keep_workspaces", "keep_artifacts", "store_prompt_text", "store_diff"]:
        if k in ret_raw:
            _require(isinstance(ret_raw[k], bool), f"retention.{k} must be a boolean")
            ret[k] = ret_raw[k]
    for k in ["max_string_chars", "max_artifact_bytes"]:
        if k in ret_raw:
            _require(_is_int(ret_raw[k]) and ret_raw[k] >= 256, f"retention.{k} must be an integer >= 256")
            ret[k] = ret_raw[k]

    return {
        "schema_version": EXPERIMENT_SCHEMA,
        "id": doc["id"],
        "version": doc["version"],
        "title": doc["title"],
        "description": doc.get("description", ""),
        "task_suite": doc["task_suite"],
        "task_suite_version": doc["task_suite_version"],
        "tasks": list(tasks) if tasks is not None else None,
        "repository_fixture_revision": doc["repository_fixture_revision"],
        "harness_revision": doc["harness_revision"],
        "harness": doc["harness"],
        "provider": provider_norm,
        "provider_routing": provider_routing_norm,
        "accounting": accounting_norm,
        "model": model_norm,
        "ief_components": ief,
        "ief_feature_flags": flags_norm,
        "tool_permissions": tp_norm,
        "limits": limits_norm,
        "repetitions": reps,
        "seed": doc["seed"],
        "evaluation": eval_norm,
        "retention": ret,
        "_meta_mode": mode_label(doc["harness"], ief),
    }


def normalize_experiment_for_storage(exp: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in exp.items() if not k.startswith("_")}


def resolve_experiment(doc: dict[str, Any], task_filter: list[str] | None = None, repetitions_override: int | None = None) -> dict[str, Any]:
    exp = normalize_experiment(doc)
    suite = load_suite(exp["task_suite"], exp["task_suite_version"])
    if exp["repository_fixture_revision"] != suite.doc["fixture_revision"]:
        raise ConfigError(
            f"repository_fixture_revision {exp['repository_fixture_revision']!r} does not match suite fixture_revision {suite.doc['fixture_revision']!r}"
        )
    req_fixture = exp["repository_fixture_revision"]
    multi_fixture = bool(suite.doc.get("multi_fixture", False))
    if req_fixture in suite.fixture_digests:
        fixture_root = suite.fixture_root(req_fixture)
        fixture_digest = suite.fixture_digests[req_fixture]
    elif multi_fixture:
        fixture_root = suite.fixture_root(next(iter(suite.doc["fixtures"])))
        fixture_digest = "multi:" + sha256_json({fid: suite.fixture_digests[fid] for fid in sorted(suite.fixture_digests)})
    else:
        raise ConfigError(f"suite {suite.name}@{suite.version} does not define fixture_revision {req_fixture!r}")
    # Every task fixture in the suite must be pinned and present (suite loader already verified digests).
    all_task_ids = [t["id"] for t in suite.doc["tasks"]]
    requested = exp["tasks"] if exp["tasks"] is not None else list(all_task_ids)
    for tid in requested:
        if tid not in suite.tasks_by_id:
            raise ConfigError(f"experiment references unknown task {tid!r} (suite tasks: {all_task_ids})")
    selected = list(requested)
    if task_filter:
        for tid in task_filter:
            if tid not in suite.tasks_by_id:
                raise ConfigError(f"--task {tid!r} not in suite {suite.name}@{suite.version} (available: {all_task_ids})")
            if tid not in selected:
                # Task explicitly selected on CLI must exist in suite; allow running a task not listed in experiment? No:
                raise ConfigError(f"--task {tid!r} is not enabled by experiment {exp['id']} (experiment tasks: {selected})")
        selected = [tid for tid in selected if tid in set(task_filter)]
        if not selected:
            raise ConfigError("no tasks selected after applying --task filter")
    reps = exp["repetitions"]
    if repetitions_override is not None:
        if not _is_int(repetitions_override) or repetitions_override < 1 or repetitions_override > 1000:
            raise ConfigError("--repetitions must be an integer in [1, 1000]")
        reps = repetitions_override
    effective = normalize_experiment({**normalize_experiment_for_storage(exp), "tasks": selected, "repetitions": reps})
    effective = {k: v for k, v in effective.items() if not k.startswith("_")}
    # Validate model context instruction paths exist in the fixture(s) (they become engine instructions in the workspace).
    for rel in effective["model"]["context"]["instructions"]:
        if multi_fixture and req_fixture not in suite.fixture_digests:
            for tid in selected:
                tfixture = suite.tasks_by_id[tid]["fixture"]
                if not (suite.fixture_root(tfixture) / rel).is_file():
                    raise ConfigError(f"model.context.instructions file missing from fixture {tfixture!r}: {rel}")
        elif not (fixture_root / rel).is_file():
            raise ConfigError(f"model.context.instructions file missing from fixture {req_fixture!r}: {rel}")
    # Validate required local assets
    for label, p in [("runtime plugin", RUNTIME_PLUGIN), ("IEF plugin", IEF_PLUGIN), ("scripted mock", SCRIPTED_MOCK)]:
        _require(p.is_file(), f"laboratory asset missing: {label} at {p}")
    plugin_info = {
        "runtime_plugin": {"path": "runtime/athelia/plugin/athelia-runtime.js", "sha256": sha256_file(RUNTIME_PLUGIN)},
        "ief_plugin": {"path": "runtime/athelia/lab/ief/athelia-ief.js", "sha256": sha256_file(IEF_PLUGIN)},
        "scripted_mock": {"path": "runtime/athelia/verify/scripted_mock.py", "sha256": sha256_file(SCRIPTED_MOCK)},
    }
    suite_snapshot = dict(suite.doc)
    fingerprint_payload = {
        "schema": "athelia.lab.fingerprint.v1",
        "lab_version": LAB_VERSION,
        "experiment": effective,
        "suite": {"name": suite.name, "version": suite.version, "digest": suite.digest, "fixture_revision": req_fixture, "fixture_digest": fixture_digest},
        "plugins": {"runtime_plugin_sha256": plugin_info["runtime_plugin"]["sha256"], "ief_plugin_sha256": plugin_info["ief_plugin"]["sha256"], "scripted_mock_sha256": plugin_info["scripted_mock"]["sha256"]},
        "result_format": RESULT_FORMAT,
    }
    config_fingerprint = sha256_json(fingerprint_payload)
    mode = mode_label(effective["harness"], effective["ief_components"])
    return {
        "experiment": effective,
        "source": {
            "lab_version": LAB_VERSION,
            "schema": effective["schema_version"],
        },
        "suite": suite_snapshot,
        "suite_digest": suite.digest,
        "fixture_digest": fixture_digest,
        "fixture_root": str(fixture_root),
        "fixture_roots": {fid: str(suite.fixture_root(fid)) for fid in suite.fixture_digests},
        "tasks": [suite.tasks_by_id[tid] for tid in selected],
        "mode": mode,
        "plugins": plugin_info,
        "config_fingerprint": config_fingerprint,
        "fingerprint_payload": fingerprint_payload,
        "requested_task_filter": task_filter or None,
        "repetitions_override": repetitions_override,
    }


LIVE_AUTHORIZATION_ENV = "ATHELIA_LAB_ALLOW_LIVE"


def ensure_provider_authorized(experiment: dict[str, Any]) -> None:
    """Fail closed for live providers unless a separate authorization gate and credentials are present.

    Offline loopback mock runs need no gate. Live openai-compatible providers are only allowed when
    the operator explicitly sets ATHELIA_LAB_ALLOW_LIVE=1 after separate authorization and provides
    the configured credential environment variable. Credential values are never written to configs,
    results, logs or artifacts (engine config uses OpenCode's {env:VAR} substitution).
    """
    provider = experiment.get("provider") or {}
    if provider.get("id") == "mock":
        return
    if os.environ.get(LIVE_AUTHORIZATION_ENV) != "1":
        raise ConfigError(
            "live provider execution is disabled in this build: separate authorization is required "
            f"(set {LIVE_AUTHORIZATION_ENV}=1 only after explicit authorization; offline mock runs do not need this)"
        )
    if provider.get("id") == VELONA_PROVIDER_ID:
        if os.environ.get(VELONA_LIVE_AUTHORIZATION_ENV) != "1":
            raise ConfigError(
                "Velona paid execution is disabled until explicitly authorized: set "
                f"{VELONA_LIVE_AUTHORIZATION_ENV}=1 only after founder approval of the readiness report and budget ceiling"
            )
        _require(isinstance(experiment.get("accounting"), dict), "velona execution requires normalized INR accounting configuration")
    key_env = provider.get("api_key_env")
    if not key_env or not os.environ.get(key_env):
        raise ConfigError(f"live provider credentials missing: environment variable {key_env!r} is not set")


def find_experiment_file(name_or_path: str) -> Path:
    p = Path(name_or_path)
    if p.is_file():
        return p.resolve()
    # Direct filename under experiments dir
    cand = EXPERIMENTS_DIR / name_or_path
    if cand.is_file():
        return cand.resolve()
    if not name_or_path.endswith(".json"):
        cand = EXPERIMENTS_DIR / (name_or_path + ".json")
        if cand.is_file():
            return cand.resolve()
    # Match by experiment id
    for f in sorted(EXPERIMENTS_DIR.glob("*.json")):
        try:
            doc = read_json(f)
        except Exception:
            continue
        if isinstance(doc, dict) and doc.get("id") == name_or_path:
            return f.resolve()
    raise ConfigError(f"experiment not found: {name_or_path!r} (looked for a file path, {EXPERIMENTS_DIR} entry, and matching experiment id)")


def load_experiment_document(name_or_path: str) -> tuple[Path, dict[str, Any]]:
    path = find_experiment_file(name_or_path)
    try:
        doc = read_json(path)
    except Exception as e:
        raise ConfigError(f"could not read experiment {path}: {e}") from e
    if not isinstance(doc, dict):
        raise ConfigError(f"experiment {path} must be a JSON object")
    return path, doc


def list_experiments() -> list[dict[str, Any]]:
    out = []
    for f in sorted(EXPERIMENTS_DIR.glob("*.json")):
        try:
            doc = read_json(f)
            exp = normalize_experiment(doc)
            suite = load_suite(exp["task_suite"], exp["task_suite_version"])
            out.append({
                "id": exp["id"], "version": exp["version"], "title": exp["title"], "mode": exp["_meta_mode"],
                "harness": exp["harness"], "ief_components": [c["id"] for c in exp["ief_components"]],
                "ief_feature_flags": exp.get("ief_feature_flags", {}),
                "provider_routing": exp.get("provider_routing"),
                "accounting_currency": (exp.get("accounting") or {}).get("currency") if isinstance(exp.get("accounting"), dict) else None,
                "tasks": exp["tasks"] if exp["tasks"] is not None else [t["id"] for t in suite.doc["tasks"]],
                "task_suite": f"{exp['task_suite']}@{exp['task_suite_version']}", "repetitions": exp["repetitions"],
                "seed": exp["seed"], "path": str(f),
            })
        except ConfigError as e:
            out.append({"id": f.stem, "error": str(e), "path": str(f)})
        except Exception as e:
            out.append({"id": f.stem, "error": str(e), "path": str(f)})
    return out


def list_tasks(suite_name: str | None = None) -> list[dict[str, Any]]:
    suites = [load_suite(suite_name)] if suite_name else all_suites()
    out = []
    for s in suites:
        for t in s.doc["tasks"]:
            out.append({
                "suite": s.name, "suite_version": s.version, "id": t["id"], "version": t["version"],
                "title": t["title"], "fixture": t["fixture"], "fixture_revision": s.doc["fixture_revision"],
                "acceptance_command": t["acceptance"]["command"], "required_changed_paths": t["acceptance"].get("required_changed_paths", []),
                "prompt": t["prompt"],
            })
    return out
