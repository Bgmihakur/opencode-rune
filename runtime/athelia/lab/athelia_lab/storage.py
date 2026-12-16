"""Versioned run directories, result records, summaries, comparison and export."""
from __future__ import annotations

import csv
import io
import json
import os
import re
import secrets
import shutil
import time
from collections import Counter
from pathlib import Path
from typing import Any

from . import (
    COMPARISON_SCHEMA,
    LAB_VERSION,
    RESULT_FORMAT,
    RUN_SCHEMA,
    SUMMARY_SCHEMA,
    TRIAL_SCHEMA,
)
from .util import (
    IS_WINDOWS,
    atomic_write_json,
    atomic_write_text,
    now_iso,
    read_json,
    remove_tree,
    sha256_json,
    utc_stamp,
)

CLASSIFICATIONS = ["success", "failed_verification", "interrupted", "budget_exhausted", "tool_failure", "agent_error", "infra_error"]
AGENT_FAILURE_CLASSES = ["failed_verification", "interrupted", "budget_exhausted", "tool_failure", "agent_error"]
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class StorageError(RuntimeError):
    pass


def default_runs_dir() -> Path:
    env = os.environ.get("ATHELIA_LAB_RUNS_DIR")
    if env and env.strip():
        return Path(env.strip()).expanduser().resolve()
    return (Path.home() / ".athelia" / "lab" / "runs").resolve()


def new_run_id(experiment_id: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", experiment_id).strip("-") or "experiment"
    return f"{base[:64]}-{utc_stamp().lower()}-{secrets.token_hex(3)}"


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id):
        raise StorageError("run id must match [A-Za-z0-9][A-Za-z0-9._-]*")
    return run_id


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        if IS_WINDOWS:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == STILL_ACTIVE
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except Exception:
        return False


class RunLock:
    def __init__(self, run_dir: Path):
        self.run_dir = Path(run_dir)
        self.path = self.run_dir / "run.lock"
        self.acquired = False

    def acquire(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                payload = json.dumps({"pid": os.getpid(), "started_at": now_iso(), "host": os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "unknown"})
                os.write(fd, payload.encode("utf-8"))
                os.close(fd)
                self.acquired = True
                return
            except FileExistsError:
                try:
                    info = read_json(self.path)
                    pid = int(info.get("pid", 0))
                except Exception:
                    info, pid = {}, 0
                if pid and _pid_alive(pid):
                    raise StorageError(f"run directory is locked by live process pid={pid} ({self.path})")
                # Stale lock from a killed runner: remove and retry.
                try:
                    self.path.unlink()
                except Exception:
                    pass
            except Exception as e:
                raise StorageError(f"could not acquire run lock {self.path}: {e}") from e
        raise StorageError(f"could not acquire run lock {self.path}")

    def release(self) -> None:
        if self.acquired:
            try:
                self.path.unlink()
            except Exception:
                pass
            self.acquired = False

    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


def resolve_run_dir(ref: str, runs_dir: Path | None = None) -> Path:
    p = Path(ref)
    if (p / "run.json").is_file():
        return p.resolve()
    rd = Path(runs_dir) if runs_dir else default_runs_dir()
    cand = rd / ref
    if (cand / "run.json").is_file():
        return cand.resolve()
    # Unique prefix match among runs
    if rd.is_dir():
        matches = [d for d in sorted(rd.iterdir()) if d.is_dir() and d.name.startswith(ref) and (d / "run.json").is_file()]
        if len(matches) == 1:
            return matches[0].resolve()
        if len(matches) > 1:
            raise StorageError(f"run reference {ref!r} is ambiguous: {[m.name for m in matches]}")
    raise StorageError(f"run not found: {ref!r} (runs dir {rd})")


def build_plan(resolved: dict[str, Any]) -> list[dict[str, Any]]:
    plan = []
    index = 0
    for task in resolved["tasks"]:
        for rep in range(1, resolved["experiment"]["repetitions"] + 1):
            trial_id = f"t{index:03d}-{task['id']}-r{rep}"
            key_payload = {
                "schema": TRIAL_SCHEMA,
                "config_fingerprint": resolved["config_fingerprint"],
                "task_id": task["id"],
                "task_version": task["version"],
                "repetition": rep,
                "seed": resolved["experiment"]["seed"],
                "trial_id": trial_id,
            }
            plan.append({
                "trial_id": trial_id,
                "index": index,
                "task_id": task["id"],
                "task_version": task["version"],
                "repetition": rep,
                "seed": resolved["experiment"]["seed"],
                "trial_key": sha256_json(key_payload),
            })
            index += 1
    return plan


def create_run(
    resolved: dict[str, Any],
    runs_dir: Path,
    run_id: str | None = None,
    experiment_path: str | None = None,
    experiment_file_sha256: str | None = None,
    engine_info: dict[str, Any] | None = None,
    platform_info: dict[str, Any] | None = None,
) -> Path:
    rd = Path(runs_dir)
    rd.mkdir(parents=True, exist_ok=True)
    exp = resolved["experiment"]
    rid = validate_run_id(run_id) if run_id else new_run_id(exp["id"])
    run_dir = rd / rid
    if run_dir.exists():
        raise StorageError(f"run directory already exists: {run_dir} (use 'resume' or choose another --run-id)")
    run_dir.mkdir(parents=True)
    (run_dir / "trials").mkdir()
    (run_dir / "workspaces").mkdir()
    (run_dir / "config").mkdir()
    atomic_write_json(run_dir / "config" / "experiment.json", exp)
    atomic_write_json(run_dir / "config" / "suite.json", resolved["suite"])
    plan = build_plan(resolved)
    now = now_iso()
    run_doc = {
        "schema_version": RUN_SCHEMA,
        "result_format": RESULT_FORMAT,
        "run_id": rid,
        "status": "running",
        "created_at": now,
        "updated_at": now,
        "lab_version": LAB_VERSION,
        "experiment": exp,
        "suite": resolved["suite"],
        "suite_digest": resolved["suite_digest"],
        "fixture_revision": exp["repository_fixture_revision"],
        "fixture_digest": resolved["fixture_digest"],
        "mode": resolved["mode"],
        "config_fingerprint": resolved["config_fingerprint"],
        "fingerprint_payload": resolved["fingerprint_payload"],
        "source": {
            "experiment_path": experiment_path,
            "experiment_file_sha256": experiment_file_sha256,
            "requested_task_filter": resolved.get("requested_task_filter"),
            "repetitions_override": resolved.get("repetitions_override"),
        },
        "provenance": {
            "lab_version": LAB_VERSION,
            "result_format": RESULT_FORMAT,
            "plugins": resolved["plugins"],
            "engine": engine_info or {},
            "environment": platform_info or {},
        },
        "retention": exp["retention"],
        "plan": plan,
        "trial_keys": {p["trial_id"]: p["trial_key"] for p in plan},
    }
    atomic_write_json(run_dir / "run.json", run_doc)
    return run_dir


def load_run(run_dir: Path) -> dict[str, Any]:
    doc = read_json(Path(run_dir) / "run.json")
    if not isinstance(doc, dict) or doc.get("schema_version") != RUN_SCHEMA:
        raise StorageError(f"unrecognized run format in {run_dir / 'run.json'}")
    return doc


def save_run(run_dir: Path, run_doc: dict[str, Any]) -> None:
    run_doc["updated_at"] = now_iso()
    atomic_write_json(Path(run_dir) / "run.json", run_doc)


def trial_dir(run_dir: Path, trial_id: str) -> Path:
    return Path(run_dir) / "trials" / trial_id


def load_trial_result(run_dir: Path, trial_id: str, expected_key: str | None = None) -> dict[str, Any] | None:
    """Return a verified terminal trial record, or None if absent/corrupt/mismatched."""
    p = trial_dir(run_dir, trial_id) / "trial.json"
    if not p.is_file():
        return None
    try:
        doc = read_json(p)
    except Exception:
        return None
    if not isinstance(doc, dict) or doc.get("schema_version") != TRIAL_SCHEMA:
        return None
    if doc.get("trial_id") != trial_id:
        return None
    if expected_key is not None and doc.get("trial_key") != expected_key:
        return None
    if doc.get("classification") not in CLASSIFICATIONS:
        return None
    return doc


def quarantine_trial_dir(run_dir: Path, trial_id: str) -> Path | None:
    td = trial_dir(run_dir, trial_id)
    if not td.exists():
        return None
    dest = td.parent / f"{trial_id}.corrupt-{utc_stamp().lower()}-{secrets.token_hex(2)}"
    try:
        os.replace(td, dest)
        return dest
    except Exception:
        return None


def write_trial_result(run_dir: Path, trial: dict[str, Any]) -> None:
    td = trial_dir(run_dir, trial["trial_id"])
    td.mkdir(parents=True, exist_ok=True)
    trial["schema_version"] = TRIAL_SCHEMA
    atomic_write_json(td / "trial.json", trial)


def collect_trials(run_dir: Path, run_doc: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for p in run_doc.get("plan", []):
        t = load_trial_result(run_dir, p["trial_id"], run_doc.get("trial_keys", {}).get(p["trial_id"]))
        if t is not None:
            out.append(t)
    return out


def _usage_total(steps: list[dict[str, Any]]) -> dict[str, Any]:
    tot = {
        "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 0,
        "cost_usd": 0.0,
    }
    for s in steps:
        u = s.get("usage") or {}
        for k in ["input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens"]:
            v = u.get(k)
            if isinstance(v, (int, float)):
                tot[k] += v
        c = s.get("cost_usd")
        if isinstance(c, (int, float)):
            tot["cost_usd"] += float(c)
    tot["cost_usd"] = round(tot["cost_usd"], 9)
    return tot


def build_summary(run_doc: dict[str, Any], trials: list[dict[str, Any]]) -> dict[str, Any]:
    plan = run_doc.get("plan", [])
    counts = {c: 0 for c in CLASSIFICATIONS}
    agent_failures = 0
    infra_failures = 0
    total_usage = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "total_tokens": 0, "cost_usd": 0.0}
    total_steps = 0
    total_tool_ops = 0
    total_duration_ms = 0
    verified_trials = 0
    acceptance_passed = 0
    evaluation_passed = 0
    per_task: dict[str, dict[str, Any]] = {}
    ief_events = Counter()
    ief_saved_chars = 0
    ief_dedup_saved = 0
    ief_compaction_saved = 0
    ief_hints = 0
    ief_effort = []
    exp_provider = (run_doc.get("experiment") or {}).get("provider") or {}
    is_velona = isinstance(exp_provider, dict) and exp_provider.get("id") == "velona"
    inr_totals = {
        "currency": "INR", "requests_upstream_attempts": 0, "requests_completed_with_usage": 0,
        "requests_usage_unavailable_conservative": 0, "requests_failed_conservative": 0,
        "budget_rejections_before_dispatch": 0, "calculated_provider_usage_cost_inr": 0.0,
        "conservative_charge_from_events_inr": 0.0, "total_inference_expenditure_inr": 0.0,
        "fresh_input_tokens": 0, "cached_input_tokens": 0, "reasoning_tokens": 0, "output_tokens": 0,
    }
    for t in trials:
        tid = t.get("task_id", "unknown")
        cls = t.get("classification", "infra_error")
        counts[cls] = counts.get(cls, 0) + 1
        if t.get("failure_category") == "infrastructure":
            infra_failures += 1
        elif cls in AGENT_FAILURE_CLASSES:
            agent_failures += 1
        usage = (t.get("measurements") or {}).get("usage") or _usage_total((t.get("measurements") or {}).get("model_steps") or [])
        for k in total_usage:
            v = usage.get(k)
            if isinstance(v, (int, float)):
                total_usage[k] += v
        steps = (t.get("measurements") or {}).get("model_steps") or []
        tool_ops = (t.get("measurements") or {}).get("tool_operations") or []
        total_steps += len(steps)
        total_tool_ops += len(tool_ops)
        dur = t.get("duration_ms")
        if isinstance(dur, (int, float)):
            total_duration_ms += dur
        if (t.get("evaluation") or {}).get("passed"):
            evaluation_passed += 1
        if (t.get("acceptance") or {}).get("passed"):
            acceptance_passed += 1
        ver = t.get("verification") or {}
        rt_state = ver.get("runtime_task_state")
        if rt_state == "verified":
            verified_trials += 1
        pt = per_task.setdefault(tid, {
            "trials": 0, "success": 0, "counts": {c: 0 for c in CLASSIFICATIONS},
            "acceptance_passed": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0,
            "model_steps": 0, "tool_operations": 0, "duration_ms": 0, "digests": [],
        })
        pt["trials"] += 1
        pt["counts"][cls] = pt["counts"].get(cls, 0) + 1
        if cls == "success":
            pt["success"] += 1
        if (t.get("acceptance") or {}).get("passed"):
            pt["acceptance_passed"] += 1
        pt["cost_usd"] += float(usage.get("cost_usd", 0.0) or 0.0)
        pt["input_tokens"] += int(usage.get("input_tokens", 0) or 0)
        pt["output_tokens"] += int(usage.get("output_tokens", 0) or 0)
        pt["model_steps"] += len(steps)
        pt["tool_operations"] += len(tool_ops)
        pt["duration_ms"] += int(dur or 0)
        if cls != "infra_error" and t.get("reproducibility_digest"):
            pt["digests"].append(t["reproducibility_digest"])
        va = (t.get("measurements") or {}).get("velona_accounting")
        if isinstance(va, dict) and va.get("status") == "measured_velona_proxy_inr_accounting":
            req = va.get("requests") or {}
            inr_totals["requests_upstream_attempts"] += int(req.get("proxy_upstream_attempts") or 0)
            inr_totals["requests_completed_with_usage"] += int(req.get("completed_with_usage") or 0)
            inr_totals["requests_usage_unavailable_conservative"] += int(req.get("usage_unavailable_conservative") or 0)
            inr_totals["requests_failed_conservative"] += int(req.get("upstream_or_transport_failures_conservative") or 0)
            inr_totals["budget_rejections_before_dispatch"] += int(req.get("budget_rejections_before_dispatch") or 0)
            ct = va.get("cost_totals") or {}
            inr_totals["calculated_provider_usage_cost_inr"] += float(ct.get("calculated_provider_usage_cost_inr") or 0.0)
            inr_totals["conservative_charge_from_events_inr"] += float(ct.get("conservative_charge_from_events_inr") or 0.0)
            inr_totals["total_inference_expenditure_inr"] += float(ct.get("total_inference_expenditure_inr") or 0.0)
            tt = va.get("token_totals") or {}
            for src, dst in (("fresh_input_tokens", "fresh_input_tokens"), ("cached_input_tokens", "cached_input_tokens"),
                             ("reasoning_tokens", "reasoning_tokens"), ("output_tokens", "output_tokens")):
                inr_totals[dst] += int(tt.get(src) or 0)
            pt["cost_inr"] = round(float(pt.get("cost_inr") or 0.0) + float((va.get("cost_totals") or {}).get("calculated_provider_usage_cost_inr") or 0.0), 6)
        ief = (t.get("measurements") or {}).get("ief") or {}
        for ev in ief.get("events") or []:
            name = ev.get("event") or "unknown"
            ief_events[name] += 1
            if name == "tool_output.compacted":
                ief_compaction_saved += int(ev.get("savedChars") or 0)
            elif name == "observation.dedup":
                ief_dedup_saved += int(ev.get("elidedChars") or 0)
            elif name == "failure_hint.injected":
                ief_hints += 1
            elif name == "adaptive_effort.selected":
                ief_effort.append({"requestIndex": ev.get("requestIndex"), "effort": ev.get("effort"), "reason": ev.get("reason")})
    total_usage["cost_usd"] = round(total_usage["cost_usd"], 9)
    for k in ("calculated_provider_usage_cost_inr", "conservative_charge_from_events_inr", "total_inference_expenditure_inr"):
        inr_totals[k] = round(inr_totals[k], 6)
    for pt in per_task.values():
        pt["cost_usd"] = round(pt["cost_usd"], 9)
        pt["success_rate"] = pt["success"] / pt["trials"] if pt["trials"] else 0.0
        pt["acceptance_rate"] = pt["acceptance_passed"] / pt["trials"] if pt["trials"] else 0.0
        pt["mean_cost_usd"] = round(pt["cost_usd"] / pt["trials"], 9) if pt["trials"] else 0.0
        pt["mean_duration_ms"] = round(pt["duration_ms"] / pt["trials"], 2) if pt["trials"] else 0.0
        dig = pt.pop("digests", [])
        pt["reproducibility"] = {
            "repeated_trials": len(dig),
            "unique_digests": len(set(dig)),
            "consistent": (len(set(dig)) == 1) if len(dig) >= 2 else None,
        }
    ief_total_saved = ief_compaction_saved + ief_dedup_saved
    per_task_consistent = [pt["reproducibility"]["consistent"] for pt in per_task.values() if pt["reproducibility"]["consistent"] is not None]
    n = len(trials)
    summary = {
        "schema_version": SUMMARY_SCHEMA,
        "result_format": RESULT_FORMAT,
        "run_id": run_doc.get("run_id"),
        "experiment_id": (run_doc.get("experiment") or {}).get("id"),
        "experiment_version": (run_doc.get("experiment") or {}).get("version"),
        "mode": run_doc.get("mode"),
        "config_fingerprint": run_doc.get("config_fingerprint"),
        "lab_version": LAB_VERSION,
        "generated_at": now_iso(),
        "planned_trials": len(plan),
        "completed_trials": n,
        "status": run_doc.get("status", "running"),
        "counts": counts,
        "success_rate": (counts.get("success", 0) / n) if n else 0.0,
        "acceptance_rate": (acceptance_passed / n) if n else 0.0,
        "evaluation_pass_rate": (evaluation_passed / n) if n else 0.0,
        "runtime_verified_trials": verified_trials,
        "failures": {"agent": agent_failures, "infrastructure": infra_failures},
        "totals": {
            **total_usage,
            "model_steps": total_steps,
            "tool_operations": total_tool_ops,
            "duration_ms": total_duration_ms,
            **({"cost_inr": inr_totals["calculated_provider_usage_cost_inr"],
                "total_inference_expenditure_inr": inr_totals["total_inference_expenditure_inr"]} if is_velona else {}),
        },
        "velona_inr_accounting": inr_totals if is_velona else None,
        "per_task": per_task,
        "reproducibility": {
            "consistent": all(per_task_consistent) if per_task_consistent else None,
            "tasks_checked": len(per_task_consistent),
        },
        "ief": {
            "components": [c["id"] for c in (run_doc.get("experiment") or {}).get("ief_components", [])],
            "events": dict(sorted(ief_events.items())),
            "compaction_saved_chars": ief_compaction_saved,
            "dedup_saved_chars": ief_dedup_saved,
            "total_saved_chars": ief_total_saved,
            "failure_hints_injected": ief_hints,
            "effort_decisions": ief_effort,
        },
        "offline_mock_only": not is_velona,
        "evidence_scope": (
            "Genuine provider trials routed through the local Velona billing-guard proxy. Outcomes depend on the live provider/model; results are not scripted-mock evidence. Provider-reported usage and independently calculated INR cost are recorded separately from any wallet statement."
            if is_velona else
            "Offline scripted-mock results validate laboratory correctness only; they are not evidence of real model intelligence."
        ),
    }
    return summary


def write_summary(run_dir: Path, summary: dict[str, Any]) -> None:
    atomic_write_json(Path(run_dir) / "summary.json", summary)


def _metric_value(summary: dict[str, Any], key: str) -> Any:
    c = summary.get("counts") or {}
    t = summary.get("totals") or {}
    ief = summary.get("ief") or {}
    n = summary.get("completed_trials") or 0
    mapping = {
        "trials": n,
        "success": c.get("success", 0),
        "failed_verification": c.get("failed_verification", 0),
        "interrupted": c.get("interrupted", 0),
        "budget_exhausted": c.get("budget_exhausted", 0),
        "tool_failure": c.get("tool_failure", 0),
        "agent_error": c.get("agent_error", 0),
        "infra_error": c.get("infra_error", 0),
        "success_rate": summary.get("success_rate", 0.0),
        "acceptance_rate": summary.get("acceptance_rate", 0.0),
        "evaluation_pass_rate": summary.get("evaluation_pass_rate", 0.0),
        "agent_failures": (summary.get("failures") or {}).get("agent", 0),
        "infrastructure_failures": (summary.get("failures") or {}).get("infrastructure", 0),
        "cost_usd": t.get("cost_usd", 0.0),
        "mean_cost_usd": (t.get("cost_usd", 0.0) / n) if n else 0.0,
        "input_tokens": t.get("input_tokens", 0),
        "mean_input_tokens": (t.get("input_tokens", 0) / n) if n else 0.0,
        "output_tokens": t.get("output_tokens", 0),
        "reasoning_tokens": t.get("reasoning_tokens", 0),
        "total_tokens": t.get("total_tokens", 0),
        "model_steps": t.get("model_steps", 0),
        "tool_operations": t.get("tool_operations", 0),
        "duration_ms": t.get("duration_ms", 0),
        "mean_duration_ms": (t.get("duration_ms", 0) / n) if n else 0.0,
        "runtime_verified_trials": summary.get("runtime_verified_trials", 0),
        "ief_saved_chars": ief.get("total_saved_chars", 0),
        "ief_compaction_saved_chars": ief.get("compaction_saved_chars", 0),
        "ief_dedup_saved_chars": ief.get("dedup_saved_chars", 0),
        "ief_failure_hints": ief.get("failure_hints_injected", 0),
    }
    return mapping.get(key)


COMPARISON_KEYS = [
    "trials", "success", "success_rate", "acceptance_rate", "evaluation_pass_rate",
    "failed_verification", "interrupted", "budget_exhausted", "tool_failure", "agent_error", "infra_error",
    "agent_failures", "infrastructure_failures", "runtime_verified_trials",
    "cost_usd", "mean_cost_usd", "input_tokens", "mean_input_tokens", "output_tokens", "reasoning_tokens",
    "total_tokens", "model_steps", "tool_operations", "duration_ms", "mean_duration_ms",
    "ief_saved_chars", "ief_compaction_saved_chars", "ief_dedup_saved_chars", "ief_failure_hints",
]


def build_comparison(run_a: dict[str, Any], summary_a: dict[str, Any], run_b: dict[str, Any], summary_b: dict[str, Any]) -> dict[str, Any]:
    metrics_a = {k: _metric_value(summary_a, k) for k in COMPARISON_KEYS}
    metrics_b = {k: _metric_value(summary_b, k) for k in COMPARISON_KEYS}
    deltas = {}
    for k in COMPARISON_KEYS:
        a, b = metrics_a[k], metrics_b[k]
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            d = b - a
            pct = (d / a * 100.0) if a not in (0, 0.0) else None
            deltas[k] = {"a": a, "b": b, "delta": d, "pct_change": pct}
    task_ids = sorted(set((summary_a.get("per_task") or {}).keys()) | set((summary_b.get("per_task") or {}).keys()))
    per_task = {}
    for tid in task_ids:
        pa = (summary_a.get("per_task") or {}).get(tid)
        pb = (summary_b.get("per_task") or {}).get(tid)
        per_task[tid] = {
            "a": None if pa is None else {k: pa.get(k) for k in ["trials", "success", "success_rate", "acceptance_rate", "counts", "cost_usd", "input_tokens", "output_tokens", "model_steps", "tool_operations", "reproducibility"]},
            "b": None if pb is None else {k: pb.get(k) for k in ["trials", "success", "success_rate", "acceptance_rate", "counts", "cost_usd", "input_tokens", "output_tokens", "model_steps", "tool_operations", "reproducibility"]},
        }
    return {
        "schema_version": COMPARISON_SCHEMA,
        "generated_at": now_iso(),
        "offline_mock_only": True,
        "interpretation": "Offline scripted-mock comparison validates laboratory mechanics and measurement only; it is not evidence of real model intelligence or real provider economics.",
        "a": {
            "run_id": run_a.get("run_id"), "experiment_id": (run_a.get("experiment") or {}).get("id"),
            "experiment_version": (run_a.get("experiment") or {}).get("version"),
            "mode": run_a.get("mode"), "config_fingerprint": run_a.get("config_fingerprint"),
            "harness": (run_a.get("experiment") or {}).get("harness"),
            "ief_components": [c["id"] for c in (run_a.get("experiment") or {}).get("ief_components", [])],
            "reproducibility": summary_a.get("reproducibility"),
        },
        "b": {
            "run_id": run_b.get("run_id"), "experiment_id": (run_b.get("experiment") or {}).get("id"),
            "experiment_version": (run_b.get("experiment") or {}).get("version"),
            "mode": run_b.get("mode"), "config_fingerprint": run_b.get("config_fingerprint"),
            "harness": (run_b.get("experiment") or {}).get("harness"),
            "ief_components": [c["id"] for c in (run_b.get("experiment") or {}).get("ief_components", [])],
            "reproducibility": summary_b.get("reproducibility"),
        },
        "metrics": metrics_a,
        "metrics_b": metrics_b,
        "deltas": deltas,
        "per_task": per_task,
    }


def format_summary_text(run: dict[str, Any], summary: dict[str, Any]) -> str:
    c = summary.get("counts") or {}
    t = summary.get("totals") or {}
    lines = [
        f"Run: {summary.get('run_id')}  [{summary.get('status')}]",
        f"Experiment: {summary.get('experiment_id')}@{summary.get('experiment_version')}  mode={summary.get('mode')}",
        f"Fingerprint: {summary.get('config_fingerprint')}",
        f"Trials: {summary.get('completed_trials')}/{summary.get('planned_trials')}  success={c.get('success',0)} acceptance_rate={summary.get('acceptance_rate',0):.2f}",
        "Classifications: " + ", ".join(f"{k}={c.get(k,0)}" for k in CLASSIFICATIONS),
        f"Failures: agent={((summary.get('failures') or {}).get('agent',0))} infrastructure={((summary.get('failures') or {}).get('infrastructure',0))}",
        f"Cost (offline mock): ${t.get('cost_usd',0):.6f}  Input tokens={t.get('input_tokens',0)}  Output tokens={t.get('output_tokens',0)}  Reasoning tokens={t.get('reasoning_tokens',0)}",
        f"Model steps={t.get('model_steps',0)}  Tool ops={t.get('tool_operations',0)}  Avg duration={ (t.get('duration_ms',0)/max(1,summary.get('completed_trials') or 1)):.0f} ms",
        f"Reproducibility: {summary.get('reproducibility')}",
    ]
    ief = summary.get("ief") or {}
    if ief.get("components"):
        lines.append(f"IEF components: {', '.join(ief['components'])}  saved_chars={ief.get('total_saved_chars',0)} hints={ief.get('failure_hints_injected',0)} events={ief.get('events')}")
    lines.append(f"Evidence scope: {summary.get('evidence_scope')}")
    per = summary.get("per_task") or {}
    if per:
        lines.append("Per task:")
        for tid, p in per.items():
            lines.append(f"  {tid}: trials={p['trials']} success={p['success']} acceptance={p['acceptance_passed']}/{p['trials']} cost=${p['cost_usd']:.6f} input_tokens={p['input_tokens']} steps={p['model_steps']} ops={p['tool_operations']} digests_unique={p['reproducibility']['unique_digests']}")
    return "\n".join(lines)


def format_comparison_text(cmp: dict[str, Any]) -> str:
    a, b = cmp["a"], cmp["b"]
    lines = [
        "Comparison (offline scripted mock; laboratory correctness only, not intelligence evidence)",
        f"A: {a['run_id']}  experiment={a['experiment_id']}  mode={a['mode']}  fingerprint={(a.get('config_fingerprint') or '')[:12]}",
        f"B: {b['run_id']}  experiment={b['experiment_id']}  mode={b['mode']}  fingerprint={(b.get('config_fingerprint') or '')[:12]}",
        "",
        f"{'metric':<28} {'A':>14} {'B':>14} {'delta':>14} {'pct':>9}",
    ]
    for k in COMPARISON_KEYS:
        d = (cmp.get("deltas") or {}).get(k) or {}
        av, bv = cmp["metrics"].get(k), cmp["metrics_b"].get(k)
        pct = d.get("pct_change")
        pct_s = "n/a" if pct is None else f"{pct:+.1f}%"
        lines.append(f"{k:<28} {av!s:>14} {bv!s:>14} {d.get('delta', 0)!s:>14} {pct_s:>9}")
    per = cmp.get("per_task") or {}
    if per:
        lines.append("")
        lines.append("Per task:")
        for tid, pair in per.items():
            pa, pb = pair.get("a"), pair.get("b")
            def short(p: Any) -> str:
                if not p:
                    return "-"
                return f"trials={p['trials']} success={p['success']} accept={p['acceptance_rate']:.2f} in={p['input_tokens']} cost=${p['cost_usd']:.6f}"
            lines.append(f"  {tid}: A[{short(pa)}]  B[{short(pb)}]")
    lines.append("")
    lines.append(cmp.get("interpretation", ""))
    return "\n".join(lines)


def export_run(run_dir: Path, fmt: str, out_path: str | None = None) -> str | None:
    run_dir = Path(run_dir)
    run = load_run(run_dir)
    trials = collect_trials(run_dir, run)
    summary = build_summary(run, trials)
    fmt = fmt.lower()
    if fmt == "json":
        payload = {
            "schema_version": "athelia.lab.export.v1",
            "exported_at": now_iso(),
            "result_format": RESULT_FORMAT,
            "run": run,
            "summary": summary,
            "trials": trials,
        }
        text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    elif fmt == "jsonl":
        lines = [json.dumps({"type": "run", "run": run, "summary": summary}, ensure_ascii=False)]
        for t in trials:
            lines.append(json.dumps({"type": "trial", **t}, ensure_ascii=False))
        text = "\n".join(lines) + "\n"
    elif fmt == "csv":
        buf = io.StringIO()
        fields = ["run_id", "trial_id", "task_id", "task_version", "repetition", "seed", "mode", "classification", "failure_category",
                  "acceptance_passed", "evaluation_passed", "runtime_state", "runtime_verified", "cost_usd", "input_tokens", "output_tokens",
                  "reasoning_tokens", "total_tokens", "model_steps", "tool_operations", "duration_ms", "reproducibility_digest", "infra_error", "error"]
        w = csv.DictWriter(buf, fieldnames=fields)
        w.writeheader()
        for t in trials:
            m = t.get("measurements") or {}
            u = m.get("usage") or {}
            v = t.get("verification") or {}
            w.writerow({
                "run_id": t.get("run_id"), "trial_id": t.get("trial_id"), "task_id": t.get("task_id"), "task_version": t.get("task_version"),
                "repetition": t.get("repetition"), "seed": t.get("seed"), "mode": t.get("mode"),
                "classification": t.get("classification"), "failure_category": t.get("failure_category"),
                "acceptance_passed": (t.get("acceptance") or {}).get("passed"), "evaluation_passed": (t.get("evaluation") or {}).get("passed"),
                "runtime_state": v.get("runtime_task_state"), "runtime_verified": v.get("runtime_task_state") == "verified",
                "cost_usd": u.get("cost_usd"), "input_tokens": u.get("input_tokens"), "output_tokens": u.get("output_tokens"),
                "reasoning_tokens": u.get("reasoning_tokens"), "total_tokens": u.get("total_tokens"),
                "model_steps": len(m.get("model_steps") or []), "tool_operations": len(m.get("tool_operations") or []),
                "duration_ms": t.get("duration_ms"), "reproducibility_digest": t.get("reproducibility_digest"),
                "infra_error": t.get("infra_error"), "error": t.get("error"),
            })
        text = buf.getvalue()
    else:
        raise StorageError(f"unsupported export format {fmt!r}; expected json, jsonl or csv")
    if out_path and out_path != "-":
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(p, text)
        return None
    return text
