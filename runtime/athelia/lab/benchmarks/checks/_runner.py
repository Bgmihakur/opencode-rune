#!/usr/bin/env python3
"""Protected hidden-check runner for ATH-ELIA-BENCH-01.

Invoked by the lab acceptance grader with:
    python _runner.py <manifest.json> <task_id> <workspace> <context.json> <results.json>

Integrity protections:
- hidden check scripts live outside the agent workspace (under benchmarks/checks/);
- every check script's sha256 is verified against the manifest before execution;
- the runner verifies its own sha256 against manifest["runner"]["sha256"];
- check scripts are invoked as separate processes with PYTHONDONTWRITEBYTECODE=1;
- results are written outside the workspace (trial directory) for benchmark aggregation.

Exit 0 only when every hidden acceptance check and regression check exits 0.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

MAX_TAIL = 4000
CHECK_TIMEOUT_S = 90.0


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not re.search(r"(API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH)", k, re.I)}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _run_check(check_path: Path, workspace: Path, context_path: Path) -> dict:
    started = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, str(check_path), str(workspace), str(context_path)],
            cwd=str(workspace), env=_clean_env(), capture_output=True, text=True,
            timeout=CHECK_TIMEOUT_S,
        )
        out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        return {
            "passed": proc.returncode == 0,
            "exit_code": proc.returncode,
            "timed_out": False,
            "duration_ms": int((time.time() - started) * 1000),
            "output_tail": out[-MAX_TAIL:],
        }
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or "") if isinstance(e.stdout, str) else "") + ((e.stderr or "") if isinstance(e.stderr, str) else "")
        return {
            "passed": False, "exit_code": None, "timed_out": True,
            "duration_ms": int((time.time() - started) * 1000),
            "output_tail": ("TIMEOUT after %.0fs\n" % CHECK_TIMEOUT_S + out)[-MAX_TAIL:],
        }
    except Exception as e:  # noqa: BLE001
        return {
            "passed": False, "exit_code": None, "timed_out": False,
            "duration_ms": int((time.time() - started) * 1000),
            "output_tail": f"check launch error: {type(e).__name__}: {e}",
        }


def main(argv: list[str]) -> int:
    if len(argv) != 6:
        print("usage: _runner.py MANIFEST TASK_ID WORKSPACE CONTEXT_JSON RESULTS_JSON", file=sys.stderr)
        return 2
    manifest_path = Path(argv[1]).resolve()
    task_id = argv[2]
    workspace = Path(argv[3]).resolve()
    context_path = Path(argv[4]).resolve()
    results_path = Path(argv[5]).resolve()
    bench_root = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # Verify runner integrity against manifest.
    runner_meta = manifest.get("runner") or {}
    if runner_meta.get("path") != "checks/_runner.py" or runner_meta.get("sha256") != _sha(Path(__file__).resolve()):
        print("FAIL: protected check runner integrity verification failed", file=sys.stderr)
        return 2
    task = next((t for t in manifest.get("tasks", []) if t.get("id") == task_id), None)
    if task is None:
        print(f"FAIL: task {task_id!r} not in benchmark manifest", file=sys.stderr)
        return 2
    # Hidden checks must never live inside the agent workspace.
    try:
        workspace.relative_to(bench_root)
    except Exception:
        pass
    if str(workspace).lower().startswith(str(bench_root / "checks").lower()):
        print("FAIL: workspace points into protected checks directory", file=sys.stderr)
        return 2
    checks_spec = [("acceptance", "hidden_acceptance", c) for c in task.get("hidden_acceptance_checks", [])]
    checks_spec += [("regression", "regression", c) for c in task.get("regression_checks", [])]
    if not task.get("hidden_acceptance_checks") or not task.get("regression_checks"):
        print("FAIL: task manifest missing acceptance or regression checks", file=sys.stderr)
        return 2
    # Preflight: verify every protected check file hash before executing any of them.
    integrity_errors = []
    for group, kind, spec in checks_spec:
        rel = spec.get("path", "")
        check_path = (bench_root / rel).resolve()
        if bench_root.resolve() not in check_path.parents or not check_path.is_file():
            integrity_errors.append(f"check file missing or outside protected tree: {rel}")
        elif _sha(check_path) != spec.get("sha256"):
            integrity_errors.append(f"hidden check integrity mismatch for {rel}")
    if integrity_errors:
        print("FAIL: hidden check integrity verification failed: " + "; ".join(integrity_errors), file=sys.stderr)
        out = {
            "schema_version": "athelia.bench.check-results.v1",
            "task_id": task_id,
            "runner_sha256": runner_meta.get("sha256"),
            "checks": [],
            "passed": False,
            "integrity_error": "; ".join(integrity_errors),
            "generated_at": int(time.time() * 1000),
        }
        try:
            _atomic_write_json(results_path, out)
        except Exception:
            pass
        return 2
    results = []
    all_passed = True
    for group, kind, spec in checks_spec:
        rel = spec.get("path", "")
        check_path = (bench_root / rel).resolve()
        res = _run_check(check_path, workspace, context_path)
        res.update({"id": f"{group}:{spec.get('id')}", "kind": kind, "path": rel, "description": spec.get("description", "")})
        results.append(res)
        if not res["passed"]:
            all_passed = False
        print(f"[{kind}] {spec.get('id')}: {'PASS' if res['passed'] else 'FAIL'} ({res['duration_ms']} ms)")
        if not res["passed"]:
            print(res["output_tail"][-1200:])
    out = {
        "schema_version": "athelia.bench.check-results.v1",
        "task_id": task_id,
        "runner_sha256": runner_meta.get("sha256"),
        "checks": results,
        "passed": all_passed,
        "generated_at": int(time.time() * 1000),
    }
    try:
        _atomic_write_json(results_path, out)
    except Exception as e:  # noqa: BLE001
        print(f"WARN: could not write check results {results_path}: {e}", file=sys.stderr)
    print(f"BENCH_CHECKS task={task_id} passed={all_passed} checks={len(results)}")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
