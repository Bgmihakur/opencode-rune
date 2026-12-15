"""Independent acceptance grading, workspace snapshots and diff summaries."""
from __future__ import annotations

import difflib
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from .util import (
    IS_WINDOWS,
    Redactor,
    kill_tree,
    sanitized_process_env,
)

PLACEHOLDER_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")


def substitute_placeholders(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        return PLACEHOLDER_RE.sub(lambda m: mapping.get(m.group(1), m.group(0)), value)
    if isinstance(value, list):
        return [substitute_placeholders(v, mapping) for v in value]
    if isinstance(value, dict):
        return {k: substitute_placeholders(v, mapping) for k, v in value.items()}
    return value


def _read_text_limited(path: Path, limit: int = 200_000) -> str | None:
    try:
        data = path.read_bytes()
    except Exception:
        return None
    if b"\x00" in data[:4096] or len(data) > limit:
        return None
    return data.decode("utf-8", errors="replace")


def changed_files_summary(before: dict[str, Any], after: dict[str, Any], fixture_root: Path, workspace: Path,
                          redactor: Redactor, store_diff: bool = True, max_patch_chars: int = 12000) -> dict[str, Any]:
    bf = before.get("files", {})
    af = after.get("files", {})
    added = sorted(set(af) - set(bf))
    deleted = sorted(set(bf) - set(af))
    modified = sorted(p for p in (set(af) & set(bf)) if af[p]["sha256"] != bf[p]["sha256"])
    patch = ""
    truncated = False
    if store_diff and (added or modified or deleted):
        parts: list[str] = []
        used = 0
        for rel in modified + added + deleted:
            old_text = ""
            new_text = ""
            try:
                if rel not in added:
                    old_text = _read_text_limited(fixture_root / rel) or ""
                if rel not in deleted:
                    new_text = _read_text_limited(workspace / rel) or ""
            except Exception:
                continue
            if rel not in added and old_text == "" and (fixture_root / rel).is_file():
                continue
            if rel not in deleted and new_text == "" and (workspace / rel).is_file() and (fixture_root / rel).is_file():
                continue
            old_lines = old_text.splitlines(keepends=True)
            new_lines = new_text.splitlines(keepends=True)
            diff = "".join(difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}", n=3))
            if not diff:
                continue
            diff = redactor.string(diff, cap=False)
            remaining = max_patch_chars - used
            if remaining <= 0:
                truncated = True
                break
            if len(diff) > remaining:
                parts.append(diff[:remaining] + "\n...[diff truncated]\n")
                used = max_patch_chars
                truncated = True
                break
            parts.append(diff)
            used += len(diff)
        patch = redactor.string("".join(parts), cap=False)
    return {
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "added_count": len(added),
        "modified_count": len(modified),
        "deleted_count": len(deleted),
        "patch": patch,
        "patch_truncated": truncated,
    }


def run_acceptance(workspace: Path, task: dict[str, Any], redactor: Redactor, trial_id: str, max_output_chars: int = 4096, extra_placeholders: dict[str, str] | None = None) -> dict[str, Any]:
    acceptance = task["acceptance"]
    mapping = {"TRIAL_ID": trial_id, **(extra_placeholders or {})}
    cmd = substitute_placeholders(list(acceptance["command"]), mapping)
    expected = int(acceptance["expected_exit_code"])
    timeout_s = float(acceptance["timeout_s"])
    env = sanitized_process_env({
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
    })
    started = time.time()
    timed_out = False
    launch_error = None
    exit_code: int | None = None
    output = ""
    proc = None
    try:
        flags = 0
        if IS_WINDOWS:
            flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(
            [str(x) for x in cmd], cwd=str(workspace), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=flags,
        )
        try:
            raw, _ = proc.communicate(timeout=timeout_s)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(proc.pid)
            try:
                raw, _ = proc.communicate(timeout=5)
            except Exception:
                raw = b""
            exit_code = None
        output = (raw or b"").decode("utf-8", errors="replace")
    except Exception as e:  # launch failure is infrastructure, not an agent failure
        launch_error = f"acceptance command could not be launched: {type(e).__name__}: {e}"
    duration_ms = int((time.time() - started) * 1000)
    tail = redactor.string(output[-max_output_chars:], cap=False) if output else ""
    return {
        "command": [str(x) for x in cmd],
        "expected_exit_code": expected,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
        "output_tail": tail,
        "output_chars": len(output),
        "launch_error": launch_error,
        "required_changed_paths": list(acceptance.get("required_changed_paths", [])),
    }


def finalize_acceptance(raw: dict[str, Any], changes: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    acc = dict(raw)
    required = list(acc.get("required_changed_paths") or [])
    changed_set = set(changes.get("added", [])) | set(changes.get("modified", []))
    missing = [p for p in required if p not in changed_set]
    acc["missing_required_changed_paths"] = missing
    acc["required_changed_paths_ok"] = not missing
    acc["passed"] = bool(
        acc.get("launch_error") is None
        and not acc.get("timed_out")
        and acc.get("exit_code") == acc.get("expected_exit_code")
        and not missing
    )
    return acc


def evaluate_criteria(criteria_defs: list[dict[str, Any]], classification: str, failure_category: str,
                      acceptance: dict[str, Any], limit_triggered: str | None) -> dict[str, Any]:
    out = []
    for c in criteria_defs:
        typ = c["type"]
        if typ == "task_acceptance":
            passed = bool(acceptance.get("passed"))
            detail = f"acceptance exit={acceptance.get('exit_code')} expected={acceptance.get('expected_exit_code')} required_changed_ok={acceptance.get('required_changed_paths_ok')} timed_out={acceptance.get('timed_out')}"
        elif typ == "limits_respected":
            passed = limit_triggered is None and classification not in ("interrupted", "budget_exhausted")
            detail = f"limit_triggered={limit_triggered}"
        elif typ == "no_infrastructure_error":
            passed = failure_category != "infrastructure" and classification != "infra_error"
            detail = f"failure_category={failure_category}"
        else:
            passed = False
            detail = f"unsupported criterion type {typ!r}"
        out.append({"id": c["id"], "type": typ, "required": bool(c.get("required", True)), "passed": bool(passed), "detail": detail})
    required_ok = all(c["passed"] for c in out if c["required"])
    return {
        "criteria": out,
        "rule": "all_required_criteria_pass",
        "passed": bool(required_ok and classification == "success"),
        "detail": "all required criteria passed" if (required_ok and classification == "success") else "one or more required criteria failed or classification is not success",
    }
