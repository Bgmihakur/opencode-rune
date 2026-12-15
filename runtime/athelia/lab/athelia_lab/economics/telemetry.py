"""Request/tool/task telemetry analyzer for ATH-ELIA-ECON-01.

Consumes Athelia lab run directories (run.json + trials + retained journal artifacts) and
benchmark aggregate JSON files. Never invents missing measurements: unavailable timings, retry
information, provider-reported costs and token fields are emitted as explicit unavailable/null
states with reasons. All records produced from the offline scripted mock are classified as
measured offline-mock laboratory telemetry (synthetic provider), not live provider economics.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import ANALYSIS_SCHEMA, REQUEST_SCHEMA, TASK_SCHEMA, TOOL_SCHEMA
from .pricing import PricingError, PricingRegistry, normalize_token_usage
from .stats import BOOTSTRAP_SAMPLES, BOOTSTRAP_SEED, percentile, ratio_metric, summary_stats

BENCH_RUN_SCHEMA = "athelia.bench.run.v1"
MEASURED_OFFLINE = "measured_offline_mock"
TOKEN_ESTIMATE_CHARS_PER_TOKEN = 4
VERIFICATION_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:python\d*\s+-m\s+(?:unittest|pytest)|pytest|py\.test|unittest|"
    r"npm\s+(?:run\s+)?test|yarn\s+test|pnpm\s+test|npx\s+(?:jest|vitest|mocha)|jest|vitest|"
    r"cargo\s+test|go\s+test|mvn\s+(?:-\S+\s+)*test|gradle\s+test|gradlew\s+test|ctest|make\s+test|"
    r"node\s+--test|deno\s+test|bun\s+test|dotnet\s+test|rspec|phpunit|mix\s+test)\b"
)


class TelemetryError(ValueError):
    pass


# ------------------------------------------------------------------------------------------------
# Small helpers
# ------------------------------------------------------------------------------------------------
def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _iso_from_ms(ms: Any) -> str | None:
    if not _is_num(ms):
        return None
    try:
        return datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        return None


def _iso_to_ms(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    except Exception:
        return None


def _model_ref(provider: Any, model: Any, revision: Any) -> str:
    base = "/".join(str(x) for x in (provider, model) if x)
    if not base:
        return "unavailable"
    return base + (f"@{revision}" if revision else "")


def _unavailable(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "unavailable", "reason": reason, "value": None, **extra}


def _measured(value: Any, **extra: Any) -> dict[str, Any]:
    return {"status": "measured", "value": value, **extra}


def _ratio_or_undefined(numerator: Any, denominator: Any, zero_reason: str) -> dict[str, Any]:
    return ratio_metric(numerator, denominator, zero_reason=zero_reason)


# ------------------------------------------------------------------------------------------------
# Source loading
# ------------------------------------------------------------------------------------------------
def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    out = []
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _benchmark_categories() -> dict[str, str]:
    """Optional mapping from benchmark task id to category (from bundled manifest)."""
    manifest = Path(__file__).resolve().parents[2] / "benchmarks" / "manifest.json"
    if not manifest.is_file():
        manifest = Path(__file__).resolve().parents[2] / "benchmarks" / "benchmark-manifest.json"
    mapping: dict[str, str] = {}
    try:
        if manifest.is_file():
            doc = _read_json(manifest)
            for t in doc.get("tasks") or []:
                if isinstance(t, dict) and isinstance(t.get("id"), str) and isinstance(t.get("category"), str):
                    mapping[t["id"]] = t["category"]
    except Exception:
        pass
    return mapping


def _resolve_lab_input(ref: str, runs_dir: Path | None) -> Path | None:
    p = Path(ref)
    if (p / "run.json").is_file():
        return p.resolve()
    if p.is_file():
        return None
    if runs_dir is not None and (runs_dir / ref / "run.json").is_file():
        return (runs_dir / ref).resolve()
    if runs_dir is not None and runs_dir.is_dir():
        matches = [d for d in sorted(runs_dir.iterdir()) if d.is_dir() and d.name.startswith(ref) and (d / "run.json").is_file()]
        if len(matches) == 1:
            return matches[0].resolve()
    return None


def load_sources(inputs: list[str], runs_dir: Path | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Load inputs into normalized raw sources: (sources_meta, trial_contexts, skipped)."""
    sources_meta: list[dict[str, Any]] = []
    trial_contexts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    cat_map = _benchmark_categories()
    for ref in inputs:
        lab_dir = None
        if Path(ref).is_file():
            file_path = Path(ref).resolve()
            try:
                doc = _read_json(file_path)
            except Exception as e:
                raise TelemetryError(f"cannot parse input {ref!r}: {e}") from e
            if isinstance(doc, dict) and doc.get("schema_version") == BENCH_RUN_SCHEMA:
                src_id = f"bench:{doc.get('run_id') or file_path.stem}"
                sources_meta.append({
                    "source_id": src_id, "kind": "benchmark_aggregate", "path": str(file_path),
                    "run_id": doc.get("run_id"), "profile": doc.get("profile"),
                    "benchmark": doc.get("benchmark"), "config": doc.get("config"),
                    "evidence_scope": doc.get("evidence_scope"),
                    "sha256": hashlib.sha256(file_path.read_bytes()).hexdigest(),
                })
                for tr in doc.get("task_results") or []:
                    if not isinstance(tr, dict):
                        continue
                    task_id = tr.get("task_id") or "unknown"
                    tid = tr.get("trial_id")
                    trial = None
                    trial_path = None
                    lrd = tr.get("lab_run_dir")
                    if isinstance(lrd, str) and lrd:
                        cand = Path(lrd)
                        if tid:
                            tp = cand / "trials" / tid / "trial.json"
                            if tp.is_file():
                                trial_path = tp
                                try:
                                    trial = _read_json(tp)
                                except Exception:
                                    trial = None
                    if trial is None:
                        # Minimal fallback from aggregate fields only; request/tool telemetry unavailable.
                        trial = {
                            "trial_id": tid or f"{task_id}-unknown",
                            "task_id": task_id,
                            "task_version": "unknown",
                            "mode": (doc.get("config") or {}).get("harness") or "unknown",
                            "harness": (doc.get("config") or {}).get("harness"),
                            "ief_components": [],
                            "classification": tr.get("lab_classification") or tr.get("failure_classification") or "unknown",
                            "failure_category": tr.get("lab_failure_category") or "unknown",
                            "completed": True,
                            "duration_ms": tr.get("duration_ms"),
                            "started_at": None, "completed_at": None,
                            "acceptance": {"passed": bool(tr.get("lab_acceptance_passed")), "ran": False, "duration_ms": None},
                            "evaluation": {"passed": bool(tr.get("lab_evaluation_passed"))},
                            "verification": {"runtime_enabled": False, "runtime_task_state": None},
                            "execution": {},
                            "measurements": {},
                            "artifacts": {},
                            "_benchmark_fallback": {
                                "benchmark_passed": bool(tr.get("benchmark_passed")),
                                "cost_usd": tr.get("cost_usd"),
                                "duration_ms": tr.get("duration_ms"),
                                "classification": tr.get("lab_classification"),
                                "task_result": tr,
                            },
                        }
                    trial_contexts.append({
                        "source_id": src_id, "source_kind": "benchmark_aggregate", "source_path": str(file_path),
                        "trial": trial, "trial_dir": trial_path.parent if trial_path else None,
                        "experiment": {"id": doc.get("run_id"), "version": doc.get("profile")},
                        "experiment_doc": {"id": doc.get("run_id"), "version": doc.get("profile"),
                                           "provider": {"id": (doc.get("config") or {}).get("provider"),
                                                        "route": (doc.get("config") or {}).get("route")}},
                        "run_id": doc.get("run_id"),
                        "task_class": tr.get("category") or cat_map.get(task_id) or f"task:{task_id}",
                        "benchmark_task": {k: tr.get(k) for k in ("category", "language", "difficulty", "expected_outcome", "benchmark_passed", "check_summary", "rubric")},
                        "architecture": f"benchmark:{(doc.get('config') or {}).get('harness') or 'unknown'}",
                    })
                continue
            raise TelemetryError(f"unsupported input file {ref!r}: expected an athelia.bench.run.v1 aggregate JSON or a lab run directory")
        lab_dir = _resolve_lab_input(ref, runs_dir)
        if lab_dir is None:
            raise TelemetryError(f"input not found or not a lab run directory / benchmark aggregate file: {ref!r}")
        run_doc = _read_json(lab_dir / "run.json")
        run_id = run_doc.get("run_id") or lab_dir.name
        exp = run_doc.get("experiment") or {}
        src_id = f"lab:{run_id}"
        sources_meta.append({
            "source_id": src_id, "kind": "lab_run", "path": str(lab_dir), "run_id": run_id,
            "experiment_id": exp.get("id"), "experiment_version": exp.get("version"),
            "mode": run_doc.get("mode"), "harness": exp.get("harness"),
            "ief_components": [c["id"] for c in exp.get("ief_components", []) if isinstance(c, dict)],
            "config_fingerprint": run_doc.get("config_fingerprint"),
            "offline_mock_only": True,
            "sha256_run_json": hashlib.sha256((lab_dir / "run.json").read_bytes()).hexdigest(),
        })
        for p in run_doc.get("plan") or []:
            tid = p.get("trial_id")
            if not tid:
                continue
            tp = lab_dir / "trials" / tid / "trial.json"
            if not tp.is_file():
                skipped.append({"source_id": src_id, "trial_id": tid, "reason": "trial_not_completed_or_missing"})
                continue
            try:
                trial = _read_json(tp)
            except Exception as e:
                skipped.append({"source_id": src_id, "trial_id": tid, "reason": f"trial_parse_error:{e}"})
                continue
            if not isinstance(trial, dict) or trial.get("classification") not in (
                "success", "failed_verification", "interrupted", "budget_exhausted", "tool_failure", "agent_error", "infra_error"
            ):
                skipped.append({"source_id": src_id, "trial_id": tid, "reason": "unrecognized_trial_record"})
                continue
            trial_dir = tp.parent
            trials = [trial]
            if trial.get("schema_version") != "athelia.lab.trial.v1":
                skipped.append({"source_id": src_id, "trial_id": tid, "reason": "unrecognized_trial_schema"})
                continue
            task_id = trial.get("task_id") or "unknown"
            for t in trials:
                trial_contexts.append({
                    "source_id": src_id, "source_kind": "lab_run", "source_path": str(lab_dir),
                    "trial": t, "trial_dir": trial_dir,
                    "experiment": {"id": exp.get("id"), "version": exp.get("version")},
                    "experiment_doc": exp, "run_id": run_id,
                    "task_class": cat_map.get(task_id, f"suite:{t.get('suite', {}).get('name', 'unknown') if isinstance(t.get('suite'), dict) else 'unknown'}/{task_id}"),
                    "benchmark_task": None,
                    "architecture": run_doc.get("mode") or exp.get("harness") or "unknown",
                })
    if not trial_contexts and not sources_meta:
        raise TelemetryError("no inputs provided")
    return sources_meta, trial_contexts, skipped


# ------------------------------------------------------------------------------------------------
# Request records
# ------------------------------------------------------------------------------------------------
def _find_journal_events(trial: dict[str, Any], trial_dir: Path | None) -> list[dict[str, Any]]:
    ev = ((trial.get("measurements") or {}).get("inference_telemetry"))
    if isinstance(ev, list) and ev:
        return [e for e in ev if isinstance(e, dict)]
    if trial_dir is not None:
        events = _load_jsonl(trial_dir / "artifacts" / "journal.jsonl")
        found = [e for e in events if str(e.get("event", "")).startswith("inference.request.")]
        if found:
            return found
    return []


def _request_meta_defaults(trial: dict[str, Any], experiment_doc: dict[str, Any]) -> dict[str, Any]:
    exp = experiment_doc or {}
    prov = exp.get("provider") if isinstance(exp.get("provider"), dict) else {}
    model = exp.get("model") if isinstance(exp.get("model"), dict) else {}
    return {
        "provider": prov.get("id"), "route": prov.get("route"),
        "modelId": model.get("id"), "modelRevision": model.get("revision"),
        "modelVariant": model.get("variant"),
        "reasoningConfig": model.get("reasoning"),
        "harness": exp.get("harness"), "experimentId": exp.get("id"), "experimentVersion": exp.get("version"),
    }


def _normalize_service_tokens(raw_tokens: Any) -> dict[str, Any]:
    return normalize_token_usage(raw_tokens)


def _independent_cost_for(
    registry: PricingRegistry | None, entry_override: dict[str, Any] | None,
    provider: str | None, route: str | None, model: str | None, revision: str | None,
    tokens_normalized: dict[str, Any], *, timestamp_iso: str | None, period_tokens_before: int | None,
) -> dict[str, Any]:
    if registry is None:
        return {
            "status": "unavailable", "reason": "pricing_registry_not_configured", "pricing_entry_id": None,
            "pricing_version": None, "pricing_status": None, "price_verified": None, "currency": None,
            "calculated_cost_usd": None, "lookup": {"status": "unavailable", "reason": "no_registry"},
        }
    if tokens_normalized.get("status") != "ok":
        lookup = {"status": "skipped", "reason": "token_usage_unavailable"}
        entry_id = entry_override["id"] if entry_override else None
        return {
            "status": "unavailable", "reason": "token_usage_unavailable", "pricing_entry_id": entry_id,
            "pricing_version": registry.version_for(entry_id) if entry_id in registry.by_id else None,
            "pricing_status": entry_override["status"] if entry_override else None,
            "price_verified": (entry_override["status"] == "verified") if entry_override else None,
            "currency": entry_override["currency"] if entry_override else None,
            "calculated_cost_usd": None, "lookup": lookup,
        }
    if entry_override is not None:
        entry, lookup = entry_override, {"status": "matched", "reason": "explicit_pricing_entry_override"}
    else:
        entry, lookup = registry.lookup(provider, route, model, revision, timestamp_utc=timestamp_iso)
    if entry is None:
        return {
            "status": "unavailable", "reason": lookup.get("reason", "no_matching_pricing_entry"),
            "pricing_entry_id": None, "pricing_version": None, "pricing_status": None, "price_verified": None,
            "currency": None, "calculated_cost_usd": None, "lookup": lookup,
        }
    ctx: dict[str, Any] = {}
    if timestamp_iso is not None:
        ctx["timestamp_utc"] = timestamp_iso
    if period_tokens_before is not None:
        ctx["period_tokens_before"] = int(period_tokens_before)
    calc = registry.calculate(entry, tokens_normalized, billing_context=ctx, already_normalized=True)
    out = dict(calc)
    out["lookup"] = lookup
    return out


def _base_request_record(ctx: dict[str, Any], sequence: int, **overrides: Any) -> dict[str, Any]:
    trial = ctx["trial"]
    rec: dict[str, Any] = {
        "schema_version": REQUEST_SCHEMA,
        "record_type": "request",
        "data_classification": MEASURED_OFFLINE,
        "source_id": ctx["source_id"],
        "run_id": ctx["run_id"],
        "trial_id": trial.get("trial_id"),
        "task_id": trial.get("task_id"),
        "task_class": ctx["task_class"],
        "experiment_id": ctx["experiment"].get("id"),
        "experiment_version": ctx["experiment"].get("version"),
        "architecture": ctx["architecture"],
        "harness": (trial.get("harness") or ctx["experiment_doc"].get("harness")),
        "sequence": sequence,
    }
    rec.update(overrides)
    return rec


def _make_request_record(
    ctx: dict[str, Any], registry: PricingRegistry | None, entry_override: dict[str, Any] | None,
    *, sequence: int, provider: str | None, route: str | None, model: str | None, revision: str | None,
    reasoning_config: Any, request_id: Any, logical_step_id: Any, physical_attempt_id: Any,
    attempt_number: Any, retry_count: Any, raw_tokens: Any, ttft_ms: Any, total_latency_ms: Any,
    generation_ms: Any, throughput: Any, throughput_basis: Any, finish_reason: Any, raw_finish_reason: Any,
    status: str, error_classification: Any, error_detail: dict[str, Any] | None,
    engine_cost_usd: Any, provider_reported_cost_usd: Any, started_at_ms: Any, first_token_at_ms: Any,
    ended_at_ms: Any, telemetry_source: str, telemetry_available: dict[str, bool],
    timestamp_iso: str | None, period_tokens_before: int | None, extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = _normalize_service_tokens(raw_tokens)
    indep = _independent_cost_for(
        registry, entry_override, provider, route, model, revision, normalized,
        timestamp_iso=timestamp_iso, period_tokens_before=period_tokens_before,
    )
    engine_num = float(engine_cost_usd) if _is_num(engine_cost_usd) else None
    indep_num = indep.get("calculated_cost_usd") if indep.get("status") == "ok" else None
    indep_num = float(indep_num) if _is_num(indep_num) else None
    if engine_num is not None and indep_num is not None:
        delta = indep_num - engine_num
        reconciliation = {
            "status": "reconciled" if abs(delta) <= 1e-9 else "mismatch",
            "engine_usd": engine_num, "independent_usd": indep_num, "delta_usd": delta,
            "abs_delta_usd": abs(delta),
            "note": "engine cost is the offline mock engine's computed cost; independent cost uses the configured pricing registry fixture",
        }
    elif engine_num is not None or indep_num is not None:
        reconciliation = {"status": "partial", "engine_usd": engine_num, "independent_usd": indep_num, "delta_usd": None, "abs_delta_usd": None}
    else:
        reconciliation = {"status": "unavailable", "engine_usd": None, "independent_usd": None, "delta_usd": None, "abs_delta_usd": None,
                          "reason": "neither_engine_nor_independent_cost_available"}
    if _is_num(provider_reported_cost_usd):
        prov_cost = _measured(float(provider_reported_cost_usd), source="provider_reported_in_telemetry_event")
    else:
        prov_cost = _unavailable("provider_reported_cost_unavailable_in_engine_event")

    token_fields = ("fresh_input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")
    tokens_complete = normalized.get("status") == "ok"
    fresh = normalized.get("fresh_input_tokens")
    cached = normalized.get("cached_input_tokens")
    cache_hit_rate = (cached / (cached + fresh)) if (_is_int(fresh) and _is_int(cached) and (fresh + cached) > 0) else None
    rec = _base_request_record(
        ctx, sequence,
        request_id=request_id,
        request_id_status=_measured(request_id) if isinstance(request_id, str) and request_id else _unavailable("request_id_not_provided_by_engine"),
        logical_step_id=logical_step_id,
        physical_attempt_id=physical_attempt_id,
        attempt_number=attempt_number if _is_int(attempt_number) else None,
        retry_count=retry_count if _is_int(retry_count) else None,
        provider=provider, route=route, model=model, model_id=model, model_revision=revision,
        model_ref=_model_ref(provider, model, revision),
        reasoning_config=reasoning_config,
        reasoning_config_status=_measured(reasoning_config) if reasoning_config is not None else _unavailable("reasoning_config_unavailable"),
        # canonical tokens (double-count guarded)
        fresh_input_tokens=fresh,
        cached_input_tokens=cached,
        cache_write_tokens=normalized.get("cache_write_tokens"),
        output_tokens=normalized.get("output_tokens"),
        reasoning_tokens=normalized.get("reasoning_tokens"),
        total_tokens=normalized.get("computed_total_tokens"),
        billable_tokens=normalized.get("billable_tokens"),
        tokens_status="measured" if tokens_complete else "unavailable",
        tokens_unavailable_reason=None if tokens_complete else normalized.get("reason"),
        tokens_normalization=normalized,
        provider_reported_cost=prov_cost,
        provider_reported_cost_usd=None if prov_cost["status"] != "measured" else prov_cost["value"],
        engine_computed_cost=(
            _measured(engine_num, source="engine_ledger_cost", note="offline mock engine computed cost")
            if engine_num is not None else _unavailable("engine_did_not_report_cost_for_this_attempt")
        ),
        engine_computed_cost_usd=engine_num,
        independently_calculated_cost=indep,
        independently_calculated_cost_usd=indep_num,
        pricing_entry_id=indep.get("pricing_entry_id"),
        pricing_version=indep.get("pricing_version"),
        pricing_status=indep.get("pricing_status"),
        price_verified=indep.get("price_verified"),
        cost_reconciliation=reconciliation,
        cost_for_accounting=(
            {"status": "available", "usd": indep_num, "source": "independent_calculation"}
            if indep_num is not None else (
                {"status": "available", "usd": engine_num, "source": "engine_computed_fallback"}
                if engine_num is not None else {"status": "unavailable", "usd": None, "source": None, "reason": "no_cost_available_for_request"}
            )
        ),
        ttft_ms=float(ttft_ms) if _is_num(ttft_ms) else None,
        ttft_status=_measured(float(ttft_ms)) if _is_num(ttft_ms) else _unavailable("first_token_event_or_timing_unavailable"),
        total_latency_ms=float(total_latency_ms) if _is_num(total_latency_ms) else None,
        total_latency_status=_measured(float(total_latency_ms)) if _is_num(total_latency_ms) else _unavailable("request_completion_timing_unavailable"),
        generation_ms=float(generation_ms) if _is_num(generation_ms) else None,
        generation_throughput_tokens_per_second=float(throughput) if _is_num(throughput) else None,
        throughput_basis=throughput_basis,
        throughput_status=_measured(float(throughput)) if _is_num(throughput) else _unavailable("generation_throughput_unavailable"),
        finish_reason=finish_reason,
        raw_finish_reason=raw_finish_reason,
        status=status,
        error_classification=error_classification,
        error_detail=error_detail,
        retry=(
            {"attempt_number": attempt_number, "retry_count": retry_count, "retry_observed": (retry_count or 0) > 0 if _is_int(retry_count) else None,
             "status": "measured" if (_is_int(attempt_number) or _is_int(retry_count)) else "unavailable"}
        ),
        cache={
            "cached_input_tokens": cached, "cache_write_tokens": normalized.get("cache_write_tokens"),
            "input_tokens_total": (fresh + cached) if (_is_int(fresh) and _is_int(cached)) else None,
            "cache_hit_rate_of_input_tokens": cache_hit_rate,
            "cache_hit_rate_status": _measured(cache_hit_rate) if cache_hit_rate is not None else _unavailable("no_input_tokens_reported"),
            "cache_write_observed": (normalized.get("cache_write_tokens") or 0) > 0 if _is_int(normalized.get("cache_write_tokens")) else None,
            "billing_note": "cached input and cache-write tokens are billed separately and never double-counted in canonical input totals",
        },
        period_tokens_before_for_tiering=period_tokens_before,
        started_at_ms=started_at_ms if _is_num(started_at_ms) else None,
        first_token_at_ms=first_token_at_ms if _is_num(first_token_at_ms) else None,
        ended_at_ms=ended_at_ms if _is_num(ended_at_ms) else None,
        telemetry_source=telemetry_source,
        telemetry_available=telemetry_available,
        token_field_completeness={k: normalized.get(k) is not None for k in token_fields},
    )
    if extra:
        rec.update(extra)
    return rec


def _build_requests_from_events(
    ctx: dict[str, Any], events: list[dict[str, Any]], registry: PricingRegistry | None, entry_override: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    trial = ctx["trial"]
    defaults = _request_meta_defaults(trial, ctx["experiment_doc"])
    groups: list[dict[str, Any]] = []
    index_by_id: dict[str, int] = {}
    for ev in events:
        event = ev.get("event")
        aid = ev.get("physicalAttemptId") or ev.get("logicalStepId") or f"seq-{len(groups)}"
        if aid not in index_by_id:
            index_by_id[aid] = len(groups)
            groups.append({"physicalAttemptId": aid, "events": [], "started": None, "first_token": None, "completed": None, "failed": None})
        g = groups[index_by_id[aid]]
        g["events"].append(ev)
        if event == "inference.request.started":
            g["started"] = ev
        elif event == "inference.request.first_token":
            g["first_token"] = ev
        elif event == "inference.request.completed":
            g["completed"] = ev
        elif event == "inference.request.failed":
            g["failed"] = ev
    records: list[dict[str, Any]] = []
    cumulative_tokens = 0
    trial_start_iso = trial.get("started_at")
    for seq, g in enumerate(groups):
        started = g["started"] or {}
        first_tok = g["first_token"] or {}
        terminal = g["completed"] or g["failed"] or {}
        any_ev = g["events"][0]
        src = "inference_events_v0.2.0"
        provider = terminal.get("provider") or started.get("provider") or defaults.get("provider")
        route = terminal.get("route") or started.get("route") or defaults.get("route")
        model = terminal.get("modelId") or started.get("modelId") or defaults.get("modelId")
        revision = terminal.get("modelRevision") or started.get("modelRevision") or defaults.get("modelRevision")
        reasoning_cfg = terminal.get("reasoningConfig") or started.get("reasoningConfig") or defaults.get("reasoningConfig")
        logical_id = terminal.get("logicalStepId") or started.get("logicalStepId") or any_ev.get("logicalStepId")
        physical_id = terminal.get("physicalAttemptId") or started.get("physicalAttemptId") or any_ev.get("physicalAttemptId")
        attempt_no = terminal.get("attemptNumber") if terminal.get("attemptNumber") is not None else started.get("attemptNumber")
        retry_count = terminal.get("retryCount") if terminal.get("retryCount") is not None else started.get("retryCount")
        started_at_ms = terminal.get("startedAt") or started.get("startedAt")
        ended_at_ms = terminal.get("endedAt")
        ts_ms = terminal.get("ts") or any_ev.get("ts")
        ts_iso = _iso_from_ms(ts_ms) or _iso_from_ms(started_at_ms) or trial_start_iso
        raw_tokens = terminal.get("tokens") if g["completed"] is not None else None
        if g["completed"] is not None:
            status = "completed"
            error_classification = None
            error_detail = None
        elif g["failed"] is not None:
            status = terminal.get("status") or "failed"
            error_classification = terminal.get("errorClassification") or terminal.get("errorType") or "unknown_error"
            error_detail = {
                "classification": error_classification, "type": terminal.get("errorType"),
                "status_code": terminal.get("errorStatus"), "message": terminal.get("errorMessage"),
                "reason": terminal.get("errorReason"), "retry_decision": terminal.get("retryDecision"),
            }
        else:
            status = "incomplete_in_flight"
            error_classification = "incomplete_no_terminal_event"
            error_detail = {"classification": error_classification, "note": "no inference.request.completed or .failed event observed"}
        ttft = terminal.get("ttftMs") if _is_num(terminal.get("ttftMs")) else first_tok.get("ttftMs")
        if ttft is None and _is_num(started_at_ms) and _is_num(first_tok.get("firstTokenAt")):
            ttft = float(first_tok["firstTokenAt"]) - float(started_at_ms)
        total_latency = terminal.get("totalLatencyMs")
        if total_latency is None and _is_num(started_at_ms) and _is_num(ended_at_ms):
            total_latency = float(ended_at_ms) - float(started_at_ms)
        throughput = terminal.get("generationThroughputTokensPerSecond")
        prov_cost_raw = terminal.get("providerReportedCostUsd")
        project_extra = {
            "telemetry_context_available": bool(terminal.get("telemetryContextAvailable") or started.get("telemetryContextAvailable")),
            "telemetry_context_source": "policy.telemetry" if (terminal.get("telemetryContextAvailable") or started.get("telemetryContextAvailable")) else "unavailable",
            "agent": terminal.get("agent") or started.get("agent"),
            "session_id": terminal.get("sessionID") or started.get("sessionID"),
            "task_id_runtime": terminal.get("taskID") or started.get("taskID"),
            "model_variant": (terminal.get("model") or started.get("model") or {}).get("variant") if isinstance(terminal.get("model") or started.get("model"), dict) else None,
        }
        rec = _make_request_record(
            ctx, registry, entry_override, sequence=seq,
            provider=provider, route=route, model=model, revision=revision, reasoning_config=reasoning_cfg,
            request_id=terminal.get("requestId") or started.get("requestId"),
            logical_step_id=logical_id, physical_attempt_id=physical_id,
            attempt_number=attempt_no, retry_count=retry_count,
            raw_tokens=raw_tokens, ttft_ms=ttft, total_latency_ms=total_latency,
            generation_ms=terminal.get("generationMs"), throughput=throughput,
            throughput_basis=terminal.get("throughputBasis") or "(outputTokens + reasoningTokens) / generationSeconds [firstToken..ended]",
            finish_reason=terminal.get("finish") if g["completed"] is not None else (terminal.get("finish") or "error"),
            raw_finish_reason=terminal.get("rawFinish"),
            status=status, error_classification=error_classification, error_detail=error_detail,
            engine_cost_usd=terminal.get("costEngineUsd"),
            provider_reported_cost_usd=prov_cost_raw,
            started_at_ms=started_at_ms, first_token_at_ms=first_tok.get("firstTokenAt"), ended_at_ms=ended_at_ms,
            telemetry_source=src,
            telemetry_available={"lifecycle_events": True, "timing": ttft is not None or total_latency is not None,
                                "retry": _is_int(retry_count), "error": g["failed"] is not None, "tokens": raw_tokens is not None},
            timestamp_iso=ts_iso, period_tokens_before=cumulative_tokens, extra=project_extra,
        )
        bt = rec.get("billable_tokens")
        if _is_int(bt):
            cumulative_tokens += bt
        records.append(rec)
    return records


def _build_fallback_requests(
    ctx: dict[str, Any], registry: PricingRegistry | None, entry_override: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], str | None]:
    trial = ctx["trial"]
    m = trial.get("measurements") or {}
    defaults = _request_meta_defaults(trial, ctx["experiment_doc"])
    runtime_usage = m.get("runtime_usage") if isinstance(m.get("runtime_usage"), list) else []
    model_steps = m.get("model_steps") if isinstance(m.get("model_steps"), list) else []
    trial_start_iso = trial.get("started_at")
    records: list[dict[str, Any]] = []
    cumulative = 0
    if runtime_usage:
        for seq, u in enumerate(runtime_usage):
            if not isinstance(u, dict):
                continue
            raw_tokens = {
                "fresh_input_tokens": u.get("freshInput") if _is_int(u.get("freshInput")) else u.get("inputTokens"),
                "cached_input_tokens": u.get("cachedInput") if _is_int(u.get("cachedInput")) else u.get("cacheReadTokens"),
                "cache_write_tokens": u.get("cacheWriteTokens"),
                "output_tokens": u.get("outputTokens"),
                "reasoning_tokens": u.get("reasoningTokens"),
            }
            model_ref = str(u.get("modelRef") or "")
            provider = defaults.get("provider")
            model = defaults.get("modelId")
            if isinstance(u.get("model"), dict):
                provider = u["model"].get("providerID") or provider
                model = u["model"].get("id") or model
            rec = _make_request_record(
                ctx, registry, entry_override, sequence=seq,
                provider=provider, route=defaults.get("route"), model=model, revision=defaults.get("modelRevision"),
                reasoning_config=defaults.get("reasoningConfig"), request_id=None,
                logical_step_id=u.get("assistantMessageID"), physical_attempt_id=None,
                attempt_number=None, retry_count=None, raw_tokens=raw_tokens,
                ttft_ms=None, total_latency_ms=None, generation_ms=None, throughput=None, throughput_basis=None,
                finish_reason=u.get("finish"), raw_finish_reason=u.get("rawFinish"),
                status="completed" if u.get("charged", True) else "unknown",
                error_classification=None, error_detail=None,
                engine_cost_usd=u.get("costUsd"), provider_reported_cost_usd=None,
                started_at_ms=None, first_token_at_ms=None, ended_at_ms=None,
                telemetry_source="runtime_usage_steps_fallback",
                telemetry_available={"lifecycle_events": False, "timing": False, "retry": False, "error": False, "tokens": True},
                timestamp_iso=trial_start_iso, period_tokens_before=cumulative,
            )
            if _is_int(rec.get("billable_tokens")):
                cumulative += rec["billable_tokens"]
            records.append(rec)
        return records, None
    if model_steps:
        for seq, st in enumerate(model_steps):
            if not isinstance(st, dict):
                continue
            u = st.get("usage") if isinstance(st.get("usage"), dict) else {}
            raw_tokens = {
                "fresh_input_tokens": u.get("input_tokens"),
                "cached_input_tokens": u.get("cache_read_tokens"),
                "cache_write_tokens": u.get("cache_write_tokens"),
                "output_tokens": u.get("output_tokens"),
                "reasoning_tokens": u.get("reasoning_tokens"),
            }
            rec = _make_request_record(
                ctx, registry, entry_override, sequence=seq,
                provider=defaults.get("provider"), route=defaults.get("route"),
                model=defaults.get("modelId"), revision=defaults.get("modelRevision"),
                reasoning_config=defaults.get("reasoningConfig"), request_id=None,
                logical_step_id=st.get("assistant_message_id"), physical_attempt_id=None,
                attempt_number=None, retry_count=None, raw_tokens=raw_tokens,
                ttft_ms=None, total_latency_ms=None, generation_ms=None, throughput=None, throughput_basis=None,
                finish_reason=st.get("finish"), raw_finish_reason=st.get("raw_finish"),
                status="completed", error_classification=None, error_detail=None,
                engine_cost_usd=st.get("cost_usd"), provider_reported_cost_usd=None,
                started_at_ms=None, first_token_at_ms=None, ended_at_ms=None,
                telemetry_source="model_steps_fallback",
                telemetry_available={"lifecycle_events": False, "timing": False, "retry": False, "error": False, "tokens": True},
                timestamp_iso=trial_start_iso, period_tokens_before=cumulative,
                extra={"assistant_message_id": st.get("assistant_message_id"), "model_ref": st.get("model")},
            )
            if _is_int(rec.get("billable_tokens")):
                cumulative += rec["billable_tokens"]
            records.append(rec)
        return records, None
    return records, "no_inference_telemetry_or_usage_steps_recorded"


# ------------------------------------------------------------------------------------------------
# Tool records
# ------------------------------------------------------------------------------------------------
def _command_from_preview(preview: Any) -> str | None:
    if isinstance(preview, dict):
        for k in ("command", "cmd", "script", "code"):
            v = preview.get(k)
            if isinstance(v, str) and v:
                return v
            if isinstance(v, list) and all(isinstance(x, str) for x in v):
                return " ".join(v)
    return None


def _build_tool_records(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    trial = ctx["trial"]
    m = trial.get("measurements") or {}
    ops = m.get("tool_operations") if isinstance(m.get("tool_operations"), list) else []
    seen_reads: dict[str, list[str]] = defaultdict(list)
    seen_searches: dict[tuple[str, str], list[str]] = defaultdict(list)
    failure_counts_by_tool: Counter = Counter()
    records: list[dict[str, Any]] = []
    for idx, op in enumerate(ops):
        if not isinstance(op, dict):
            continue
        tool = op.get("tool") or "unknown"
        tool_class = op.get("tool_class") or "other"
        cid = op.get("callID") or f"op-{idx}"
        files_accessed = [f for f in (op.get("files_accessed") or []) if isinstance(f, str)]
        files_changed = [f for f in (op.get("files_changed") or []) if isinstance(f, str)]
        # repeated reads (file read of a path accessed by an earlier read operation)
        repeated_read = False
        repeated_read_of: list[str] = []
        if tool_class == "file_read" or tool in ("read",):
            for path in files_accessed:
                if path in seen_reads and seen_reads[path]:
                    repeated_read = True
                    repeated_read_of.extend(seen_reads[path])
            for path in files_accessed:
                seen_reads[path].append(cid)
        # duplicate searches (same search tool + identical args hash)
        duplicate_search = False
        duplicate_search_of: list[str] = []
        if tool_class == "search" or tool in ("grep", "glob"):
            akey = (tool, str(op.get("args_sha256") or _sha256_text(json.dumps(op.get("args_preview"), sort_keys=True, default=str))))
            if seen_searches[akey]:
                duplicate_search = True
                duplicate_search_of = list(seen_searches[akey])
            seen_searches[akey].append(cid)
        status = op.get("status")
        exit_code = op.get("exit_code")
        failed = bool(status in ("error", "failed") or op.get("error") or (isinstance(exit_code, int) and exit_code != 0))
        repeated_failure = False
        prior_failures = 0
        if failed:
            # Number of prior failed operations of the same tool in this trial (no double count
            # between tool-level and tool+args-level counters).
            prior_failures = failure_counts_by_tool[tool]
            repeated_failure = prior_failures > 0
            failure_counts_by_tool[tool] += 1
        cmd = _command_from_preview(op.get("args_preview"))
        verification_op = False
        if cmd and (tool_class == "shell" or tool in ("shell", "bash", "execute")):
            verification_op = bool(VERIFICATION_CMD_RE.search(cmd))
        output_chars = op.get("output_chars")
        output_bytes = op.get("output_bytes")
        estimate = int(math.ceil(output_chars / float(TOKEN_ESTIMATE_CHARS_PER_TOKEN))) if _is_num(output_chars) else None
        permission_interruption = bool(op.get("permission_interruption"))
        rec = {
            "schema_version": TOOL_SCHEMA,
            "record_type": "tool",
            "data_classification": MEASURED_OFFLINE,
            "source_id": ctx["source_id"], "run_id": ctx["run_id"], "trial_id": trial.get("trial_id"),
            "task_id": trial.get("task_id"), "task_class": ctx["task_class"],
            "experiment_id": ctx["experiment"].get("id"), "experiment_version": ctx["experiment"].get("version"),
            "architecture": ctx["architecture"],
            "index": idx, "step_index": op.get("step_index"), "call_id": cid,
            "tool": tool, "tool_class": tool_class, "status": status, "exit_code": exit_code,
            "failed": failed, "error": op.get("error"),
            "duration_ms": op.get("duration_ms") if _is_num(op.get("duration_ms")) else None,
            "input_bytes": op.get("input_bytes") if _is_num(op.get("input_bytes")) else None,
            "input_chars": op.get("input_chars") if _is_num(op.get("input_chars")) else None,
            "output_bytes": output_bytes if _is_num(output_bytes) else None,
            "output_chars": output_chars if _is_num(output_chars) else None,
            "output_sha256": op.get("output_sha256"),
            "context_contribution_tokens_estimate": estimate,
            "context_contribution_method": (
                f"heuristic ceil(output_chars/{TOKEN_ESTIMATE_CHARS_PER_TOKEN}); estimate only, not measured prompt-token attribution"
                if estimate is not None else "unavailable_no_output_size"
            ),
            "repeated_read": repeated_read, "repeated_read_of": sorted(set(repeated_read_of)),
            "duplicate_search": duplicate_search, "duplicate_search_of": sorted(set(duplicate_search_of)),
            "repeated_failure": repeated_failure, "prior_failure_count_for_tool_or_args": prior_failures,
            "permission_interruption": permission_interruption,
            "files_accessed": files_accessed, "files_changed": files_changed,
            "verification_operation": verification_op,
            "verification_command_preview": (cmd[:240] if verification_op and cmd else None),
            "local_execution_vs_inference": {
                "local_execution_recorded": True,
                "local_tool_duration_ms": op.get("duration_ms") if _is_num(op.get("duration_ms")) else None,
                "inference_cost_attributed_to_tool_usd": None,
                "note": "local tool execution is recorded separately from inference token/cost accounting; tool calls must not be priced as inference cost",
                "external_tool_billing_usd": None,
                "external_tool_billing_status": "unavailable_offline_mock_no_external_billing",
            },
            "args_preview": op.get("args_preview"),
            "args_sha256": op.get("args_sha256"),
            "runtime_op_present": isinstance(op.get("runtime"), dict),
        }
        records.append(rec)
    return records


# ------------------------------------------------------------------------------------------------
# Trial task records
# ------------------------------------------------------------------------------------------------
def _usage_reconciliation(trial: dict[str, Any], requests: list[dict[str, Any]]) -> dict[str, Any]:
    usage = (trial.get("measurements") or {}).get("usage") if isinstance((trial.get("measurements") or {}).get("usage"), dict) else None
    if not usage:
        return {"status": "unavailable", "reason": "trial_usage_measurement_missing"}
    def sum_tokens(key: str) -> int | None:
        vals = [r.get(key) for r in requests]
        if not requests or any(not _is_int(v) for v in vals):
            return None
        return sum(vals)
    mapped = {
        "input_tokens": ("fresh_input_tokens", sum_tokens("fresh_input_tokens")),
        "cache_read_tokens": ("cached_input_tokens", sum_tokens("cached_input_tokens")),
        "cache_write_tokens": ("cache_write_tokens", sum_tokens("cache_write_tokens")),
        "output_tokens": ("output_tokens", sum_tokens("output_tokens")),
        "reasoning_tokens": ("reasoning_tokens", sum_tokens("reasoning_tokens")),
    }
    diffs: dict[str, Any] = {}
    mismatches = []
    unknown_fields = []
    compared = 0
    for uk, (rk, rv) in mapped.items():
        uv = usage.get(uk)
        if _is_num(uv) and rv is not None:
            delta = rv - uv
            compared += 1
            diffs[uk] = {"usage_measured": uv, "sum_of_request_records": rv, "delta": delta, "matches": delta == 0}
            if delta != 0:
                mismatches.append(uk)
        else:
            unknown_fields.append(uk)
            diffs[uk] = {"usage_measured": uv, "sum_of_request_records": rv, "delta": None, "matches": None}
    total_req = None
    totals = [r.get("total_tokens") for r in requests]
    if requests and all(_is_int(v) for v in totals):
        total_req = sum(totals)
    usage_total = usage.get("total_tokens")
    if _is_num(usage_total) and total_req is not None:
        compared += 1
        diffs["total_tokens"] = {"usage_measured": usage_total, "sum_of_request_records": total_req,
                                 "delta": total_req - usage_total, "matches": total_req == usage_total}
        if total_req != usage_total:
            mismatches.append("total_tokens")
    else:
        unknown_fields.append("total_tokens")
        diffs["total_tokens"] = {"usage_measured": usage_total, "sum_of_request_records": total_req, "delta": None, "matches": None}
    if mismatches:
        status = "mismatch"
    elif unknown_fields:
        status = "partial" if compared > 0 else "unavailable"
    else:
        status = "reconciled"
    return {
        "status": status,
        "mismatched_fields": mismatches,
        "unavailable_comparison_fields": unknown_fields,
        "fields": diffs,
        "note": "trial usage ledger (engine message tokens) compared against canonical per-request records; cache-write tokens are separate from input/output totals",
    }


def _is_verified_success(trial: dict[str, Any], benchmark_fallback: dict[str, Any] | None) -> tuple[bool, dict[str, Any]]:
    acceptance = trial.get("acceptance") if isinstance(trial.get("acceptance"), dict) else {}
    evaluation = trial.get("evaluation") if isinstance(trial.get("evaluation"), dict) else {}
    verification = trial.get("verification") if isinstance(trial.get("verification"), dict) else {}
    if benchmark_fallback is not None:
        bp = bool(benchmark_fallback.get("benchmark_passed"))
        acc = bool(acceptance.get("passed"))
        return bp, {
            "independent_acceptance_passed": acc,
            "evaluation_passed": bool(evaluation.get("passed")),
            "runtime_verification_enabled": False,
            "runtime_task_state": verification.get("runtime_task_state"),
            "benchmark_passed": bp,
            "rule": "benchmark_passed AND acceptance_passed",
        }
    acc_passed = bool(acceptance.get("passed"))
    eval_present = bool(evaluation)
    eval_passed = bool(evaluation.get("passed")) if eval_present else None
    rt_enabled = bool(verification.get("runtime_enabled"))
    rt_state = verification.get("runtime_task_state")
    runtime_ok = (rt_state == "verified") if rt_enabled else True
    verified = acc_passed and (eval_passed is not False) and runtime_ok and str(trial.get("failure_category") or "none") == "none"
    return bool(verified), {
        "independent_acceptance_passed": acc_passed,
        "evaluation_passed": eval_passed,
        "runtime_verification_enabled": rt_enabled,
        "runtime_task_state": rt_state,
        "rule": "acceptance.passed AND evaluation.passed(if present) AND (runtime_task_state=='verified' if runtime verification enabled) AND failure_category=='none'",
    }


def _trial_human_intervention(trial: dict[str, Any]) -> dict[str, Any]:
    execution = trial.get("execution") if isinstance(trial.get("execution"), dict) else {}
    decisions = execution.get("permission_decisions") if isinstance(execution.get("permission_decisions"), list) else []
    automated = [d for d in decisions if isinstance(d, dict) and d.get("automated") is True]
    non_automated = [d for d in decisions if isinstance(d, dict) and d.get("automated") is not True]
    return {
        "permission_decisions_total": len(decisions),
        "automated_decisions": len(automated),
        "human_intervention_events": len(non_automated),
        "human_intervention_required": len(non_automated) > 0,
        "automation_sources": sorted({str(d.get("automationSource")) for d in automated if d.get("automationSource")}),
        "non_automated_events": [
            {"requestID": d.get("requestID"), "action": d.get("action"), "decision": d.get("decision"), "status": d.get("status")}
            for d in non_automated
        ],
        "note": "only non-automated permission decisions count as human intervention; lab scripted-policy auto-approvals are marked automated:true",
    }


def _build_trial_record(
    ctx: dict[str, Any], registry: PricingRegistry | None, entry_override: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    trial = ctx["trial"]
    m = trial.get("measurements") or {}
    bf = trial.get("_benchmark_fallback")
    default_meta = _request_meta_defaults(trial, ctx["experiment_doc"])
    warnings: list[str] = []
    events = _find_journal_events(trial, ctx.get("trial_dir"))
    if events:
        requests = _build_requests_from_events(ctx, events, registry, entry_override)
        request_telemetry_source = "inference_events_v0.2.0"
    elif bf is not None:
        requests, why = [], "benchmark_aggregate_without_lab_run_dir_or_trial_telemetry"
        warnings.append(why)
        request_telemetry_source = "unavailable"
    else:
        requests, why = _build_fallback_requests(ctx, registry, entry_override)
        if why:
            warnings.append(why)
        request_telemetry_source = requests[0]["telemetry_source"] if requests else "unavailable"
    tools = _build_tool_records(ctx)

    # sums / accounting
    def sum_req_int(field: str) -> int | None:
        vals = [r.get(field) for r in requests]
        if not requests or any(not _is_int(v) for v in vals):
            return None
        return sum(vals)

    req_tokens = {
        "fresh_input_tokens": sum_req_int("fresh_input_tokens"),
        "cached_input_tokens": sum_req_int("cached_input_tokens"),
        "cache_write_tokens": sum_req_int("cache_write_tokens"),
        "output_tokens": sum_req_int("output_tokens"),
        "reasoning_tokens": sum_req_int("reasoning_tokens"),
        "total_tokens": sum_req_int("total_tokens"),
    }
    # fall back to trial usage ledger only for trial-level totals when request tokens unavailable?
    # No: keep token sums null when request telemetry lacks token fields; record usage ledger separately.
    cost_sources = Counter()
    included_total = 0.0
    unavailable_cost_requests = 0
    independent_costs = []
    engine_costs = []
    for r in requests:
        ca = r.get("cost_for_accounting") or {}
        if ca.get("status") == "available" and _is_num(ca.get("usd")):
            included_total += float(ca["usd"])
            cost_sources[ca.get("source") or "unknown"] += 1
        else:
            unavailable_cost_requests += 1
        if _is_num(r.get("independently_calculated_cost_usd")):
            independent_costs.append(float(r["independently_calculated_cost_usd"]))
        if _is_num(r.get("engine_computed_cost_usd")):
            engine_costs.append(float(r["engine_computed_cost_usd"]))
    usage = m.get("usage") if isinstance(m.get("usage"), dict) else {}
    usage_cost = usage.get("cost_usd") if _is_num(usage.get("cost_usd")) else None
    if bf is not None and _is_num(bf.get("cost_usd")):
        usage_cost = float(bf["cost_usd"])
    if not requests and bf is not None:
        included_total = float(bf["cost_usd"]) if _is_num(bf.get("cost_usd")) else 0.0
        cost_sources["benchmark_aggregate_engine_cost" if _is_num(bf.get("cost_usd")) else "unavailable"] += 1
        unavailable_cost_requests = 0 if _is_num(bf.get("cost_usd")) else 1
    elif not requests:
        included_total = 0.0
        if trial.get("classification") == "infra_error":
            cost_sources["infra_error_no_inference_telemetry"] += 1
    included_complete = unavailable_cost_requests == 0
    if unavailable_cost_requests > 0:
        warnings.append(f"{unavailable_cost_requests}_request(s)_lack_any_cost_measurement")
    total_included_cost = round(included_total, 9)
    independent_sum = round(sum(independent_costs), 9) if independent_costs else None
    engine_sum = round(sum(engine_costs), 9) if engine_costs else None

    verified, verification_rule = _is_verified_success(trial, bf)
    human = _trial_human_intervention(trial)
    execution = trial.get("execution") if isinstance(trial.get("execution"), dict) else {}
    acceptance = trial.get("acceptance") if isinstance(trial.get("acceptance"), dict) else {}
    verification = trial.get("verification") if isinstance(trial.get("verification"), dict) else {}
    duration_ms = trial.get("duration_ms") if _is_num(trial.get("duration_ms")) else (bf.get("duration_ms") if bf else None)
    verification_duration = acceptance.get("duration_ms") if _is_num(acceptance.get("duration_ms")) else None
    request_latencies = [r["total_latency_ms"] for r in requests if _is_num(r.get("total_latency_ms"))]
    request_ttfts = [r["ttft_ms"] for r in requests if _is_num(r.get("ttft_ms"))]
    request_throughputs = [r["generation_throughput_tokens_per_second"] for r in requests if _is_num(r.get("generation_throughput_tokens_per_second"))]
    tool_durations = [t["duration_ms"] for t in tools if _is_num(t.get("duration_ms"))]
    failed_requests = sum(1 for r in requests if r.get("status") not in ("completed",))
    failed_tools = sum(1 for t in tools if t.get("failed"))
    failure_encountered = bool(failed_requests > 0 or failed_tools > 0)
    fresh, cached = req_tokens["fresh_input_tokens"], req_tokens["cached_input_tokens"]
    cache_hit_rate = (cached / (fresh + cached)) if (_is_int(fresh) and _is_int(cached) and (fresh + cached) > 0) else None
    if cache_hit_rate is None and _is_int(fresh) and _is_int(cached) and (fresh + cached) == 0:
        cache_hit_rate = None
    classifications = trial.get("classification") or (bf.get("classification") if bf else None)
    attempted = bool(requests or tools or (classifications and classifications != "infra_error") or (bf is not None and bf.get("classification") not in (None, "infra_error")))
    if not requests and not tools and classifications == "infra_error":
        attempted = False
    task_rec: dict[str, Any] = {
        "schema_version": TASK_SCHEMA,
        "record_type": "task",
        "data_classification": MEASURED_OFFLINE,
        "source_id": ctx["source_id"], "run_id": ctx["run_id"],
        "trial_id": trial.get("trial_id"), "task_id": trial.get("task_id"), "task_class": ctx["task_class"],
        "task_version": trial.get("task_version"), "suite": trial.get("suite"),
        "experiment_id": ctx["experiment"].get("id"), "experiment_version": ctx["experiment"].get("version"),
        "architecture": ctx["architecture"], "harness": trial.get("harness") or ctx["experiment_doc"].get("harness"),
        "mode": trial.get("mode"), "ief_components": [c.get("id") if isinstance(c, dict) else c for c in (trial.get("ief_components") or [])],
        "provider": default_meta.get("provider"), "route": default_meta.get("route"),
        "model": default_meta.get("modelId"), "model_revision": default_meta.get("modelRevision"),
        "model_ref": _model_ref(default_meta.get("provider"), default_meta.get("modelId"), default_meta.get("modelRevision")),
        "providers_observed": sorted({str(r.get("provider")) for r in requests if r.get("provider")}),
        "classification": classifications,
        "failure_category": trial.get("failure_category") or (bf.get("task_result", {}).get("lab_failure_category") if bf else None),
        "completed": bool(trial.get("completed", True)),
        "attempted": attempted,
        "submitted": True,
        "independently_verified_success": verified,
        "verification_rule_detail": verification_rule,
        "failed_verification": bool(classifications == "failed_verification" or (trial.get("failure_category") and trial.get("failure_category") != "none")),
        # costs
        "total_included_expenditure_usd": total_included_cost,
        "included_expenditure_complete": included_complete,
        "included_expenditure_sources": dict(cost_sources),
        "unavailable_cost_requests": unavailable_cost_requests,
        "independently_calculated_cost_total_usd": independent_sum,
        "engine_computed_cost_total_usd": engine_sum,
        "engine_usage_ledger_cost_usd": usage_cost,
        "provider_reported_cost_status": "unavailable" if not any(r.get("provider_reported_cost_usd") is not None for r in requests) else "partially_available",
        # per-request counts and token sums (canonical, double-count guarded)
        "requests": len(requests),
        "failed_requests": failed_requests,
        "retried_requests": sum(1 for r in requests if _is_int(r.get("retry_count")) and r["retry_count"] > 0),
        "request_token_telemetry_status": "available" if requests and all(_is_int(v) for v in req_tokens.values()) else ("partial" if requests else "unavailable"),
        "fresh_input_tokens": fresh if _is_int(fresh) else None,
        "cached_input_tokens": cached if _is_int(cached) else None,
        "cache_write_tokens": req_tokens["cache_write_tokens"] if _is_int(req_tokens["cache_write_tokens"]) else None,
        "output_tokens": req_tokens["output_tokens"] if _is_int(req_tokens["output_tokens"]) else None,
        "reasoning_tokens": req_tokens["reasoning_tokens"] if _is_int(req_tokens["reasoning_tokens"]) else None,
        "total_tokens": req_tokens["total_tokens"] if _is_int(req_tokens["total_tokens"]) else None,
        "effective_cache_hit_rate": cache_hit_rate,
        "effective_cache_hit_rate_status": _measured(cache_hit_rate) if cache_hit_rate is not None else _unavailable("no_fresh_or_cached_input_token_measurement"),
        # tool metrics (local execution separated from inference cost)
        "tool_operations": len(tools),
        "tool_total_duration_ms": (
            sum(tool_durations) if tool_durations else (None if tools else 0.0)
        ),
        "tools_with_duration": len(tool_durations),
        "tool_input_bytes": sum(t["input_bytes"] for t in tools if _is_num(t.get("input_bytes"))) if tools else 0,
        "tool_output_bytes": sum(t["output_bytes"] for t in tools if _is_num(t.get("output_bytes"))) if tools else 0,
        "tool_estimated_context_tokens": sum(t["context_contribution_tokens_estimate"] for t in tools if _is_num(t.get("context_contribution_tokens_estimate"))) if tools else 0,
        "tool_failed_operations": failed_tools,
        "tool_repeated_reads": sum(1 for t in tools if t.get("repeated_read")),
        "tool_duplicate_searches": sum(1 for t in tools if t.get("duplicate_search")),
        "tool_repeated_failures": sum(1 for t in tools if t.get("repeated_failure")),
        "tool_permission_interruptions": sum(1 for t in tools if t.get("permission_interruption")),
        "tool_verification_operations": sum(1 for t in tools if t.get("verification_operation")),
        "files_accessed_unique": sorted({f for t in tools for f in (t.get("files_accessed") or [])}),
        "files_changed_unique": sorted({f for t in tools for f in (t.get("files_changed") or [])}),
        # latency
        "total_latency_ms": float(duration_ms) if _is_num(duration_ms) else None,
        "verification_latency_ms": float(verification_duration) if _is_num(verification_duration) else None,
        "verification_latency_status": _measured(float(verification_duration)) if _is_num(verification_duration) else _unavailable("acceptance_verification_timing_unavailable"),
        "inference_requests_latency_sum_ms": sum(request_latencies) if request_latencies else None,
        "inference_requests_latency_status": _measured(sum(request_latencies)) if request_latencies else _unavailable("request_latency_unavailable"),
        "requests_with_timing": len(request_latencies),
        "requests_with_ttft": len(request_ttfts),
        "requests_with_throughput": len(request_throughputs),
        # failure / recovery / human intervention
        "failure_encountered": failure_encountered,
        "recovered_from_encountered_failure": bool(failure_encountered and verified),
        "human_intervention": human,
        "human_intervention_required": human["human_intervention_required"],
        # telemetry availability
        "request_telemetry_source": request_telemetry_source,
        "request_telemetry_available": bool(requests),
        "request_lifecycle_timing_available": bool(request_ttfts or request_latencies),
        "usage_reconciliation": _usage_reconciliation(trial, requests) if requests else {"status": "unavailable", "reason": "no_request_records"},
        "measurement_warnings": warnings,
        "started_at": trial.get("started_at"), "completed_at": trial.get("completed_at"),
        "duration_ms": float(duration_ms) if _is_num(duration_ms) else None,
        "benchmark_task": ctx.get("benchmark_task"),
    }
    if bf is not None:
        task_rec["benchmark_passed"] = bf.get("benchmark_passed")
    return task_rec, requests, tools


# ------------------------------------------------------------------------------------------------
# Aggregation & statistics
# ------------------------------------------------------------------------------------------------
def _vals(records: list[dict[str, Any]], key: str) -> list[float]:
    out = []
    for r in records:
        v = r.get(key)
        if _is_num(v):
            out.append(float(v))
    return out


def _rat(prop: dict[str, Any]) -> tuple[float | None, str]:
    if prop.get("status") == "defined":
        return prop.get("value"), "defined"
    return None, prop.get("status") or "unavailable"


def _aggregate_trials(
    trials: list[dict[str, Any]], requests: list[dict[str, Any]], tools: list[dict[str, Any]],
) -> dict[str, Any]:
    n = len(trials)
    attempted = sum(1 for t in trials if t.get("attempted"))
    verified = sum(1 for t in trials if t.get("independently_verified_success"))
    failed_or_unverified = n - verified
    total_exp = round(sum(float(t.get("total_included_expenditure_usd") or 0.0) for t in trials), 9)
    exp_complete = all(bool(t.get("included_expenditure_complete")) for t in trials) if trials else False

    def mean(vals: list[float]) -> float | None:
        return (sum(vals) / len(vals)) if vals else None

    def sum_opt(key: str) -> int | None:
        vals = [t.get(key) for t in trials]
        if not trials or any(not _is_int(v) for v in vals):
            return None
        return sum(vals)

    def sum_req_int(field: str) -> int | None:
        vals = [r.get(field) for r in requests]
        if not requests or any(not _is_int(v) for v in vals):
            return None
        return sum(vals)

    fresh_sum = sum_req_int("fresh_input_tokens")
    cached_sum = sum_req_int("cached_input_tokens")
    cache_write_sum = sum_req_int("cache_write_tokens")
    output_sum = sum_req_int("output_tokens")
    reasoning_sum = sum_req_int("reasoning_tokens")
    total_tok_sum = sum_req_int("total_tokens")
    # Effective cache hit rate uses requests with complete fresh+cached token telemetry and
    # reports coverage explicitly so partial telemetry (e.g. a failed retry attempt without token
    # usage) is never hidden.
    complete_input_reqs = [r for r in requests if _is_int(r.get("fresh_input_tokens")) and _is_int(r.get("cached_input_tokens"))]
    measured_fresh = sum(r["fresh_input_tokens"] for r in complete_input_reqs)
    measured_cached = sum(r["cached_input_tokens"] for r in complete_input_reqs)
    effective_cache_rate = None
    if (measured_fresh + measured_cached) > 0:
        effective_cache_rate = measured_cached / (measured_fresh + measured_cached)
    complete_token_reqs = [r for r in requests if r.get("tokens_status") == "measured"]
    measured_token_sums = {
        "fresh_input_tokens": sum(r["fresh_input_tokens"] for r in complete_token_reqs),
        "cached_input_tokens": sum(r["cached_input_tokens"] for r in complete_token_reqs),
        "cache_write_tokens": sum(r["cache_write_tokens"] for r in complete_token_reqs),
        "output_tokens": sum(r["output_tokens"] for r in complete_token_reqs),
        "reasoning_tokens": sum(r["reasoning_tokens"] for r in complete_token_reqs),
        "total_tokens": sum(r["total_tokens"] for r in complete_token_reqs),
    }
    token_coverage = {
        "requests_with_complete_tokens": len(complete_token_reqs),
        "requests_with_complete_fresh_and_cached_tokens": len(complete_input_reqs),
        "requests_total": len(requests),
        "complete": bool(requests) and len(complete_token_reqs) == len(requests),
    }
    cache_hit_coverage = {
        "requests_with_complete_fresh_and_cached_tokens": len(complete_input_reqs),
        "requests_total": len(requests),
        "complete": bool(requests) and len(complete_input_reqs) == len(requests),
    }

    # verified outcome cost (undefined at zero successes)
    cost_per_verified = _ratio_or_undefined(total_exp, verified, "zero_verified_successes")
    cost_per_submitted = _ratio_or_undefined(total_exp, n, "zero_submitted_tasks")
    cost_per_attempted = _ratio_or_undefined(total_exp, attempted, "zero_attempted_tasks")

    failure_encountered_trials = sum(1 for t in trials if t.get("failure_encountered"))
    recovered_trials = sum(1 for t in trials if t.get("recovered_from_encountered_failure"))
    recovery_rate = _ratio_or_undefined(recovered_trials, failure_encountered_trials, "no_encountered_failures_observed")
    human_required = sum(1 for t in trials if t.get("human_intervention_required"))
    human_rate = _ratio_or_undefined(human_required, n, "zero_submitted_tasks")
    non_success_rate = _ratio_or_undefined(failed_or_unverified, n, "zero_submitted_tasks")
    req_retried = sum(1 for r in requests if _is_int(r.get("retry_count")) and r["retry_count"] > 0)
    req_retry_rate = _ratio_or_undefined(req_retried, len(requests), "zero_requests")
    req_failed = sum(1 for r in requests if r.get("status") != "completed")
    req_failure_rate = _ratio_or_undefined(req_failed, len(requests), "zero_requests")
    tool_failed = sum(1 for t in tools if t.get("failed"))
    tool_failure_rate = _ratio_or_undefined(tool_failed, len(tools), "zero_tool_operations")
    independent_sum_vals = [r["independently_calculated_cost_usd"] for r in requests if _is_num(r.get("independently_calculated_cost_usd"))]
    reconciliation_statuses = Counter((r.get("cost_reconciliation") or {}).get("status") for r in requests if r.get("cost_reconciliation"))
    pricing_versions = sorted({str(r.get("pricing_version")) for r in requests if r.get("pricing_version")})

    classifications = Counter(str(t.get("classification")) for t in trials)
    agg = {
        "scope": "trial_set",
        "data_classification": MEASURED_OFFLINE,
        "submitted_tasks": n,
        "attempted_tasks": attempted,
        "independently_verified_successes": verified,
        "failed_or_unverified_tasks": failed_or_unverified,
        "classification_counts": dict(sorted(classifications.items())),
        "total_included_expenditure_usd": total_exp,
        "included_expenditure_complete": exp_complete,
        "spend_including_failures_usd": total_exp,
        "spend_including_failures_note": "total included expenditure across all submitted trials, including failed/unverified attempts",
        "cost_per_submitted_task_usd": cost_per_submitted,
        "cost_per_attempted_task_usd": cost_per_attempted,
        "cost_per_verified_outcome": {
            **cost_per_verified,
            "formula": "cost_per_verified_outcome = total_included_expenditure_usd / independently_verified_successes",
            "undefined_at_zero_successes": True,
        },
        "cost_per_verified_outcome_usd": cost_per_verified.get("value") if cost_per_verified.get("status") == "defined" else None,
        "cost_per_verified_outcome_status": cost_per_verified.get("status"),
        "requests_total": len(requests),
        "requests_per_submitted_task": (len(requests) / n) if n else None,
        "tool_operations_total": len(tools),
        "tools_per_submitted_task": (len(tools) / n) if n else None,
        "tokens": {
            "fresh_input_tokens_total": fresh_sum, "cached_input_tokens_total": cached_sum,
            "cache_write_tokens_total": cache_write_sum, "output_tokens_total": output_sum,
            "reasoning_tokens_total": reasoning_sum, "total_tokens_total": total_tok_sum,
            "fresh_input_tokens_per_submitted_task": (fresh_sum / n) if (_is_int(fresh_sum) and n) else None,
            "cached_input_tokens_per_submitted_task": (cached_sum / n) if (_is_int(cached_sum) and n) else None,
            "cache_write_tokens_per_submitted_task": (cache_write_sum / n) if (_is_int(cache_write_sum) and n) else None,
            "output_tokens_per_submitted_task": (output_sum / n) if (_is_int(output_sum) and n) else None,
            "reasoning_tokens_per_submitted_task": (reasoning_sum / n) if (_is_int(reasoning_sum) and n) else None,
            "total_tokens_per_submitted_task": (total_tok_sum / n) if (_is_int(total_tok_sum) and n) else None,
            "total_tokens_per_attempted_task": (total_tok_sum / attempted) if (_is_int(total_tok_sum) and attempted) else None,
        },
        "effective_cache_hit_rate": effective_cache_rate,
        "effective_cache_hit_rate_status": (
            _measured(effective_cache_rate, coverage=cache_hit_coverage,
                      note="measured over requests with complete fresh+cached token telemetry; see coverage")
            if effective_cache_rate is not None else _unavailable("no_complete_fresh_and_cached_input_token_measurements")
        ),
        "effective_cache_hit_rate_coverage": cache_hit_coverage,
        "token_telemetry_coverage": token_coverage,
        "tokens_measured_complete_requests": measured_token_sums if complete_token_reqs else None,
        "tokens_coverage_note": "strict token totals above are null unless every request has complete canonical token telemetry; tokens_measured_complete_requests reports the measured subset with coverage",
        "failure_rate_non_success": non_success_rate,
        "failure_recovery": {
            "trials_with_failure_encountered": failure_encountered_trials,
            "trials_recovered_to_verified_success": recovered_trials,
            "recovery_rate": recovery_rate,
            "definition": "recovered_from_encountered_failure / trials where a failed request or failed tool op was observed; undefined when no failures were observed",
        },
        "human_intervention": {
            "trials_requiring_human_intervention": human_required,
            "human_intervention_rate": human_rate,
            "definition": "trials with non-automated permission decisions / submitted tasks; scripted-policy automated decisions excluded",
        },
        "request_retry_rate": req_retry_rate,
        "request_failure_rate": req_failure_rate,
        "tool_failure_rate": tool_failure_rate,
        "cost_reconciliation": {
            "request_status_counts": dict(sorted((str(k), v) for k, v in reconciliation_statuses.items())),
            "independent_cost_requests": len(independent_sum_vals),
            "independent_cost_sum_usd": round(sum(independent_sum_vals), 9) if independent_sum_vals else None,
            "pricing_versions_observed": pricing_versions,
        },
        "latency": {
            "total_latency_ms": summary_stats(_vals(trials, "total_latency_ms")),
            "verification_latency_ms": summary_stats(_vals(trials, "verification_latency_ms")),
            "inference_requests_latency_sum_ms": summary_stats(_vals(trials, "inference_requests_latency_sum_ms")),
            "tool_total_duration_ms": summary_stats(_vals(trials, "tool_total_duration_ms")),
        },
        "stats": {
            "trial_cost_included_usd": summary_stats(_vals(trials, "total_included_expenditure_usd")),
            "requests_per_trial": summary_stats(_vals(trials, "requests")),
            "tool_operations_per_trial": summary_stats(_vals(trials, "tool_operations")),
            "fresh_input_tokens_per_trial": summary_stats(_vals(trials, "fresh_input_tokens")),
            "cached_input_tokens_per_trial": summary_stats(_vals(trials, "cached_input_tokens")),
            "cache_write_tokens_per_trial": summary_stats(_vals(trials, "cache_write_tokens")),
            "output_tokens_per_trial": summary_stats(_vals(trials, "output_tokens")),
            "reasoning_tokens_per_trial": summary_stats(_vals(trials, "reasoning_tokens")),
            "total_tokens_per_trial": summary_stats(_vals(trials, "total_tokens")),
            "effective_cache_hit_rate_per_trial": summary_stats(_vals(trials, "effective_cache_hit_rate")),
            "tool_total_duration_ms_per_trial": summary_stats(_vals(trials, "tool_total_duration_ms")),
            "verification_latency_ms": summary_stats(_vals(trials, "verification_latency_ms")),
            "total_latency_ms": summary_stats(_vals(trials, "total_latency_ms")),
            "request_ttft_ms": summary_stats(_vals(requests, "ttft_ms")),
            "request_total_latency_ms": summary_stats(_vals(requests, "total_latency_ms")),
            "request_generation_throughput_tokens_per_second": summary_stats(_vals(requests, "generation_throughput_tokens_per_second")),
            "request_included_cost_usd": summary_stats([(r.get("cost_for_accounting") or {}).get("usd") for r in requests if _is_num((r.get("cost_for_accounting") or {}).get("usd"))]),
        },
    }
    return agg


def _wilson_interval(successes: int, n: int, z: float = 1.959963984540054) -> dict[str, Any] | None:
    if n <= 0:
        return None
    p = successes / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = (z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)) / denom
    return {"low": max(0.0, center - half), "high": min(1.0, center + half), "method": "wilson_95_interval"}


def _bootstrap_diff(a: list[float], b: list[float], *, seed: int = BOOTSTRAP_SEED, samples: int = BOOTSTRAP_SAMPLES) -> dict[str, Any]:
    if not a or not b:
        return {"status": "unavailable", "reason": "empty_group", "n_a": len(a), "n_b": len(b)}
    diff = (sum(b) / len(b)) - (sum(a) / len(a))
    if len(a) < 2 or len(b) < 2:
        return {"status": "insufficient_samples_for_interval", "diff_mean": diff, "ci95_low": None, "ci95_high": None,
                "n_a": len(a), "n_b": len(b), "method": "no interval when either group has n<2"}
    rng = __import__("random").Random(seed)
    diffs = []
    for _ in range(max(100, samples)):
        ma = sum(a[rng.randrange(len(a))] for _ in range(len(a))) / len(a)
        mb = sum(b[rng.randrange(len(b))] for _ in range(len(b))) / len(b)
        diffs.append(mb - ma)
    diffs.sort()
    return {"status": "estimated", "diff_mean": diff, "ci95_low": percentile(diffs, 0.025), "ci95_high": percentile(diffs, 0.975),
            "n_a": len(a), "n_b": len(b), "method": "deterministic percentile bootstrap of difference in means (1000 resamples, seed=20261216)"}


def analyze_sources(
    inputs: list[str], *, runs_dir: Path | None = None, registry: PricingRegistry | None = None,
    pricing_entry_id: str | None = None,
) -> dict[str, Any]:
    sources_meta, contexts, skipped = load_sources(inputs, runs_dir)
    entry_override = None
    if pricing_entry_id:
        if registry is None:
            raise TelemetryError("pricing_entry_id requires a pricing registry")
        entry_override = registry.entry(pricing_entry_id)
    all_requests: list[dict[str, Any]] = []
    all_tools: list[dict[str, Any]] = []
    all_trials: list[dict[str, Any]] = []
    req_by_trial: dict[str, list[dict[str, Any]]] = {}
    tool_by_trial: dict[str, list[dict[str, Any]]] = {}
    for ctx in contexts:
        trial_rec, reqs, tools = _build_trial_record(ctx, registry, entry_override)
        key = f"{ctx['source_id']}::{trial_rec['trial_id']}"
        all_trials.append(trial_rec)
        all_requests.extend(reqs)
        all_tools.extend(tools)
        req_by_trial[trial_rec["trial_id"]] = reqs
        tool_by_trial[trial_rec["trial_id"]] = tools
    # Disambiguate duplicate trial ids across sources for grouping
    for r in all_requests:
        r["trial_key"] = f"{r['source_id']}::{r['trial_id']}"
    if len(sources_meta) > 1:
        # rebuild per-trial maps keyed uniquely
        req_by_trial = defaultdict(list)
        tool_by_trial = defaultdict(list)
        for r in all_requests:
            req_by_trial[r["trial_id"]].append(r)
    # If duplicate trial ids exist across sources, group functions still partition trials by identity;
    # attach request/tool lists directly per trial key to avoid collisions.
    req_map: dict[int, list[dict[str, Any]]] = {}
    tool_map: dict[int, list[dict[str, Any]]] = {}
    # Rebuild safely from contexts when duplicate ids exist
    if len({t["trial_id"] for t in all_trials}) != len(all_trials):
        all_requests, all_tools, all_trials = [], [], []
        req_map, tool_map = {}, {}
        for i, ctx in enumerate(contexts):
            trial_rec, reqs, tools = _build_trial_record(ctx, registry, entry_override)
            trial_rec["_trial_uid"] = i
            all_trials.append(trial_rec)
            all_requests.extend(reqs)
            all_tools.extend(tools)
            req_map[i] = reqs
            tool_map[i] = tools
    else:
        for i, t in enumerate(all_trials):
            t["_trial_uid"] = i
            req_map[i] = [r for r in all_requests if r["trial_id"] == t["trial_id"] and r["source_id"] == t["source_id"]]
            tool_map[i] = [x for x in all_tools if x["trial_id"] == t["trial_id"] and x["source_id"] == t["source_id"]]
    for r in all_requests:
        r["trial_key"] = f"{r['source_id']}::{r['trial_id']}"
    for x in all_tools:
        x["trial_key"] = f"{x['source_id']}::{x['trial_id']}"
    for t in all_trials:
        t["trial_key"] = f"{t['source_id']}::{t['trial_id']}"

    overall = _aggregate_trials(all_trials, all_requests, all_tools)

    # per task_id aggregate
    per_task: dict[str, Any] = {}
    for tid in sorted({str(t.get("task_id")) for t in all_trials}):
        idxs = [i for i, t in enumerate(all_trials) if str(t.get("task_id")) == tid]
        ts = [all_trials[i] for i in idxs]
        rs = [r for i in idxs for r in req_map[i]]
        xs = [x for i in idxs for x in tool_map[i]]
        ta = _aggregate_trials(ts, rs, xs)
        ta["task_id"] = tid
        ta["task_classes"] = sorted({str(t.get("task_class")) for t in ts})
        per_task[tid] = ta

    # per source aggregates
    per_source = {}
    for src in sources_meta:
        idxs = [i for i, t in enumerate(all_trials) if t["source_id"] == src["source_id"]]
        ts = [all_trials[i] for i in idxs]
        rs = [r for i in idxs for r in req_map[i]]
        xs = [x for i in idxs for x in tool_map[i]]
        sa = _aggregate_trials(ts, rs, xs)
        sa["source_id"] = src["source_id"]
        per_source[src["source_id"]] = sa

    # tool aggregate
    tool_by_name: dict[str, Any] = {}
    for name in sorted({str(x.get("tool")) for x in all_tools}):
        xs = [x for x in all_tools if x.get("tool") == name]
        tool_by_name[name] = {
            "operations": len(xs),
            "failed_operations": sum(1 for x in xs if x.get("failed")),
            "repeated_failures": sum(1 for x in xs if x.get("repeated_failure")),
            "repeated_reads": sum(1 for x in xs if x.get("repeated_read")),
            "duplicate_searches": sum(1 for x in xs if x.get("duplicate_search")),
            "permission_interruptions": sum(1 for x in xs if x.get("permission_interruption")),
            "verification_operations": sum(1 for x in xs if x.get("verification_operation")),
            "total_duration_ms": round(sum(x["duration_ms"] for x in xs if _is_num(x.get("duration_ms"))), 3),
            "input_bytes": sum(x["input_bytes"] for x in xs if _is_num(x.get("input_bytes"))),
            "output_bytes": sum(x["output_bytes"] for x in xs if _is_num(x.get("output_bytes"))),
            "estimated_context_tokens": sum(x["context_contribution_tokens_estimate"] for x in xs if _is_num(x.get("context_contribution_tokens_estimate"))),
            "duration_ms_stats": summary_stats(_vals(xs, "duration_ms")),
            "local_only_note": "tool execution is local/offline and excluded from inference cost accounting",
        }
    tool_summary = {
        "total_operations": len(all_tools),
        "failed_operations": sum(1 for x in all_tools if x.get("failed")),
        "repeated_failures": sum(1 for x in all_tools if x.get("repeated_failure")),
        "repeated_reads": sum(1 for x in all_tools if x.get("repeated_read")),
        "duplicate_searches": sum(1 for x in all_tools if x.get("duplicate_search")),
        "permission_interruptions": sum(1 for x in all_tools if x.get("permission_interruption")),
        "verification_operations": sum(1 for x in all_tools if x.get("verification_operation")),
        "files_accessed_unique": sorted({f for x in all_tools for f in (x.get("files_accessed") or [])}),
        "files_changed_unique": sorted({f for x in all_tools for f in (x.get("files_changed") or [])}),
        "total_duration_ms": round(sum(x["duration_ms"] for x in all_tools if _is_num(x.get("duration_ms"))), 3),
        "estimated_context_tokens_total": sum(x["context_contribution_tokens_estimate"] for x in all_tools if _is_num(x.get("context_contribution_tokens_estimate"))),
        "by_tool": tool_by_name,
        "local_tool_execution_vs_inference_cost": {
            "local_tool_time_ms": round(sum(x["duration_ms"] for x in all_tools if _is_num(x.get("duration_ms"))), 3),
            "local_tool_operations": len(all_tools),
            "inference_cost_included_here_usd": 0.0,
            "separate_from_inference_cost": True,
            "note": "local tool execution time/size is reported separately; inference token costs are in request/task records",
        },
    }

    # comparisons/groups by dimensions
    trial_by_uid = {t["_trial_uid"]: t for t in all_trials}
    def key_task_class(t: dict[str, Any]) -> str:
        return str(t.get("task_class"))

    def key_provider(t: dict[str, Any]) -> str:
        ps = t.get("providers_observed") or ([t.get("provider")] if t.get("provider") else [])
        return "+".join(str(p) for p in ps) if ps else "unavailable"

    def key_model(t: dict[str, Any]) -> str:
        return str(t.get("model_ref") or "unavailable")

    def key_architecture(t: dict[str, Any]) -> str:
        return str(t.get("architecture") or "unavailable")

    def key_experiment_version(t: dict[str, Any]) -> str:
        return f"{t.get('experiment_id')}@{t.get('experiment_version')}"

    def _trial_reqs(t: dict[str, Any]) -> list[dict[str, Any]]:
        return req_map.get(t["_trial_uid"], [])

    def _trial_tools(t: dict[str, Any]) -> list[dict[str, Any]]:
        return tool_map.get(t["_trial_uid"], [])

    # group helper that accesses req_map/tool_map through _trial_uid
    def _group(name: str, key_fn: Any) -> dict[str, Any]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for t in all_trials:
            groups[str(key_fn(t))].append(t)
        group_out: dict[str, Any] = {}
        for gname in sorted(groups):
            gts = groups[gname]
            grs = [r for t in gts for r in _trial_reqs(t)]
            gxs = [x for t in gts for x in _trial_tools(t)]
            agg = _aggregate_trials(gts, grs, gxs)
            n = len(gts)
            verified = sum(1 for t in gts if t.get("independently_verified_success"))
            group_out[gname] = {
                "n_trials": n,
                "trial_keys": [t["trial_key"] for t in gts],
                "verified_successes": verified,
                "verified_success_rate": (verified / n) if n else None,
                "verified_success_rate_interval": _wilson_interval(verified, n),
                "total_included_expenditure_usd": agg["total_included_expenditure_usd"],
                "cost_per_submitted_task_usd": agg["cost_per_submitted_task_usd"],
                "cost_per_attempted_task_usd": agg["cost_per_attempted_task_usd"],
                "cost_per_verified_outcome": agg["cost_per_verified_outcome"],
                "tokens": agg["tokens"],
                "effective_cache_hit_rate": agg["effective_cache_hit_rate"],
                "failure_rate_non_success": agg["failure_rate_non_success"],
                "recovery_rate": agg["failure_recovery"]["recovery_rate"],
                "human_intervention_rate": agg["human_intervention"]["human_intervention_rate"],
                "request_retry_rate": agg["request_retry_rate"],
                "request_failure_rate": agg["request_failure_rate"],
                "stats": {
                    "trial_cost_included_usd": agg["stats"]["trial_cost_included_usd"],
                    "request_ttft_ms": agg["stats"]["request_ttft_ms"],
                    "request_total_latency_ms": agg["stats"]["request_total_latency_ms"],
                    "total_latency_ms": agg["stats"]["total_latency_ms"],
                    "verification_latency_ms": agg["stats"]["verification_latency_ms"],
                    "total_tokens_per_trial": agg["stats"]["total_tokens_per_trial"],
                },
                "aggregate": {k: agg[k] for k in ("submitted_tasks", "attempted_tasks", "independently_verified_successes",
                                                  "failed_or_unverified_tasks", "classification_counts", "tokens",
                                                  "cost_per_submitted_task_usd", "cost_per_attempted_task_usd",
                                                  "cost_per_verified_outcome", "effective_cache_hit_rate",
                                                  "request_retry_rate", "request_failure_rate", "tool_failure_rate")},
            }
        names = sorted(groups)[:8]
        comparisons = []
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                ta, tb = groups[names[i]], groups[names[j]]
                cost_a, cost_b = _vals(ta, "total_included_expenditure_usd"), _vals(tb, "total_included_expenditure_usd")
                tok_a, tok_b = _vals(ta, "total_tokens"), _vals(tb, "total_tokens")
                sa = [1.0 if t.get("independently_verified_success") else 0.0 for t in ta]
                sb = [1.0 if t.get("independently_verified_success") else 0.0 for t in tb]
                comparisons.append({
                    "group_a": names[i], "group_b": names[j],
                    "cost_per_trial_usd": _bootstrap_diff(cost_a, cost_b),
                    "total_tokens_per_trial": _bootstrap_diff(tok_a, tok_b),
                    "verified_success_rate": _bootstrap_diff(sa, sb),
                    "sample_counts": {"a": len(ta), "b": len(tb)},
                    "small_sample_caveat": "small samples: intervals are descriptive uncertainty only; no significance claim is made",
                })
        return {
            "dimension": name,
            "groups": group_out,
            "comparisons": comparisons,
            "comparison_note": "deterministic bootstrap intervals for differences in means; interpret with sample counts (small n yields wide/unstable intervals)",
        }

    groups = {
        "by_task_class": _group("task_class", key_task_class),
        "by_provider": _group("provider", key_provider),
        "by_model": _group("model", key_model),
        "by_architecture": _group("architecture", key_architecture),
        "by_experiment_version": _group("experiment_version", key_experiment_version),
    }

    # availability accounting
    availability = {
        "request_lifecycle_events_available": sum(1 for r in all_requests if r.get("telemetry_source") == "inference_events_v0.2.0"),
        "request_fallback_records": sum(1 for r in all_requests if r.get("telemetry_source") != "inference_events_v0.2.0"),
        "request_ttft_available": sum(1 for r in all_requests if _is_num(r.get("ttft_ms"))),
        "request_total_latency_available": sum(1 for r in all_requests if _is_num(r.get("total_latency_ms"))),
        "request_throughput_available": sum(1 for r in all_requests if _is_num(r.get("generation_throughput_tokens_per_second"))),
        "request_provider_reported_cost_available": sum(1 for r in all_requests if _is_num(r.get("provider_reported_cost_usd"))),
        "request_provider_reported_cost_unavailable": sum(1 for r in all_requests if r.get("provider_reported_cost_usd") is None),
        "request_engine_cost_available": sum(1 for r in all_requests if _is_num(r.get("engine_computed_cost_usd"))),
        "request_independent_cost_available": sum(1 for r in all_requests if _is_num(r.get("independently_calculated_cost_usd"))),
        "request_independent_cost_unavailable": sum(1 for r in all_requests if not _is_num(r.get("independently_calculated_cost_usd"))),
        "request_request_id_available": sum(1 for r in all_requests if r.get("request_id")),
        "request_retry_info_available": sum(1 for r in all_requests if _is_int(r.get("retry_count"))),
        "request_token_telemetry_available": sum(1 for r in all_requests if r.get("tokens_status") == "measured"),
        "request_error_classification_present": sum(1 for r in all_requests if r.get("error_classification")),
        "trial_request_telemetry_available": sum(1 for t in all_trials if t.get("request_telemetry_available")),
        "trial_request_telemetry_unavailable": sum(1 for t in all_trials if not t.get("request_telemetry_available")),
        "trial_count": len(all_trials),
        "request_count": len(all_requests),
        "tool_count": len(all_tools),
        "unavailable_field_reasons": {
            "provider_reported_cost_usd": "engine inference events do not expose provider-billed invoice cost; offline mock has no provider billing",
            "request_id": "provider request identifiers are not exposed by the engine event stream",
            "request_timing_when_fallback": "baseline/older runs without plugin v0.2.0 inference lifecycle events have no per-request TTFT/latency/throughput",
            "independent_cost": "requires a matching/selected pricing registry entry and complete canonical token usage",
        },
    }

    registry_meta = None
    if registry is not None:
        registry_meta = {
            "files": registry.files,
            "registry_versions": registry.registry_versions,
            "entries": [{"id": e["id"], "status": e["status"], "provider": e["provider"], "route": e["route"],
                         "model": e["model"], "model_revision": e["model_revision"], "currency": e["currency"],
                         "registry_version": registry.version_for(e["id"])} for e in registry.entries],
            "selected_entry_override": pricing_entry_id,
        }

    return {
        "schema_version": ANALYSIS_SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "data_classification": "measured_offline_mock_telemetry",
        "evidence_scope": "All telemetry records are measured within the offline loopback scripted-mock laboratory (synthetic provider/model costs). They validate measurement/accounting plumbing only and are not real provider invoices, live inference or real model intelligence evidence.",
        "sources": sources_meta,
        "skipped_trials": skipped,
        "pricing_registry": registry_meta,
        "formula_version": "athelia.econ.formulas.v1",
        "task_records": all_trials,
        "request_records": all_requests,
        "tool_records": all_tools,
        "tool_summary": tool_summary,
        "overall_task_economics": overall,
        "per_task": per_task,
        "per_source": per_source,
        "groups": groups,
        "availability": availability,
        "definitions": {
            "submitted_task": "one recorded lab trial (each trial is a submitted task attempt)",
            "attempted_task": "trial with at least one recorded inference request, tool operation, or non-infrastructure execution classification",
            "independently_verified_success": "acceptance command passed AND evaluation passed (if evaluated) AND runtime_task_state=='verified' when runtime verification is enabled AND failure_category=='none'",
            "total_included_expenditure_usd": "sum over requests of independent pricing-registry cost when available, else engine-computed cost fallback (source labelled per request); trials with no requests contribute 0.0; completeness reported",
            "cost_per_verified_outcome": "total_included_expenditure_usd / independently_verified_successes; undefined when successes==0",
            "failure_recovery_rate": "trials with an observed failed request or failed tool op that still reached verified success / trials with an observed failure; undefined if none observed",
            "human_intervention_rate": "trials with non-automated permission decisions / submitted tasks (scripted auto-approval decisions marked automated:true excluded)",
            "effective_cache_hit_rate": "cached_input_tokens / (cached_input_tokens + fresh_input_tokens) over request records with complete token telemetry",
            "tool_context_contribution": "heuristic estimate ceil(output_chars/4) tokens; not measured prompt-token attribution",
        },
    }


# ------------------------------------------------------------------------------------------------
# Local report rendering
# ------------------------------------------------------------------------------------------------
def _fmt(x: Any, digits: int = 4, prefix: str = "") -> str:
    if x is None:
        return "n/a"
    if isinstance(x, bool):
        return "yes" if x else "no"
    if isinstance(x, (int, float)):
        return f"{prefix}{x:.{digits}f}"
    return str(x)


def _stat_row(label: str, s: dict[str, Any], digits: int = 4, prefix: str = "") -> str:
    if not s or s.get("count", 0) == 0:
        return f"| {label} | 0 | n/a | n/a | n/a | n/a | n/a | n/a | n/a |"
    return (f"| {label} | {s['count']} | {_fmt(s.get('mean'), digits, prefix)} | {_fmt(s.get('median'), digits, prefix)} | "
            f"{_fmt(s.get('p75'), digits, prefix)} | {_fmt(s.get('p90'), digits, prefix)} | {_fmt(s.get('p95'), digits, prefix)} | "
            f"{_fmt(s.get('max'), digits, prefix)} | {_fmt(s.get('ci95_low'), digits, prefix)}–{_fmt(s.get('ci95_high'), digits, prefix)} |")


def _verified_outcome_text(v: dict[str, Any]) -> str:
    if v.get("status") == "defined":
        return f"${v['value']:.6f}"
    if v.get("status") == "undefined":
        return f"undefined ({v.get('reason')})"
    return f"unavailable ({v.get('reason')})"


def render_markdown(analysis: dict[str, Any]) -> str:
    ov = analysis["overall_task_economics"]
    lines = [
        "# Athelia Inference Telemetry & Unit Economics Report (local)",
        "",
        f"Schema: `{analysis['schema_version']}`  ·  generated {analysis['generated_at']}  ·  data classification: **{analysis['data_classification']}**",
        "",
        f"> {analysis['evidence_scope']}",
        "",
        "## Sources",
        "",
    ]
    for s in analysis.get("sources") or []:
        if s["kind"] == "lab_run":
            lines.append(f"- **{s['source_id']}** — lab run `{s.get('run_id')}`, experiment `{s.get('experiment_id')}@{s.get('experiment_version')}`, mode `{s.get('mode')}`, harness `{s.get('harness')}`")
        else:
            lines.append(f"- **{s['source_id']}** — benchmark aggregate `{s.get('path')}`, profile `{s.get('profile')}`")
    if analysis.get("skipped_trials"):
        lines.append(f"- Skipped incomplete trials: {len(analysis['skipped_trials'])}")
    pricing = analysis.get("pricing_registry") or {}
    if pricing:
        lines.append("")
        lines.append("### Pricing registry used")
        lines.append("")
        lines.append(f"- Files: {', '.join(pricing.get('files') or [])}")
        for e in pricing.get("entries") or []:
            lines.append(f"- `{e['id']}` status=**{e['status']}** (verified={e['status'] == 'verified'}), version `{e['registry_version']}`, {e['provider']}/{e['route']} {e['model']}@{e['model_revision']} ({e['currency']})")
        if pricing.get("selected_entry_override"):
            lines.append(f"- Explicit pricing entry override: `{pricing['selected_entry_override']}`")
    lines += [
        "",
        "## Task-level unit economics",
        "",
        f"- Submitted tasks: **{ov['submitted_tasks']}**  ·  attempted: **{ov['attempted_tasks']}**  ·  independently verified successes: **{ov['independently_verified_successes']}**  ·  failed/unverified: **{ov['failed_or_unverified_tasks']}**",
        f"- Total included expenditure (including failures): **${ov['total_included_expenditure_usd']:.6f}**  ·  complete: **{ov['included_expenditure_complete']}**",
        f"- Cost per submitted task: {_fmt(ov['cost_per_submitted_task_usd']['value'], 6, '$')}  ·  cost per attempted task: {_fmt(ov['cost_per_attempted_task_usd']['value'], 6, '$')}",
        f"- **Cost per verified outcome**: {_verified_outcome_text(ov['cost_per_verified_outcome'])}",
        f"- Failure rate (non-success): {_fmt(ov['failure_rate_non_success'].get('value'), 4)}  ·  recovery rate: {_fmt(ov['failure_recovery']['recovery_rate'].get('value'), 4)}  ·  human intervention rate: {_fmt(ov['human_intervention']['human_intervention_rate'].get('value'), 4)}  ·  request retry rate: {_fmt(ov['request_retry_rate'].get('value'), 4)}",
        f"- Effective cache hit rate (cached / (cached+fresh)): {_fmt(ov['effective_cache_hit_rate'], 4)} over {ov['effective_cache_hit_rate_coverage']['requests_with_complete_fresh_and_cached_tokens']}/{ov['requests_total']} requests with complete token telemetry  ·  token telemetry coverage: {ov['token_telemetry_coverage']['requests_with_complete_tokens']}/{ov['requests_total']} complete  ·  tool operations: {ov['tool_operations_total']}",
        "",
        "### Per-task aggregates",
        "",
        "| Task | Submitted | Attempted | Verified | Expenditure | $/submitted | $/verified outcome | Requests | Tokens | Cache hit | Failure rate |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for tid, t in (analysis.get("per_task") or {}).items():
        tok = t["tokens"]["total_tokens_total"]
        lines.append(
            f"| {tid} | {t['submitted_tasks']} | {t['attempted_tasks']} | {t['independently_verified_successes']} | "
            f"${t['total_included_expenditure_usd']:.6f} | {_fmt(t['cost_per_submitted_task_usd']['value'], 6, '$')} | "
            f"{_verified_outcome_text(t['cost_per_verified_outcome'])} | {t['requests_total']} | {tok if tok is not None else 'n/a'} | "
            f"{_fmt(t['effective_cache_hit_rate'], 4)} | {_fmt(t['failure_rate_non_success'].get('value'), 4)} |")
    lines += [
        "",
        "## Distributions (mean / median / p75 / p90 / p95 / max / bootstrap 95% CI of mean)",
        "",
        "| Metric | n | mean | median | p75 | p90 | p95 | max | mean CI95 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    st = ov["stats"]
    lines.append(_stat_row("Trial included cost (USD)", st["trial_cost_included_usd"], 6, "$"))
    lines.append(_stat_row("Requests per trial", st["requests_per_trial"], 2))
    lines.append(_stat_row("Total tokens per trial", st["total_tokens_per_trial"], 1))
    lines.append(_stat_row("Fresh input tokens per trial", st["fresh_input_tokens_per_trial"], 1))
    lines.append(_stat_row("Cached input tokens per trial", st["cached_input_tokens_per_trial"], 1))
    lines.append(_stat_row("Output tokens per trial", st["output_tokens_per_trial"], 1))
    lines.append(_stat_row("Reasoning tokens per trial", st["reasoning_tokens_per_trial"], 1))
    lines.append(_stat_row("Tool operations per trial", st["tool_operations_per_trial"], 2))
    lines.append(_stat_row("Effective cache hit rate per trial", st["effective_cache_hit_rate_per_trial"], 4))
    lines.append(_stat_row("Verification latency (ms)", st["verification_latency_ms"], 1))
    lines.append(_stat_row("Total task latency (ms)", st["total_latency_ms"], 1))
    lines.append(_stat_row("Request TTFT (ms)", st["request_ttft_ms"], 2))
    lines.append(_stat_row("Request total latency (ms)", st["request_total_latency_ms"], 2))
    lines.append(_stat_row("Generation throughput (tok/s)", st["request_generation_throughput_tokens_per_second"], 2))
    lines.append(_stat_row("Request included cost (USD)", st["request_included_cost_usd"], 6, "$"))
    lines += [
        "",
        "## Tool-level summary (local execution, separate from inference cost)",
        "",
        f"- Operations: {analysis['tool_summary']['total_operations']}  ·  failed: {analysis['tool_summary']['failed_operations']}  ·  repeated failures: {analysis['tool_summary']['repeated_failures']}  ·  repeated reads: {analysis['tool_summary']['repeated_reads']}  ·  duplicate searches: {analysis['tool_summary']['duplicate_searches']}  ·  permission interruptions: {analysis['tool_summary']['permission_interruptions']}  ·  verification operations: {analysis['tool_summary']['verification_operations']}",
        f"- Local tool duration total: {analysis['tool_summary']['total_duration_ms']:.1f} ms  ·  estimated context contribution: {analysis['tool_summary']['estimated_context_tokens_total']} tokens (heuristic output_chars/4 estimate)",
        "",
    ]
    if analysis["tool_summary"]["by_tool"]:
        lines += ["| Tool | Ops | Failed | Duration ms | Input bytes | Output bytes | Est. context tokens |", "|---|---:|---:|---:|---:|---:|---:|"]
        for name, t in analysis["tool_summary"]["by_tool"].items():
            lines.append(f"| {name} | {t['operations']} | {t['failed_operations']} | {t['total_duration_ms']:.1f} | {t['input_bytes']} | {t['output_bytes']} | {t['estimated_context_tokens']} |")
        lines.append("")
    lines += [
        "## Group comparisons (sample counts + uncertainty)",
        "",
    ]
    for dim_name, dim in (analysis.get("groups") or {}).items():
        lines.append(f"### {dim['dimension']}")
        lines.append("")
        lines += ["| Group | n | Verified | Verified rate (Wilson 95%) | $/submitted | $/verified outcome | Total tokens/trial mean | TTFT mean ms |", "|---|---:|---:|---|---:|---|---:|---:|"]
        for gname, g in dim["groups"].items():
            ci = g.get("verified_success_rate_interval")
            ci_s = f"{ci['low']:.3f}–{ci['high']:.3f}" if ci else "n/a"
            ttft = g["stats"]["request_ttft_ms"].get("mean")
            tok_mean = g["stats"]["total_tokens_per_trial"].get("mean")
            lines.append(
                f"| {gname} | {g['n_trials']} | {g['verified_successes']} | {_fmt(g.get('verified_success_rate'), 3)} ({ci_s}) | "
                f"{_fmt(g['cost_per_submitted_task_usd']['value'], 6, '$')} | {_verified_outcome_text(g['cost_per_verified_outcome'])} | "
                f"{_fmt(tok_mean, 1)} | {_fmt(ttft, 2)} |")
        if dim.get("comparisons"):
            lines.append("")
            for c in dim["comparisons"]:
                cst, ver = c["cost_per_trial_usd"], c["verified_success_rate"]
                lines.append(
                    f"- `{c['group_a']}` vs `{c['group_b']}`: cost/trial Δ {_fmt(cst.get('diff_mean'), 6, '$')} (CI95 {_fmt(cst.get('ci95_low'), 6, '$')}..{_fmt(cst.get('ci95_high'), 6, '$')}, n={c['sample_counts']['a']}/{c['sample_counts']['b']}); "
                    f"verified rate Δ {_fmt(ver.get('diff_mean'), 3)} (CI95 {_fmt(ver.get('ci95_low'), 3)}..{_fmt(ver.get('ci95_high'), 3)})")
        lines.append("")
    av = analysis["availability"]
    lines += [
        "## Availability and explicit unknowns",
        "",
        f"- Request records: {av['request_count']} (lifecycle events v0.2.0: {av['request_lifecycle_events_available']}, fallback: {av['request_fallback_records']})",
        f"- TTFT available: {av['request_ttft_available']}  ·  total latency available: {av['request_total_latency_available']}  ·  throughput available: {av['request_throughput_available']}",
        f"- Provider-reported cost available: {av['request_provider_reported_cost_available']} / unavailable: {av['request_provider_reported_cost_unavailable']}  ·  engine cost available: {av['request_engine_cost_available']}  ·  independent cost available: {av['request_independent_cost_available']} (unavailable: {av['request_independent_cost_unavailable']})",
        f"- Request ID available: {av['request_request_id_available']}  ·  retry info available: {av['request_retry_info_available']}  ·  token telemetry available: {av['request_token_telemetry_available']}",
        f"- Trial request telemetry: available {av['trial_request_telemetry_available']}, unavailable {av['trial_request_telemetry_unavailable']}",
        "",
        "### Unavailable field reasons",
        "",
    ]
    for k, v in av["unavailable_field_reasons"].items():
        lines.append(f"- `{k}`: {v}")
    lines += [
        "",
        "## Data classification",
        "",
        "- **Measured (offline mock)**: request tokens/timings/tool ops/task outcomes come from the offline loopback scripted-mock laboratory with runtime plugin telemetry v0.2.0.",
        "- **Provider-reported cost**: unavailable (explicit null) — the engine event stream does not expose provider invoice cost; offline mock has no real billing.",
        "- **Independently calculated cost**: computed from canonical token counts and the configured versioned pricing registry fixture; registry entry status (`synthetic_fixture` / `unverified_assumption`) is reported per request.",
        "- **Estimates**: tool context contribution is a heuristic `ceil(output_chars/4)` estimate, not measured prompt-token attribution.",
        "- **Not included here**: subscription projections are produced separately by `econ-simulate` and labelled synthetic projections.",
        "",
        "See `runtime/athelia/lab/economics/FORMULAS.md` for formulas and definitions.",
        "",
    ]
    return "\n".join(lines)


def _flatten_request(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_id": r.get("source_id"), "run_id": r.get("run_id"), "trial_id": r.get("trial_id"), "task_id": r.get("task_id"),
        "task_class": r.get("task_class"), "experiment_id": r.get("experiment_id"), "experiment_version": r.get("experiment_version"),
        "architecture": r.get("architecture"), "sequence": r.get("sequence"),
        "request_id": r.get("request_id"), "logical_step_id": r.get("logical_step_id"), "physical_attempt_id": r.get("physical_attempt_id"),
        "attempt_number": r.get("attempt_number"), "retry_count": r.get("retry_count"),
        "provider": r.get("provider"), "route": r.get("route"), "model": r.get("model"), "model_revision": r.get("model_revision"),
        "reasoning_config": json.dumps(r.get("reasoning_config"), sort_keys=True) if r.get("reasoning_config") is not None else None,
        "status": r.get("status"), "finish_reason": r.get("finish_reason"), "error_classification": r.get("error_classification"),
        "fresh_input_tokens": r.get("fresh_input_tokens"), "cached_input_tokens": r.get("cached_input_tokens"),
        "cache_write_tokens": r.get("cache_write_tokens"), "output_tokens": r.get("output_tokens"),
        "reasoning_tokens": r.get("reasoning_tokens"), "total_tokens": r.get("total_tokens"), "billable_tokens": r.get("billable_tokens"),
        "tokens_status": r.get("tokens_status"),
        "provider_reported_cost_usd": r.get("provider_reported_cost_usd"),
        "provider_reported_cost_status": (r.get("provider_reported_cost") or {}).get("status"),
        "engine_computed_cost_usd": r.get("engine_computed_cost_usd"),
        "independently_calculated_cost_usd": r.get("independently_calculated_cost_usd"),
        "independent_cost_status": (r.get("independently_calculated_cost") or {}).get("status"),
        "independent_cost_reason": (r.get("independently_calculated_cost") or {}).get("reason"),
        "pricing_entry_id": r.get("pricing_entry_id"), "pricing_version": r.get("pricing_version"),
        "pricing_status": r.get("pricing_status"), "price_verified": r.get("price_verified"),
        "cost_reconciliation_status": (r.get("cost_reconciliation") or {}).get("status"),
        "ttft_ms": r.get("ttft_ms"), "total_latency_ms": r.get("total_latency_ms"), "generation_ms": r.get("generation_ms"),
        "generation_throughput_tokens_per_second": r.get("generation_throughput_tokens_per_second"),
        "cache_hit_rate_of_input_tokens": (r.get("cache") or {}).get("cache_hit_rate_of_input_tokens"),
        "telemetry_source": r.get("telemetry_source"), "tokens_status_detail": r.get("tokens_unavailable_reason"),
        "data_classification": r.get("data_classification"),
    }


def _flatten_tool(t: dict[str, Any]) -> dict[str, Any]:
    le = t.get("local_execution_vs_inference") or {}
    return {
        "source_id": t.get("source_id"), "run_id": t.get("run_id"), "trial_id": t.get("trial_id"), "task_id": t.get("task_id"),
        "architecture": t.get("architecture"), "index": t.get("index"), "step_index": t.get("step_index"), "call_id": t.get("call_id"),
        "tool": t.get("tool"), "tool_class": t.get("tool_class"), "status": t.get("status"), "exit_code": t.get("exit_code"),
        "failed": t.get("failed"), "error": t.get("error"), "duration_ms": t.get("duration_ms"),
        "input_bytes": t.get("input_bytes"), "input_chars": t.get("input_chars"),
        "output_bytes": t.get("output_bytes"), "output_chars": t.get("output_chars"),
        "context_contribution_tokens_estimate": t.get("context_contribution_tokens_estimate"),
        "repeated_read": t.get("repeated_read"), "duplicate_search": t.get("duplicate_search"),
        "repeated_failure": t.get("repeated_failure"), "permission_interruption": t.get("permission_interruption"),
        "verification_operation": t.get("verification_operation"),
        "files_accessed": ";".join(t.get("files_accessed") or []), "files_changed": ";".join(t.get("files_changed") or []),
        "local_tool_duration_ms": le.get("local_tool_duration_ms"),
        "inference_cost_attributed_to_tool_usd": le.get("inference_cost_attributed_to_tool_usd"),
        "external_tool_billing_status": le.get("external_tool_billing_status"),
        "data_classification": t.get("data_classification"),
    }


def _flatten_task(t: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_id": t.get("source_id"), "run_id": t.get("run_id"), "trial_id": t.get("trial_id"), "task_id": t.get("task_id"),
        "task_class": t.get("task_class"), "task_version": t.get("task_version"),
        "experiment_id": t.get("experiment_id"), "experiment_version": t.get("experiment_version"),
        "architecture": t.get("architecture"), "harness": t.get("harness"), "provider": t.get("provider"),
        "model": t.get("model"), "model_revision": t.get("model_revision"),
        "classification": t.get("classification"), "failure_category": t.get("failure_category"),
        "submitted": t.get("submitted"), "attempted": t.get("attempted"),
        "independently_verified_success": t.get("independently_verified_success"),
        "failed_verification": t.get("failed_verification"),
        "total_included_expenditure_usd": t.get("total_included_expenditure_usd"),
        "included_expenditure_complete": t.get("included_expenditure_complete"),
        "included_expenditure_sources": json.dumps(t.get("included_expenditure_sources"), sort_keys=True),
        "unavailable_cost_requests": t.get("unavailable_cost_requests"),
        "independently_calculated_cost_total_usd": t.get("independently_calculated_cost_total_usd"),
        "engine_computed_cost_total_usd": t.get("engine_computed_cost_total_usd"),
        "engine_usage_ledger_cost_usd": t.get("engine_usage_ledger_cost_usd"),
        "requests": t.get("requests"), "failed_requests": t.get("failed_requests"), "retried_requests": t.get("retried_requests"),
        "fresh_input_tokens": t.get("fresh_input_tokens"), "cached_input_tokens": t.get("cached_input_tokens"),
        "cache_write_tokens": t.get("cache_write_tokens"), "output_tokens": t.get("output_tokens"),
        "reasoning_tokens": t.get("reasoning_tokens"), "total_tokens": t.get("total_tokens"),
        "effective_cache_hit_rate": t.get("effective_cache_hit_rate"),
        "tool_operations": t.get("tool_operations"), "tool_total_duration_ms": t.get("tool_total_duration_ms"),
        "tool_failed_operations": t.get("tool_failed_operations"), "tool_repeated_reads": t.get("tool_repeated_reads"),
        "tool_duplicate_searches": t.get("tool_duplicate_searches"), "tool_repeated_failures": t.get("tool_repeated_failures"),
        "tool_permission_interruptions": t.get("tool_permission_interruptions"),
        "tool_verification_operations": t.get("tool_verification_operations"),
        "total_latency_ms": t.get("total_latency_ms"), "verification_latency_ms": t.get("verification_latency_ms"),
        "inference_requests_latency_sum_ms": t.get("inference_requests_latency_sum_ms"),
        "failure_encountered": t.get("failure_encountered"),
        "recovered_from_encountered_failure": t.get("recovered_from_encountered_failure"),
        "human_intervention_required": t.get("human_intervention_required"),
        "request_telemetry_source": t.get("request_telemetry_source"),
        "request_telemetry_available": t.get("request_telemetry_available"),
        "data_classification": t.get("data_classification"),
    }


CATEGORY_FIELDS = {
    "requests": list(_flatten_request({}).keys()),
    "tools": list(_flatten_tool({}).keys()),
    "tasks": list(_flatten_task({}).keys()),
}


def _write_csv(path: Path, fields: list[str], rows: list[dict[str, Any]]) -> None:
    import csv
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    for row in rows:
        w.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in fields})
    path.write_text(buf.getvalue(), encoding="utf-8", newline="")


def write_exports(
    analysis: dict[str, Any], *, out_json: str | Path | None = None, out_jsonl: str | Path | None = None,
    out_csv_dir: str | Path | None = None, out_md: str | Path | None = None,
) -> dict[str, str]:
    written: dict[str, str] = {}
    if out_json:
        p = Path(out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(analysis, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written["json"] = str(p)
    if out_jsonl:
        p = Path(out_jsonl)
        p.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({
            "record_type": "analysis_meta", "schema_version": analysis["schema_version"],
            "generated_at": analysis["generated_at"], "data_classification": analysis["data_classification"],
            "sources": analysis.get("sources"), "pricing_registry": analysis.get("pricing_registry"),
        }, ensure_ascii=False)]
        for r in analysis["task_records"]:
            lines.append(json.dumps(r, ensure_ascii=False))
        for r in analysis["request_records"]:
            lines.append(json.dumps(r, ensure_ascii=False))
        for r in analysis["tool_records"]:
            lines.append(json.dumps(r, ensure_ascii=False))
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written["jsonl"] = str(p)
    if out_csv_dir:
        d = Path(out_csv_dir)
        d.mkdir(parents=True, exist_ok=True)
        _write_csv(d / "requests.csv", CATEGORY_FIELDS["requests"], [_flatten_request(r) for r in analysis["request_records"]])
        _write_csv(d / "tools.csv", CATEGORY_FIELDS["tools"], [_flatten_tool(r) for r in analysis["tool_records"]])
        _write_csv(d / "tasks.csv", CATEGORY_FIELDS["tasks"], [_flatten_task(r) for r in analysis["task_records"]])
        written["csv_dir"] = str(d)
    if out_md:
        p = Path(out_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render_markdown(analysis), encoding="utf-8")
        written["markdown"] = str(p)
    return written


def format_analysis_text(analysis: dict[str, Any]) -> str:
    ov = analysis["overall_task_economics"]
    lines = [
        f"Analysis {analysis['schema_version']}  data_classification={analysis['data_classification']}",
        f"Sources: {len(analysis.get('sources') or [])}  trials={len(analysis['task_records'])}  requests={len(analysis['request_records'])}  tools={len(analysis['tool_records'])}",
        f"Submitted={ov['submitted_tasks']} attempted={ov['attempted_tasks']} verified_successes={ov['independently_verified_successes']}",
        f"Total included expenditure=${ov['total_included_expenditure_usd']:.6f} complete={ov['included_expenditure_complete']}",
        f"Cost/submitted={_fmt(ov['cost_per_submitted_task_usd']['value'], 6, '$')}  Cost/attempted={_fmt(ov['cost_per_attempted_task_usd']['value'], 6, '$')}  Cost/verified outcome={_verified_outcome_text(ov['cost_per_verified_outcome'])}",
        f"Effective cache hit rate={_fmt(ov['effective_cache_hit_rate'], 4)}  request retry rate={_fmt(ov['request_retry_rate'].get('value'), 4)}  recovery rate={_fmt(ov['failure_recovery']['recovery_rate'].get('value'), 4)}  human intervention rate={_fmt(ov['human_intervention']['human_intervention_rate'].get('value'), 4)}",
    ]
    for tid, t in (analysis.get("per_task") or {}).items():
        lines.append(f"  task {tid}: submitted={t['submitted_tasks']} verified={t['independently_verified_successes']} cost=${t['total_included_expenditure_usd']:.6f} cost/verified={_verified_outcome_text(t['cost_per_verified_outcome'])}")
    return "\n".join(lines)
