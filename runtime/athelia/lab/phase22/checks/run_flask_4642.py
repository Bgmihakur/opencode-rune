#!/usr/bin/env python3
"""Hidden acceptance/regression runner for FlaskGroup nested-in-click-group (pallets/flask #4642).

Lives outside the agent workspace. Copies the candidate workspace to a private temp directory,
restores protected test files from the immutable pre-fix fixture, applies the protected SWE-bench
test patch there, runs protected FAIL_TO_PASS and PASS_TO_PASS tests, and writes machine-readable
results. Candidate workspace is never modified.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PHASE22 = HERE.parent
HIDDEN = PHASE22 / "hidden"
TEST_PATCH = HIDDEN / "flask-4642-test_patch.diff"
METADATA = HIDDEN / "flask-4642-tests_metadata.json"
FIXTURE = PHASE22 / "fixtures" / "flask-4642-prefix"


def patch_paths(patch_text: str) -> list[str]:
    paths = []
    for line in patch_text.splitlines():
        if line.startswith("+++ b/"):
            rel = line[len("+++ b/"):].strip()
            if rel and rel != "/dev/null" and rel not in paths:
                paths.append(rel)
    return paths


def reset_protected_test_paths(candidate: Path, paths: list[str]) -> None:
    """Restore protected test files from the immutable pre-fix fixture before applying hidden
    tests so candidate edits to protected tests cannot block or alter evaluation."""
    for rel in paths:
        dst = candidate / rel
        src = FIXTURE / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        elif dst.exists():
            dst.unlink()


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not re.search(r"(API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH)", k, re.I)
    }
    env.update({
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
    })
    if extra:
        env.update(extra)
    return env


def run_pytest(workspace: Path, nodeids: list[str], timeout: float) -> dict:
    started = time.monotonic()
    env = clean_env({"PYTHONPATH": str(workspace / "src")})
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
             "-W", "ignore::DeprecationWarning", *nodeids],
            cwd=str(workspace), env=env, capture_output=True, text=True, timeout=timeout,
        )
        return {
            "exit_code": proc.returncode,
            "timed_out": False,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "output_tail": ((proc.stdout or "") + (proc.stderr or ""))[-3000:],
        }
    except subprocess.TimeoutExpired as e:
        out = ""
        try:
            out = ((e.stdout or b"").decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else str(e.stdout or ""))
        except Exception:
            pass
        return {"exit_code": None, "timed_out": True, "duration_ms": int((time.monotonic() - started) * 1000), "output_tail": out[-3000:]}
    except Exception as e:
        return {"exit_code": None, "timed_out": False, "launch_error": f"{type(e).__name__}: {e}", "duration_ms": int((time.monotonic() - started) * 1000), "output_tail": ""}


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: run_flask_4642.py <workspace> <trial_id> [results_path]")
        return 2
    workspace = Path(sys.argv[1]).resolve()
    trial_id = sys.argv[2]
    results_path = Path(sys.argv[3]).resolve() if len(sys.argv) > 3 and sys.argv[3] else None
    started = time.monotonic()
    checks: list[dict] = []
    error = None
    metadata = {"FAIL_TO_PASS": ["tests/test_cli.py::test_flaskgroup_nested"], "PASS_TO_PASS": []}
    try:
        metadata = json.loads(METADATA.read_text(encoding="utf-8"))
        f2p = list(metadata.get("FAIL_TO_PASS") or [])
        p2p = list(metadata.get("PASS_TO_PASS") or [])
    except Exception as e:
        error = f"hidden metadata unavailable: {type(e).__name__}"
        f2p, p2p = [], []
    # Resolve immediately: on Windows runners tempfile may return an 8.3 short path
    # (e.g. C:\Users\RUNNER~1\...), while Flask's CLI tests compare resolved __file__ paths.
    tmp_root = Path(tempfile.mkdtemp(prefix="athelia-flask4642-hidden-")).resolve()
    candidate = tmp_root / "candidate"
    try:
        if not workspace.is_dir():
            raise RuntimeError("candidate workspace missing")
        shutil.copytree(
            workspace, candidate,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".venv", "venv"),
        )
        protected_paths = patch_paths(TEST_PATCH.read_text(encoding="utf-8"))
        reset_protected_test_paths(candidate, protected_paths)
        apply_res = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(TEST_PATCH)],
            cwd=str(candidate), env=clean_env(), capture_output=True, text=True, timeout=30,
        )
        patch_ok = apply_res.returncode == 0
        if not patch_ok:
            error = "protected test patch did not apply cleanly to candidate workspace after protected-test reset: " + (apply_res.stderr or "")[-800:]
        if patch_ok and f2p:
            r = run_pytest(candidate, f2p, timeout=120)
            passed = r.get("exit_code") == 0 and not r.get("timed_out") and not r.get("launch_error")
            checks.append({
                "id": "hidden_acceptance_fail_to_pass", "kind": "hidden_acceptance", "passed": passed,
                "tests": f2p, **r,
            })
        else:
            checks.append({
                "id": "hidden_acceptance_fail_to_pass", "kind": "hidden_acceptance", "passed": False,
                "tests": f2p, "exit_code": None, "timed_out": False, "launch_error": error, "output_tail": "",
            })
        if patch_ok and p2p:
            r = run_pytest(candidate, p2p, timeout=120)
            passed = r.get("exit_code") == 0 and not r.get("timed_out") and not r.get("launch_error")
            checks.append({
                "id": "regression_pass_to_pass", "kind": "regression", "passed": passed,
                "tests": p2p, **r,
            })
        else:
            checks.append({
                "id": "regression_pass_to_pass", "kind": "regression", "passed": False,
                "tests": p2p, "exit_code": None, "timed_out": False, "launch_error": error, "output_tail": "",
            })
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        checks.append({
            "id": "hidden_runner_error", "kind": "infrastructure", "passed": False,
            "tests": [], "exit_code": None, "timed_out": False, "launch_error": error, "output_tail": "",
        })
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    all_passed = bool(checks) and all(c.get("passed") is True for c in checks)
    doc = {
        "schema_version": "athelia.phase22.check_results.v1",
        "task_id": "flask_4642_flaskgroup_nested_in_click_group",
        "trial_id": trial_id,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "duration_ms": int((time.monotonic() - started) * 1000),
        "workspace": str(workspace),
        "checks": checks,
        "passed": all_passed,
        "error": error,
        "isolation": "candidate workspace copied to private temp; protected test paths restored from immutable pre-fix fixture before protected test patch; candidate workspace unmodified",
        "python_compatibility": "pytest invoked with -W ignore::DeprecationWarning for Python 3.13 compatibility with historical Flask 2.2/Werkzeug import paths",
    }
    if results_path is not None:
        results_path.parent.mkdir(parents=True, exist_ok=True)
        results_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    for c in checks:
        print(f"[{'PASS' if c.get('passed') else 'FAIL'}] {c.get('id')} exit={c.get('exit_code')} {(c.get('output_tail') or '')[-500:]}")
    print(f"HIDDEN_CHECKS passed={all_passed} checks={sum(1 for c in checks if c.get('passed'))}/{len(checks)}")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
