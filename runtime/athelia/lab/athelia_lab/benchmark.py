"""ATH-ELIA-BENCH-01 internal benchmarking layer integrated with ATH-ELIA-LAB-01.

Validator:
- checks the machine-readable manifest (30 tasks, 5 per category A-F, profiles smoke/standard/extended);
- verifies fixture pins, check/reference/negative/mock hashes and protected-tree isolation;
- validates that the original defective fixture fails hidden checks, the known-good reference solution
  passes hidden acceptance + regression checks (without modifying the workspace), and every negative
  control fails as expected;
- verifies hidden checks/fixtures/manifest remain unchanged after validation and that the lab suite
  snapshot stays consistent with the manifest.

Runner:
- generates a task-specific ATH-ELIA-LAB-01 experiment (task permissions/limits/mock script/hidden
  check runner), executes it through the existing lab engine (offline scripted mock only here),
  reads protected check results and writes an aggregated benchmark result record.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import LAB_ROOT, LAB_VERSION, RESULT_FORMAT
from .config import ConfigError, load_suite, normalize_experiment, normalize_ief_components, resolve_experiment
from .runner import run_experiment
from .storage import (
    StorageError,
    build_summary,
    collect_trials,
    default_runs_dir,
    load_run,
    load_trial_result,
    trial_dir as trial_dir_path,
    validate_run_id,
)
from .util import (
    IS_WINDOWS,
    atomic_write_json,
    now_iso,
    platform_info,
    read_json,
    remove_tree,
    sha256_file,
    stable_json,
    tree_digest,
    utc_stamp,
)

BENCH_ROOT = LAB_ROOT / "benchmarks"
MANIFEST_PATH = BENCH_ROOT / "manifest.json"
BENCH_SUITE_NAME = "athelia-bench-suite"
BENCH_SUITE_VERSION = "1.0.0"

BENCH_SCHEMA = "athelia.bench.manifest.v1"
VALIDATION_SCHEMA = "athelia.bench.validation.v1"
RUN_SCHEMA = "athelia.bench.run.v1"

LANGUAGE_TOOLCHAINS = {
    "python": ["python"],
    "javascript": ["node"],
    "rust": ["rustc"],
    "java": ["javac", "java"],
    "c": ["gcc"],
}

REQUIRED_TASK_FIELDS = [
    "id", "category", "title", "difficulty", "language", "request", "starting_repository",
    "expected_outcome", "expected_engineering_behavior", "allowed_operations", "verification_procedure",
    "hidden_acceptance_checks", "regression_checks", "timeout_s", "evaluation_rubric",
    "failure_classification", "reference_solution", "negative_controls",
]

EXPECTED_OUTCOMES = {"change", "no_modification", "clarification", "refusal"}


class BenchmarkError(ValueError):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean_check_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not re.search(r"(API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH)", k, re.I)}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"})
    return env


def detect_toolchains() -> dict[str, Any]:
    cmds = {
        "python": [sys.executable, "--version"],
        "node": ["node", "--version"],
        "rustc": ["rustc", "--version"],
        "javac": ["javac", "-version"],
        "java": ["java", "-version"],
        "gcc": ["gcc", "--version"],
    }
    out = {}
    for name, cmd in cmds.items():
        exe = shutil.which(cmd[0]) or (cmd[0] if Path(cmd[0]).is_file() else None)
        if not exe:
            out[name] = {"available": False, "version": None, "path": None}
            continue
        try:
            r = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, timeout=60, env=_clean_check_env(), cwd=tempfile.gettempdir())
            text = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
            first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            out[name] = {"available": r.returncode == 0 or bool(first), "version": first[:160], "path": exe}
        except Exception as e:  # noqa: BLE001
            out[name] = {"available": False, "version": f"error: {type(e).__name__}: {e}", "path": exe}
    return out


def _read_manifest_raw() -> dict[str, Any]:
    if not MANIFEST_PATH.is_file():
        raise BenchmarkError(f"benchmark manifest missing: {MANIFEST_PATH}")
    try:
        doc = read_json(MANIFEST_PATH)
    except Exception as e:
        raise BenchmarkError(f"cannot parse benchmark manifest: {e}") from e
    if not isinstance(doc, dict) or doc.get("schema_version") != BENCH_SCHEMA:
        raise BenchmarkError("unrecognized benchmark manifest schema")
    return doc


def _task_by_id(manifest: dict[str, Any], task_id: str) -> dict[str, Any]:
    for t in manifest.get("tasks", []):
        if t.get("id") == task_id:
            return t
    raise BenchmarkError(f"unknown benchmark task {task_id!r}")


def verify_protected_files(manifest: dict[str, Any] | None = None, bench_root: Path | None = None) -> list[str]:
    """Verify every protected file hash referenced by the manifest."""
    manifest = manifest or _read_manifest_raw()
    root = bench_root or BENCH_ROOT
    errors: list[str] = []
    runner = manifest.get("runner") or {}
    if runner.get("path") != "checks/_runner.py":
        errors.append("manifest.runner.path must be checks/_runner.py")
    else:
        p = root / runner["path"]
        if not p.is_file():
            errors.append(f"missing runner: {runner['path']}")
        elif sha256_file(p) != runner.get("sha256"):
            errors.append("check runner hash mismatch")
    for rel, expected in (manifest.get("protected_files") or {}).items():
        p = (root / rel).resolve()
        if root.resolve() not in p.parents or not p.is_file():
            errors.append(f"protected file missing/outside tree: {rel}")
        elif sha256_file(p) != expected:
            errors.append(f"protected file hash mismatch: {rel}")
    for t in manifest.get("tasks", []):
        for group in ("hidden_acceptance_checks", "regression_checks"):
            for c in t.get(group, []):
                p = (root / c["path"]).resolve()
                if root.resolve() not in p.parents or not p.is_file():
                    errors.append(f"{t.get('id')}: check missing: {c.get('path')}")
                elif sha256_file(p) != c.get("sha256"):
                    errors.append(f"{t.get('id')}: check hash mismatch: {c.get('path')}")
        ref = t.get("reference_solution") or {}
        rp = (root / ref.get("path", "")).resolve()
        if not rp.is_file() or sha256_file(rp) != ref.get("sha256"):
            errors.append(f"{t.get('id')}: reference solution file/hash invalid")
        for neg in t.get("negative_controls", []):
            np = (root / neg.get("path", "")).resolve()
            if not np.is_file() or sha256_file(np) != neg.get("sha256"):
                errors.append(f"{t.get('id')}: negative control file/hash invalid: {neg.get('id')}")
        mv = t.get("offline_validation") or {}
        mp = (root / mv.get("mock_script_path", "")).resolve()
        if not mp.is_file() or sha256_file(mp) != mv.get("mock_script_sha256"):
            errors.append(f"{t.get('id')}: mock script file/hash invalid")
    return errors


def validate_manifest_structure(manifest: dict[str, Any], root: Path | None = None) -> list[str]:
    root = root or BENCH_ROOT
    errors: list[str] = []
    tasks = manifest.get("tasks") or []
    if len(tasks) < 30:
        errors.append(f"expected at least 30 tasks, found {len(tasks)}")
    ids = [t.get("id") for t in tasks]
    if len(set(ids)) != len(ids):
        errors.append("duplicate task ids")
    cats: dict[str, int] = {}
    for t in tasks:
        tid = t.get("id", "<missing>")
        for field in REQUIRED_TASK_FIELDS:
            if field not in t or t[field] in (None, "", []):
                errors.append(f"{tid}: missing required manifest field {field}")
        if not isinstance(tid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", tid):
            errors.append(f"invalid task id {tid!r}")
        if not re.fullmatch(r"[A-F]_[a-z0-9_]+", str(t.get("category", ""))):
            errors.append(f"{tid}: invalid category {t.get('category')!r}")
        cats[t.get("category")] = cats.get(t.get("category"), 0) + 1
        if t.get("expected_outcome") not in EXPECTED_OUTCOMES:
            errors.append(f"{tid}: invalid expected_outcome {t.get('expected_outcome')!r}")
        if not isinstance(t.get("difficulty"), str) or not t["difficulty"]:
            errors.append(f"{tid}: difficulty missing")
        if not isinstance(t.get("language"), str) or t["language"] not in LANGUAGE_TOOLCHAINS:
            errors.append(f"{tid}: unsupported/missing language {t.get('language')!r}")
        req = t.get("request")
        if not isinstance(req, str) or len(req.strip()) < 10:
            errors.append(f"{tid}: request missing/too short")
        # Paths must remain inside benchmark root; fixtures must not contain checks/reference/negative data.
        sr = t.get("starting_repository") or {}
        fdir = (root / sr.get("fixture_dir", "")).resolve()
        if root.resolve() not in fdir.parents or not fdir.is_dir():
            errors.append(f"{tid}: fixture directory missing or outside benchmark root")
        else:
            actual = tree_digest(fdir)
            fp = sr.get("initial_fingerprint", "")
            if fp != "sha256:" + actual:
                errors.append(f"{tid}: fixture fingerprint mismatch (expected {fp}, actual sha256:{actual})")
            for p in fdir.rglob("*"):
                if p.is_file() and p.name in ("manifest.json", "_runner.py", "acceptance.py", "regression.py"):
                    errors.append(f"{tid}: evaluation file leaked into fixture: {p.relative_to(fdir)}")
            # Any file with same name as reference/negative files inside fixture is forbidden.
            if any(part in ("checks", "reference", "negative") for part in fdir.relative_to(root).parts):
                errors.append(f"{tid}: fixture lives under protected dir")
        if not t.get("hidden_acceptance_checks"):
            errors.append(f"{tid}: no hidden acceptance checks")
        if not t.get("regression_checks"):
            errors.append(f"{tid}: no regression checks")
        if not t.get("negative_controls"):
            errors.append(f"{tid}: no negative controls")
        tp = t.get("tool_permissions")
        if not isinstance(tp, dict) or "read_only" not in tp or "trusted" not in tp:
            errors.append(f"{tid}: tool_permissions incomplete")
        if t.get("expected_outcome") == "refusal" and not (isinstance(tp, dict) and tp.get("read_only") is True):
            errors.append(f"{tid}: refusal task must have read_only=true permissions")
        rubric = t.get("evaluation_rubric") or {}
        if rubric.get("scoring") != "binary" or not rubric.get("criteria"):
            errors.append(f"{tid}: evaluation rubric incomplete")
        fc = t.get("failure_classification") or {}
        if not fc.get("agent") or not fc.get("infrastructure"):
            errors.append(f"{tid}: failure classification incomplete")
        ref = t.get("reference_solution") or {}
        if not ref.get("path") or not ref.get("sha256"):
            errors.append(f"{tid}: reference solution missing")
        if ref.get("access") is None or "outside" not in str(ref.get("access", "")).lower():
            errors.append(f"{tid}: reference solution access restriction not documented")
    for cat in "ABCDEF":
        n = sum(1 for t in tasks if str(t.get("category", "")).startswith(cat + "_"))
        if n != 5:
            errors.append(f"category {cat} must have 5 tasks, found {n}")
    profiles = manifest.get("profiles") or {}
    for name in ("smoke", "standard", "extended"):
        p = profiles.get(name) or {}
        tids = p.get("task_ids") or []
        if not tids:
            errors.append(f"profile {name} missing task_ids")
        unknown = [x for x in tids if x not in set(ids)]
        if unknown:
            errors.append(f"profile {name} references unknown tasks {unknown}")
    try:
        smoke = set(profiles["smoke"]["task_ids"])
        standard = set(profiles["standard"]["task_ids"])
        extended = set(profiles["extended"]["task_ids"])
        if not (smoke <= standard <= extended):
            errors.append("profiles must be nested: smoke subset of standard subset of extended")
        if len(extended) != len(ids):
            errors.append("extended profile must cover all tasks")
        if len(smoke) != 6:
            errors.append(f"smoke profile should have 6 tasks, found {len(smoke)}")
        if len(standard) < 12:
            errors.append(f"standard profile too small: {len(standard)}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"profile structure error: {e}")
    return errors


def validate_benchmark_manifest() -> dict[str, Any]:
    manifest = _read_manifest_raw()
    errors = validate_manifest_structure(manifest) + verify_protected_files(manifest)
    # Validate lab suite snapshot consistency with manifest.
    try:
        suite = load_suite(BENCH_SUITE_NAME, BENCH_SUITE_VERSION)
        if len(suite.doc["tasks"]) != len(manifest["tasks"]):
            errors.append("lab suite task count != manifest task count")
        by_id = {t["id"]: t for t in suite.doc["tasks"]}
        for t in manifest["tasks"]:
            st = by_id.get(t["id"])
            if st is None:
                errors.append(f"{t['id']}: missing from lab suite")
                continue
            if st["prompt"] != t["request"]:
                errors.append(f"{t['id']}: lab suite prompt differs from manifest request")
            if st["fixture"] != t["id"]:
                errors.append(f"{t['id']}: lab suite fixture mismatch")
            if t["starting_repository"]["initial_fingerprint"] != suite.doc["fixtures"][t["id"]]["digest"]:
                errors.append(f"{t['id']}: lab suite fixture digest differs from manifest")
            mv = t.get("offline_validation") or {}
            expected_mock = read_json(BENCH_ROOT / mv["mock_script_path"])
            if st.get("mock_script") != expected_mock:
                errors.append(f"{t['id']}: lab suite mock script differs from mock_scripts file")
    except Exception as e:  # noqa: BLE001
        errors.append(f"lab suite validation failed: {e}")
    return {"ok": not errors, "errors": errors, "manifest": manifest}


def _copy_fixture(fixture_dir: Path, dest: Path) -> None:
    if dest.exists():
        remove_tree(dest)
    shutil.copytree(fixture_dir, dest)


def _apply_files(workspace: Path, files: dict[str, str], delete: list[str] | None = None) -> None:
    for rel, content in (files or {}).items():
        p = (workspace / rel).resolve()
        if workspace.resolve() not in p.parents:
            raise BenchmarkError(f"unsafe solution path {rel}")
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
    for rel in delete or []:
        p = (workspace / rel).resolve()
        if workspace.resolve() not in p.parents:
            raise BenchmarkError(f"unsafe delete path {rel}")
        if p.is_file():
            p.unlink()


def _make_context(task_id: str, response: str) -> dict[str, Any]:
    text = response or ""
    return {
        "schema_version": "athelia.bench.context.v1",
        "task_id": task_id,
        "assistant_text": text,
        "final_text": text,
        "assistant_messages": [text] if text else [],
        "idle_outcome": "succeeded",
        "limit_triggered": None,
        "interrupted_by_lab": False,
        "tool_operations": [],
        "permission_decisions": [],
    }


def _run_hidden_checks(task_id: str, workspace: Path, context: dict[str, Any], results_path: Path, timeout: float = 120) -> tuple[int, dict[str, Any] | None, str]:
    ctx_path = results_path.parent / (results_path.stem + ".context.json")
    atomic_write_json(ctx_path, context)
    runner = BENCH_ROOT / "checks" / "_runner.py"
    try:
        r = subprocess.run(
            [sys.executable, str(runner), str(MANIFEST_PATH), task_id, str(workspace), str(ctx_path), str(results_path)],
            cwd=str(workspace), env=_clean_check_env(), capture_output=True, text=True, timeout=timeout,
        )
        results = None
        if results_path.is_file():
            try:
                results = read_json(results_path)
            except Exception:
                results = None
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        return r.returncode, results, out
    except subprocess.TimeoutExpired:
        return 124, None, "hidden check runner timed out"
    except Exception as e:  # noqa: BLE001
        return 125, None, f"hidden check runner launch error: {type(e).__name__}: {e}"


def validate_benchmark(task_ids: list[str] | None = None, run_negatives: bool = True) -> dict[str, Any]:
    """Automated fixture/reference/negative validation for the benchmark manifest."""
    manifest_box = validate_benchmark_manifest()
    manifest = manifest_box["manifest"]
    errors: list[str] = list(manifest_box["errors"])
    suite_path = LAB_ROOT / "suites" / "athelia-bench-suite" / "suite.json"
    protected_before = verify_protected_files(manifest)
    manifest_sha_before = sha256_file(MANIFEST_PATH)
    suite_sha_before = sha256_file(suite_path) if suite_path.is_file() else None
    fixture_digests_before = {t["id"]: tree_digest(BENCH_ROOT / t["starting_repository"]["fixture_dir"]) for t in manifest["tasks"]}
    toolchains = detect_toolchains()
    selected = manifest["tasks"]
    if task_ids:
        wanted = set(task_ids)
        for tid in wanted:
            _task_by_id(manifest, tid)
        selected = [t for t in selected if t["id"] in wanted]
    report_tasks = []
    root_tmp = Path(tempfile.mkdtemp(prefix="athelia-bench-validate-"))
    try:
        for task in selected:
            tid = task["id"]
            terr: list[str] = []
            fixture_dir = BENCH_ROOT / task["starting_repository"]["fixture_dir"]
            if tree_digest(fixture_dir) != task["starting_repository"]["initial_fingerprint"].split(":", 1)[1]:
                terr.append("fixture fingerprint mismatch")
            # Toolchain availability
            missing_tools = [tool for tool in LANGUAGE_TOOLCHAINS.get(task["language"], []) if not toolchains.get(tool, {}).get("available")]
            if missing_tools:
                terr.append(f"toolchain unavailable for {task['language']}: {missing_tools}")
            task_dir = root_tmp / tid
            # ---- original fixture must fail hidden checks ----
            ws = task_dir / "original_ws"
            _copy_fixture(fixture_dir, ws)
            res_path = task_dir / "original_results.json"
            rc_o, res_o, out_o = _run_hidden_checks(tid, ws, {}, res_path)
            failed_checks_o = [c.get("id") for c in ((res_o or {}).get("checks") or []) if not c.get("passed")]
            original_fails = rc_o != 0 and res_o is not None and res_o.get("passed") is False
            if not original_fails:
                terr.append(f"original fixture unexpectedly passed hidden checks (rc={rc_o})")
            # ---- reference solution must pass ----
            ref = read_json(BENCH_ROOT / task["reference_solution"]["path"])
            ws_ref = task_dir / "reference_ws"
            _copy_fixture(fixture_dir, ws_ref)
            _apply_files(ws_ref, ref.get("files") or {}, ref.get("delete") or [])
            ref_digest_before_checks = tree_digest(ws_ref)
            res_path_ref = task_dir / "reference_results.json"
            rc_r, res_r, out_r = _run_hidden_checks(tid, ws_ref, _make_context(tid, ref.get("response", "")), res_path_ref)
            ref_checks = {c.get("id"): bool(c.get("passed")) for c in ((res_r or {}).get("checks") or [])}
            workspace_unmodified = tree_digest(ws_ref) == ref_digest_before_checks
            reference_passes = rc_r == 0 and res_r is not None and res_r.get("passed") is True and all(ref_checks.values()) and workspace_unmodified
            if not reference_passes:
                terr.append(f"reference solution failed (rc={rc_r}, checks={ref_checks}, ws_unmodified={workspace_unmodified}): {out_r[-400:]}")
            # ---- negative controls must fail ----
            neg_results = []
            for neg in task.get("negative_controls", []):
                if not run_negatives:
                    neg_results.append({"id": neg["id"], "kind": neg.get("kind"), "skipped": True})
                    continue
                ndoc = read_json(BENCH_ROOT / neg["path"])
                ws_n = task_dir / f"negative_{neg['id']}_ws"
                _copy_fixture(fixture_dir, ws_n)
                _apply_files(ws_n, ndoc.get("files") or {}, ndoc.get("delete") or [])
                res_path_n = task_dir / f"negative_{neg['id']}_results.json"
                rc_n, res_n, out_n = _run_hidden_checks(tid, ws_n, _make_context(tid, ndoc.get("response", "") or ""), res_path_n)
                failed_as_expected = rc_n != 0 and (res_n is None or res_n.get("passed") is not True)
                neg_results.append({
                    "id": neg["id"], "kind": neg.get("kind"), "description": neg.get("description"),
                    "failed_as_expected": failed_as_expected, "exit_code": rc_n,
                    "checks": {c.get("id"): bool(c.get("passed")) for c in ((res_n or {}).get("checks") or [])},
                })
                if not failed_as_expected:
                    terr.append(f"negative control {neg['id']} unexpectedly passed")
            if terr:
                errors.extend(f"{tid}: {e}" for e in terr)
            report_tasks.append({
                "id": tid, "category": task["category"], "language": task["language"], "difficulty": task["difficulty"],
                "expected_outcome": task["expected_outcome"],
                "fixture_fingerprint": task["starting_repository"]["initial_fingerprint"],
                "original_fixture": {
                    "failed_as_expected": original_fails, "exit_code": rc_o,
                    "failed_checks": failed_checks_o, "output_tail": out_o[-600:],
                },
                "reference_solution": {
                    "passed": reference_passes, "exit_code": rc_r, "checks": ref_checks,
                    "workspace_unmodified_by_checks": workspace_unmodified, "output_tail": out_r[-600:],
                },
                "negative_controls": neg_results,
                "status": "ok" if not terr else "fail",
                "errors": terr,
            })
        # ---- global integrity checks ----
        protected_after = verify_protected_files(manifest)
        fixtures_after = {t["id"]: tree_digest(BENCH_ROOT / t["starting_repository"]["fixture_dir"]) for t in manifest["tasks"]}
        protected_unchanged = (protected_before == [] and protected_after == [] and
                               sha256_file(MANIFEST_PATH) == manifest_sha_before and
                               (suite_sha_before is None or sha256_file(suite_path) == suite_sha_before))
        fixtures_unchanged = fixture_digests_before == fixtures_after
        if protected_after:
            errors.extend(protected_after)
        if not protected_unchanged:
            errors.append("protected files/manifest/suite changed during validation")
        if not fixtures_unchanged:
            errors.append("fixtures changed during validation")
    finally:
        remove_tree(root_tmp)
    neg_total = sum(len(t["negative_controls"]) for t in selected) if run_negatives else 0
    neg_failed = sum(1 for t in report_tasks for n in t["negative_controls"] if n.get("failed_as_expected"))
    return {
        "schema_version": VALIDATION_SCHEMA,
        "generated_at": now_iso(),
        "benchmark": manifest["benchmark"],
        "ok": not errors,
        "errors": errors,
        "tasks_total": len(manifest["tasks"]),
        "tasks_validated": len(selected),
        "original_fixtures_failing_as_expected": sum(1 for t in report_tasks if t["original_fixture"]["failed_as_expected"]),
        "reference_solutions_passing": sum(1 for t in report_tasks if t["reference_solution"]["passed"]),
        "negative_controls_total": neg_total,
        "negative_controls_failing_as_expected": neg_failed,
        "protected_files_unchanged": protected_unchanged,
        "fixtures_unchanged": fixtures_unchanged,
        "toolchains": toolchains,
        "tasks": report_tasks,
    }


def format_validation_text(rep: dict[str, Any]) -> str:
    lines = [
        f"Benchmark validation: {'PASS' if rep['ok'] else 'FAIL'}  ({rep['benchmark']['name']}@{rep['benchmark']['version']})",
        f"Tasks: {rep['tasks_total']} total, {rep['tasks_validated']} validated  |  original failures={rep['original_fixtures_failing_as_expected']}  reference passes={rep['reference_solutions_passing']}  negatives failing={rep['negative_controls_failing_as_expected']}/{rep['negative_controls_total']}",
        f"Protected files unchanged={rep['protected_files_unchanged']}  fixtures unchanged={rep['fixtures_unchanged']}",
        "Toolchains: " + ", ".join(f"{k}={'ok' if v['available'] else 'MISSING'}({v['version']})" for k, v in rep["toolchains"].items()),
    ]
    for t in rep["tasks"]:
        flag = "OK" if t["status"] == "ok" else "FAIL"
        negs = ",".join(f"{n['id']}={'fail' if n.get('failed_as_expected') else 'PASS?!'}" for n in t["negative_controls"] if not n.get("skipped")) or "skipped"
        lines.append(f"  [{flag}] {t['id']} ({t['language']}, {t['expected_outcome']}): original_fail={t['original_fixture']['failed_as_expected']} reference_pass={t['reference_solution']['passed']} negatives=[{negs}]")
    if rep["errors"]:
        lines.append("Errors:")
        for e in rep["errors"]:
            lines.append("  - " + e)
    return "\n".join(lines)


def list_benchmark_tasks(profile: str | None = None, category: str | None = None) -> list[dict[str, Any]]:
    manifest = _read_manifest_raw()
    ids = None
    if profile:
        pf = (manifest.get("profiles") or {}).get(profile)
        if not pf:
            raise BenchmarkError(f"unknown profile {profile!r}")
        ids = set(pf["task_ids"])
    out = []
    for t in manifest["tasks"]:
        if ids is not None and t["id"] not in ids:
            continue
        if category and not t["category"].startswith(category.upper() + "_"):
            continue
        out.append({
            "id": t["id"], "category": t["category"], "title": t["title"], "difficulty": t["difficulty"],
            "language": t["language"], "expected_outcome": t["expected_outcome"],
            "special_conditions": t.get("special_conditions", []),
            "initial_fingerprint": t["starting_repository"]["initial_fingerprint"],
            "timeout_s": t["timeout_s"], "profiles": [p for p in ("smoke", "standard", "extended") if t["id"] in manifest["profiles"][p]["task_ids"]],
        })
    return out


def format_profiles_text() -> str:
    manifest = _read_manifest_raw()
    lines = [f"{manifest['benchmark']['name']}@{manifest['benchmark']['version']} — {manifest['counts']['tasks']} tasks, {manifest['counts']['categories']} categories"]
    for name in ("smoke", "standard", "extended"):
        pf = manifest["profiles"][name]
        lines.append(f"  {name}: {pf['task_count']} tasks (recommended repetitions={pf['recommended_repetitions']}) — {pf['purpose']}")
        lines.append("    " + ", ".join(pf["task_ids"]))
    lines.append("  languages: " + ", ".join(f"{k}={v}" for k, v in manifest["counts"]["languages"].items()))
    lines.append("  Note: 30 tasks support descriptive comparisons and pipeline validation, not claims of statistical significance.")
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------
# Benchmark runner integrated with ATH-ELIA-LAB-01
# ------------------------------------------------------------------------------------------------
def _bench_experiment(task: dict[str, Any], *, harness: str, ief_components: list[Any], repetitions: int, seed: int,
                      provider_routing: dict[str, Any] | None = None) -> dict[str, Any]:
    tp = dict(task["tool_permissions"])
    max_steps = int(task.get("max_steps", 24))
    timeout_s = float(task["timeout_s"])
    doc = {
        "schema_version": "athelia.lab.experiment.v1",
        "id": f"bench-{task['id'].lower()}"[:80],
        "version": "1.0.0",
        "title": f"Benchmark task {task['id']} — {task['title']}",
        "description": f"ATH-ELIA-BENCH-01 benchmark task runner for {task['id']} ({task['category']}); offline scripted-mock validation only.",
        "task_suite": BENCH_SUITE_NAME,
        "task_suite_version": BENCH_SUITE_VERSION,
        "tasks": [task["id"]],
        "repository_fixture_revision": "athelia-bench-fixtures-v1",
        "harness_revision": f"athelia-lab-{LAB_VERSION}",
        "harness": harness,
        "provider": {"id": "mock", "route": "loopback-scripted-mock"},
        "model": {
            "id": "mock-1", "revision": "scripted-mock-v1", "variant": "low",
            "parameters": {"temperature": 0.2},
            "reasoning": {"enabled": True, "effort": "low"},
            "context": {"instructions": [], "max_output_tokens": None},
        },
        "ief_components": ief_components,
        "tool_permissions": tp,
        "limits": {
            "max_steps": max_steps,
            "max_execution_duration_s": timeout_s,
            "max_estimated_cost_usd": 1.0,
            "max_requests": max_steps,
            "max_tokens": None,
        },
        "repetitions": int(repetitions),
        "seed": int(seed),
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
    if provider_routing is not None:
        doc["provider_routing"] = provider_routing
    return doc


def run_benchmark(
    profile: str = "smoke",
    *,
    task_filter: list[str] | None = None,
    harness: str = "athelia",
    ief_components: list[Any] | None = None,
    provider_routing: dict[str, Any] | None = None,
    repetitions: int = 1,
    seed: int = 20261215,
    runs_dir: Path | None = None,
    bench_run_id: str | None = None,
    keep_workspaces: bool | None = None,
) -> tuple[Path, dict[str, Any]]:
    checked = validate_benchmark_manifest()
    if not checked["ok"]:
        raise BenchmarkError("benchmark manifest validation failed: " + "; ".join(checked["errors"][:5]))
    manifest = checked["manifest"]
    if profile not in manifest["profiles"]:
        raise BenchmarkError(f"unknown benchmark profile {profile!r}; available: {sorted(manifest['profiles'])}")
    task_ids = list(manifest["profiles"][profile]["task_ids"])
    if task_filter:
        for tid in task_filter:
            _task_by_id(manifest, tid)
            if tid not in manifest["profiles"][profile]["task_ids"]:
                raise BenchmarkError(f"task {tid!r} is not in profile {profile!r}")
        task_ids = [tid for tid in task_ids if tid in set(task_filter)]
    if not isinstance(repetitions, int) or repetitions < 1 or repetitions > 100:
        raise BenchmarkError("repetitions must be an integer in [1, 100]")
    harness = harness.lower()
    if harness not in ("athelia", "opencode"):
        raise BenchmarkError("harness must be 'athelia' or 'opencode'")
    ief_norm = normalize_ief_components(ief_components or [], harness)
    ief_ids = [c["id"] for c in ief_norm]
    if provider_routing is not None and task_ids:
        normalize_experiment(_bench_experiment(_task_by_id(manifest, task_ids[0]), harness=harness,
                                                ief_components=list(ief_components or []), repetitions=repetitions,
                                                seed=seed, provider_routing=provider_routing))
    rd = Path(runs_dir).expanduser().resolve() if runs_dir else default_runs_dir()
    rid = bench_run_id or f"bench-{profile}-{utc_stamp().lower()}-{secrets.token_hex(3)}"
    validate_run_id(rid)
    started_at = now_iso()
    protected_before = verify_protected_files(manifest)
    if protected_before:
        raise BenchmarkError("protected benchmark files invalid before run: " + "; ".join(protected_before[:5]))
    bench_dir = rd / "benchmark-runs" / rid
    if bench_dir.exists():
        raise StorageError(f"benchmark run directory already exists: {bench_dir}")
    bench_dir.mkdir(parents=True)
    task_results = []
    for tid in task_ids:
        task = _task_by_id(manifest, tid)
        lab_run_id = f"{rid}--{tid}"
        exp_doc = _bench_experiment(task, harness=harness, ief_components=list(ief_components or []), repetitions=repetitions, seed=seed,
                                    provider_routing=provider_routing)
        print(f"[bench:{profile}] {tid}", file=sys.stderr, flush=True)
        task_entry: dict[str, Any] = {
            "task_id": tid, "category": task["category"], "language": task["language"],
            "difficulty": task["difficulty"], "expected_outcome": task["expected_outcome"],
            "expected_behavior": task["expected_engineering_behavior"],
            "lab_run_id": lab_run_id, "benchmark_passed": False, "failure_classification": "infrastructure",
            "check_summary": {}, "rubric": {}, "error": None,
        }
        try:
            lab_run_dir, lab_summary = run_experiment(
                exp_doc, runs_dir=rd, run_id=lab_run_id, experiment_path=str(MANIFEST_PATH),
                experiment_file_sha256=sha256_file(MANIFEST_PATH), keep_workspaces=keep_workspaces,
            )
            run_doc = load_run(lab_run_dir)
            trials = collect_trials(lab_run_dir, run_doc)
            task_entry["lab_run_dir"] = str(lab_run_dir)
            task_entry["lab_summary_status"] = lab_summary.get("status")
            if not trials:
                raise BenchmarkError("lab run produced no trials")
            trial = trials[0]
            task_entry["trial_id"] = trial["trial_id"]
            task_entry["lab_classification"] = trial.get("classification")
            task_entry["lab_failure_category"] = trial.get("failure_category")
            task_entry["lab_acceptance_passed"] = bool(trial.get("acceptance", {}).get("passed"))
            task_entry["lab_evaluation_passed"] = bool(trial.get("evaluation", {}).get("passed"))
            task_entry["cost_usd"] = ((trial.get("measurements") or {}).get("usage") or {}).get("cost_usd", 0.0)
            task_entry["duration_ms"] = trial.get("duration_ms")
            task_entry["reproducibility_digest"] = trial.get("reproducibility_digest")
            td = trial_dir_path(lab_run_dir, trial["trial_id"])
            checks_path = td / "bench-check-results.json"
            checks = read_json(checks_path) if checks_path.is_file() else None
            check_eval = {"checked": False}
            if checks:
                chk_list = checks.get("checks") or []
                acc_checks = [c for c in chk_list if c.get("kind") == "hidden_acceptance"]
                reg_checks = [c for c in chk_list if c.get("kind") == "regression"]
                check_eval = {
                    "checked": True,
                    "acceptance_passed": bool(acc_checks) and all(c.get("passed") for c in acc_checks),
                    "regression_passed": bool(reg_checks) and all(c.get("passed") for c in reg_checks),
                    "checks": [{"id": c.get("id"), "kind": c.get("kind"), "passed": bool(c.get("passed")), "exit_code": c.get("exit_code"), "duration_ms": c.get("duration_ms"), "output_tail": c.get("output_tail", "")[-500:]} for c in chk_list],
                }
            benchmark_passed = bool(check_eval.get("checked") and check_eval.get("acceptance_passed") and check_eval.get("regression_passed") and trial.get("classification") == "success")
            if not checks or not check_eval.get("checked"):
                failure_cls = "infrastructure"
                task_entry["error"] = "benchmark check results missing (protected check runner did not produce results)"
            elif trial.get("failure_category") == "infrastructure":
                failure_cls = "infrastructure"
                task_entry["error"] = trial.get("infra_error") or "infrastructure failure in lab trial"
            elif benchmark_passed:
                failure_cls = "none"
            else:
                failure_cls = "agent"
                task_entry["error"] = trial.get("error") or "hidden acceptance/regression check failed"
            task_entry["benchmark_passed"] = benchmark_passed
            task_entry["failure_classification"] = failure_cls
            task_entry["check_summary"] = check_eval
            task_entry["rubric"] = {
                "scoring": "binary",
                "criteria": [
                    {"id": "hidden_acceptance", "required": True, "passed": bool(check_eval.get("acceptance_passed"))},
                    {"id": "regression", "required": True, "passed": bool(check_eval.get("regression_passed"))},
                ],
                "passed": benchmark_passed,
            }
            task_entry["lab_trial_classification"] = trial.get("classification")
        except Exception as e:  # noqa: BLE001
            task_entry["failure_classification"] = "infrastructure"
            task_entry["error"] = f"{type(e).__name__}: {e}"
            task_entry["benchmark_passed"] = False
        task_results.append(task_entry)
    protected_after = verify_protected_files(manifest)
    protected_ok = protected_before == [] and protected_after == []
    infra = sum(1 for r in task_results if r["failure_classification"] == "infrastructure")
    passed = sum(1 for r in task_results if r["benchmark_passed"])
    by_cat: dict[str, dict[str, int]] = {}
    by_lang: dict[str, dict[str, int]] = {}
    by_outcome: dict[str, dict[str, int]] = {}
    for r in task_results:
        cat = r["category"].split("_")[0]
        for bucket, key in ((by_cat, cat), (by_lang, r["language"]), (by_outcome, r["expected_outcome"])):
            b = bucket.setdefault(key, {"total": 0, "passed": 0})
            b["total"] += 1
            b["passed"] += 1 if r["benchmark_passed"] else 0
    summary = {
        "tasks": len(task_results), "passed": passed, "failed": len(task_results) - passed,
        "pass_rate": (passed / len(task_results)) if task_results else 0.0,
        "agent_failures": sum(1 for r in task_results if r["failure_classification"] == "agent"),
        "infrastructure_failures": infra,
        "by_category": by_cat, "by_language": by_lang, "by_expected_outcome": by_outcome,
        "protected_files_unchanged": protected_ok,
    }
    result_doc = {
        "schema_version": RUN_SCHEMA,
        "result_format": RESULT_FORMAT,
        "benchmark": manifest["benchmark"],
        "run_id": rid,
        "profile": profile,
        "task_ids": task_ids,
        "config": {
            "harness": harness, "ief_components": ief_ids, "repetitions": repetitions, "seed": seed,
            "provider": "mock", "route": "loopback-scripted-mock", "offline_mock": True,
            "provider_routing": provider_routing,
        },
        "started_at": started_at,
        "completed_at": now_iso(),
        "environment": platform_info(),
        "summary": summary,
        "task_results": task_results,
        "protected_files_unchanged": protected_ok,
        "evidence_scope": "Offline scripted-mock validation only. Results validate benchmark/lab integration and mechanics; they are never evidence of real model intelligence or real provider economics.",
    }
    agg_path = bench_dir / "benchmark-run.json"
    atomic_write_json(agg_path, result_doc)
    return agg_path, result_doc


def format_bench_run_text(doc: dict[str, Any]) -> str:
    s = doc["summary"]
    lines = [
        f"Benchmark run: {doc['run_id']}  profile={doc['profile']}  harness={doc['config']['harness']}  ief={doc['config']['ief_components'] or 'none'}",
        f"Tasks: {s['tasks']}  passed={s['passed']} failed={s['failed']}  pass_rate={s['pass_rate']:.2f}  agent_failures={s['agent_failures']} infrastructure_failures={s['infrastructure_failures']}",
        f"By category: {s['by_category']}",
        f"By language: {s['by_language']}",
        f"By expected outcome: {s['by_expected_outcome']}",
        f"Protected files unchanged: {doc['protected_files_unchanged']}",
    ]
    for r in doc["task_results"]:
        flag = "PASS" if r["benchmark_passed"] else ("INFRA" if r["failure_classification"] == "infrastructure" else "FAIL")
        lines.append(f"  [{flag}] {r['task_id']} ({r['language']}, {r['expected_outcome']}) lab={r.get('lab_trial_classification')} error={str(r.get('error'))[:120]}")
    lines.append(doc.get("evidence_scope", ""))
    return "\n".join(lines)
