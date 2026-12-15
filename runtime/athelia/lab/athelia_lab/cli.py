"""Command-line interface for the Athelia Intelligence Experimentation Laboratory."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import IEF_COMPONENTS, LAB_VERSION
from .config import ConfigError, list_experiments, list_tasks, load_experiment_document, resolve_experiment
from .engine import EngineSetupError
from .benchmark import (
    BenchmarkError, format_bench_run_text, format_profiles_text, format_validation_text,
    list_benchmark_tasks, run_benchmark, validate_benchmark,
)
from .runner import resume_run, run_experiment
from .storage import (
    StorageError,
    build_comparison,
    build_summary,
    collect_trials,
    default_runs_dir,
    export_run,
    format_comparison_text,
    format_summary_text,
    load_run,
    resolve_run_dir,
)
from .util import atomic_write_json, atomic_write_text, now_iso, sha256_file


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _run_ref_and_docs(args: argparse.Namespace) -> tuple[Path, Path, dict[str, Any]]:
    path, doc = load_experiment_document(args.experiment)
    return path, path, doc


def cmd_list_experiments(args: argparse.Namespace) -> int:
    rows = list_experiments()
    if args.json:
        _print_json(rows)
    else:
        if not rows:
            print("No experiments found.")
        for r in rows:
            if r.get("error"):
                print(f"{r['id']}  INVALID: {r['error']}")
            else:
                print(f"{r['id']}@{r['version']}  mode={r['mode']}  suite={r['task_suite']}  tasks={','.join(r['tasks'])}  reps={r['repetitions']}  seed={r['seed']}")
    return 0


def cmd_list_tasks(args: argparse.Namespace) -> int:
    rows = list_tasks(args.suite)
    if args.json:
        _print_json(rows)
    else:
        for r in rows:
            print(f"{r['suite']}@{r['suite_version']}  {r['id']}@{r['version']}  fixture={r['fixture']}  checks={len(r['acceptance_command'])}-part acceptance")
            print(f"    {r['title']}")
    return 0


def cmd_list_components(args: argparse.Namespace) -> int:
    rows = [{"id": cid, "description": spec["description"], "default_params": spec["default_params"]} for cid, spec in IEF_COMPONENTS.items()]
    if args.json:
        _print_json(rows)
    else:
        for r in rows:
            print(f"{r['id']}: {r['description']}  defaults={r['default_params']}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    _, doc = load_experiment_document(args.experiment)
    resolved = resolve_experiment(doc, task_filter=args.task or None, repetitions_override=args.repetitions)
    out = {
        "ok": True,
        "experiment": resolved["experiment"]["id"],
        "version": resolved["experiment"]["version"],
        "mode": resolved["mode"],
        "harness": resolved["experiment"]["harness"],
        "ief_components": [c["id"] for c in resolved["experiment"]["ief_components"]],
        "tasks": [t["id"] for t in resolved["tasks"]],
        "repetitions": resolved["experiment"]["repetitions"],
        "seed": resolved["experiment"]["seed"],
        "config_fingerprint": resolved["config_fingerprint"],
        "suite_digest": resolved["suite_digest"],
        "fixture_digest": resolved["fixture_digest"],
    }
    if args.json:
        _print_json(out)
    else:
        print(f"VALID: {out['experiment']}@{out['version']} mode={out['mode']} tasks={','.join(out['tasks'])} reps={out['repetitions']} seed={out['seed']}")
        print(f"fingerprint={out['config_fingerprint']}")
        print(f"suite_digest={out['suite_digest']} fixture_digest={out['fixture_digest']}")
    return 0


def _load_exp_path_doc(ref: str) -> tuple[Path, dict[str, Any], str]:
    path, doc = load_experiment_document(ref)
    return path, doc, sha256_file(path)


def cmd_run(args: argparse.Namespace) -> int:
    path, doc, sha = _load_exp_path_doc(args.experiment)
    if args.offline_mock and isinstance(doc.get("provider"), dict) and doc["provider"].get("id") != "mock":
        raise ConfigError("--offline-mock conflicts with a non-mock provider configuration")
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else default_runs_dir()
    run_dir, summary = run_experiment(
        doc, runs_dir=rd, run_id=args.run_id, task_filter=args.task or None,
        repetitions_override=args.repetitions, experiment_path=str(path), experiment_file_sha256=sha,
        keep_workspaces=args.keep_workspaces,
    )
    if args.json:
        _print_json({"run_dir": str(run_dir), "summary": summary})
    else:
        print(f"Run directory: {run_dir}")
        run_doc = load_run(run_dir)
        print(format_summary_text(run_doc, summary))
    return 2 if ((summary.get("failures") or {}).get("infrastructure", 0) > 0) else 0


def cmd_resume(args: argparse.Namespace) -> int:
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else default_runs_dir()
    run_dir, summary = resume_run(args.run, runs_dir=rd, keep_workspaces=args.keep_workspaces)
    run_doc = load_run(run_dir)
    missing = summary.get("planned_trials", 0) - summary.get("completed_trials", 0)
    if args.json:
        _print_json({"run_dir": str(run_dir), "summary": summary, "missing_trials": missing})
    else:
        print(f"Run directory: {run_dir}")
        print(format_summary_text(run_doc, summary))
    if missing > 0:
        print(f"error: run still has {missing} incomplete trial(s)", file=sys.stderr)
        return 3
    return 2 if ((summary.get("failures") or {}).get("infrastructure", 0) > 0) else 0


def _load_run_summary(ref: str, runs_dir: Path) -> tuple[Path, dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    run_dir = resolve_run_dir(ref, runs_dir)
    run_doc = load_run(run_dir)
    trials = collect_trials(run_dir, run_doc)
    summary = build_summary(run_doc, trials)
    return run_dir, run_doc, summary, trials


def _trial_rows(trials: list[dict[str, Any]]) -> str:
    lines = []
    for t in trials:
        acc = (t.get("acceptance") or {}).get("passed")
        ver = (t.get("verification") or {}).get("runtime_task_state") or "-"
        cost = ((t.get("measurements") or {}).get("usage") or {}).get("cost_usd", 0)
        lines.append(f"  {t.get('trial_id'):<34} {t.get('classification'):<20} acceptance={str(acc):<5} runtime={ver:<10} cost=${cost:.6f}")
    return "\n".join(lines)


def cmd_show(args: argparse.Namespace) -> int:
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else default_runs_dir()
    run_dir, run_doc, summary, trials = _load_run_summary(args.run, rd)
    if args.json:
        _print_json({"run_dir": str(run_dir), "run": run_doc, "summary": summary, "trials": trials})
    else:
        print(f"Run directory: {run_dir}")
        print(format_summary_text(run_doc, summary))
        if trials:
            print("Trials:")
            print(_trial_rows(trials))
    return 0


def _write_comparison(cmp: dict[str, Any], args: argparse.Namespace) -> None:
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(p, cmp)


def cmd_compare(args: argparse.Namespace) -> int:
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else default_runs_dir()
    dir_a, run_a, summary_a, _ = _load_run_summary(args.run_a, rd)
    dir_b, run_b, summary_b, _ = _load_run_summary(args.run_b, rd)
    cmp = build_comparison(run_a, summary_a, run_b, summary_b)
    cmp["a"]["run_dir"] = str(dir_a)
    cmp["b"]["run_dir"] = str(dir_b)
    _write_comparison(cmp, args)
    if args.json:
        _print_json(cmp)
    else:
        print(format_comparison_text(cmp))
        if args.out:
            print(f"Comparison written: {args.out}")
    infra = ((summary_a.get("failures") or {}).get("infrastructure", 0) or 0) + ((summary_b.get("failures") or {}).get("infrastructure", 0) or 0)
    return 2 if infra else 0


def cmd_compare_experiments(args: argparse.Namespace) -> int:
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else default_runs_dir()
    pa, doca, shaa = _load_exp_path_doc(args.exp_a)
    pb, docb, shab = _load_exp_path_doc(args.exp_b)
    if args.offline_mock and any(isinstance(d.get("provider"), dict) and d["provider"].get("id") != "mock" for d in (doca, docb)):
        raise ConfigError("--offline-mock conflicts with a non-mock provider configuration")
    ida = (args.run_id_a or f"{Path(args.exp_a).stem}-a")
    idb = (args.run_id_b or f"{Path(args.exp_b).stem}-b")
    # Ensure unique run ids if explicitly supplied ones already exist.
    if (rd / ida).exists():
        ida = ida + "-" + now_iso().replace(":", "").replace("-", "").replace(".", "")[-8:]
    if (rd / idb).exists():
        idb = idb + "-" + now_iso().replace(":", "").replace("-", "").replace(".", "")[-8:]
    dir_a, summary_a = run_experiment(
        doca, runs_dir=rd, run_id=ida, task_filter=args.task or None, repetitions_override=args.repetitions,
        experiment_path=str(pa), experiment_file_sha256=shaa, keep_workspaces=args.keep_workspaces,
    )
    dir_b, summary_b = run_experiment(
        docb, runs_dir=rd, run_id=idb, task_filter=args.task or None, repetitions_override=args.repetitions,
        experiment_path=str(pb), experiment_file_sha256=shab, keep_workspaces=args.keep_workspaces,
    )
    run_a = load_run(dir_a)
    run_b = load_run(dir_b)
    summary_a = build_summary(run_a, collect_trials(dir_a, run_a))
    summary_b = build_summary(run_b, collect_trials(dir_b, run_b))
    cmp = build_comparison(run_a, summary_a, run_b, summary_b)
    cmp["a"]["run_dir"] = str(dir_a)
    cmp["b"]["run_dir"] = str(dir_b)
    _write_comparison(cmp, args)
    if args.json:
        _print_json(cmp)
    else:
        print(format_comparison_text(cmp))
        print(f"\nRuns: A={dir_a}\n      B={dir_b}")
        if args.out:
            print(f"Comparison written: {args.out}")
    infra = ((summary_a.get("failures") or {}).get("infrastructure", 0) or 0) + ((summary_b.get("failures") or {}).get("infrastructure", 0) or 0)
    return 2 if infra else 0


def cmd_export(args: argparse.Namespace) -> int:
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else default_runs_dir()
    run_dir = resolve_run_dir(args.run, rd)
    text = export_run(run_dir, args.format, args.out)
    if text is not None:
        sys.stdout.write(text)
        if not text.endswith("\n"):
            sys.stdout.write("\n")
    else:
        print(f"Exported {args.format} to {args.out}")
    return 0



def cmd_bench_list(args: argparse.Namespace) -> int:
    rows = list_benchmark_tasks(args.profile, args.category)
    if args.json:
        _print_json(rows)
    else:
        for r in rows:
            print(f"{r['id']}  {r['category'].split('_')[0]}  {r['difficulty']:<8} {r['language']:<10} outcome={r['expected_outcome']:<13} profiles={','.join(r['profiles'])}")
            print(f"    {r['title']}  special={r['special_conditions']}")
        print(f"{len(rows)} task(s)")
    return 0


def cmd_bench_profiles(args: argparse.Namespace) -> int:
    if args.json:
        from .benchmark import _read_manifest_raw
        m = _read_manifest_raw()
        _print_json({"benchmark": m["benchmark"], "profiles": m["profiles"], "counts": m["counts"]})
    else:
        print(format_profiles_text())
    return 0


def cmd_bench_validate(args: argparse.Namespace) -> int:
    rep = validate_benchmark(task_ids=args.task or None, run_negatives=not args.no_negative)
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(p, rep)
    if args.json:
        _print_json(rep)
    else:
        print(format_validation_text(rep))
        if args.out:
            print(f"Validation report written: {args.out}")
    return 0 if rep["ok"] else 1


def cmd_bench_run(args: argparse.Namespace) -> int:
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else default_runs_dir()
    agg_path, doc = run_benchmark(
        args.profile, task_filter=args.task or None, harness=args.harness,
        ief_components=args.ief_component or [], repetitions=args.repetitions,
        seed=args.seed, runs_dir=rd, bench_run_id=args.bench_run_id, keep_workspaces=args.keep_workspaces,
    )
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(p, doc)
    if args.json:
        _print_json({"aggregate_path": str(agg_path), "result": doc})
    else:
        print(f"Aggregate result: {agg_path}")
        print(format_bench_run_text(doc))
    infra = int((doc.get("summary") or {}).get("infrastructure_failures", 0))
    return 2 if (infra > 0 or not doc.get("protected_files_unchanged", False)) else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="athelia-lab", description="Athelia Intelligence Experimentation Laboratory (offline mock only)")
    p.add_argument("--version", action="version", version=f"athelia-lab {LAB_VERSION}")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("list-experiments", help="list available experiment definitions")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list_experiments)

    sp = sub.add_parser("list-tasks", help="list benchmark tasks in task suites")
    sp.add_argument("--suite", help="task suite name")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list_tasks)

    sp = sub.add_parser("list-components", help="list available experimental IEF components")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list_components)

    sp = sub.add_parser("validate", help="validate an experiment definition, suite pin and fixture digests")
    sp.add_argument("experiment", help="experiment id or path")
    sp.add_argument("--task", action="append", help="restrict to a task (repeatable)")
    sp.add_argument("--repetitions", type=int, help="override repetition count")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_validate)

    sp = sub.add_parser("run", help="run an experiment (suite or --task) against the offline mock")
    sp.add_argument("experiment", help="experiment id or path")
    sp.add_argument("--task", action="append", help="run only this task from the experiment (repeatable)")
    sp.add_argument("--repetitions", type=int, help="override repetition count")
    sp.add_argument("--offline-mock", action="store_true", help="explicitly confirm offline scripted-mock execution (only mode enabled)")
    sp.add_argument("--runs-dir", help="result store root (default $ATHELIA_LAB_RUNS_DIR or ~/.athelia/lab/runs)")
    sp.add_argument("--run-id", help="explicit run directory id")
    sp.add_argument("--keep-workspaces", action="store_true", help="keep disposable workspaces for debugging (default removes them)")
    sp.add_argument("--json", action="store_true", help="print machine-readable JSON")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("resume", help="safely resume an interrupted run (skips completed trials, cleans partial trials)")
    sp.add_argument("run", help="run id or run directory")
    sp.add_argument("--runs-dir")
    sp.add_argument("--keep-workspaces", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_resume)

    sp = sub.add_parser("show", help="display summarized results for a run")
    sp.add_argument("run")
    sp.add_argument("--runs-dir")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("export", help="export run results as json, jsonl or csv")
    sp.add_argument("run")
    sp.add_argument("--format", choices=["json", "jsonl", "csv"], default="json")
    sp.add_argument("--out", help="output file (default stdout)")
    sp.add_argument("--runs-dir")
    sp.set_defaults(func=cmd_export)

    sp = sub.add_parser("compare", help="compare two completed runs")
    sp.add_argument("run_a")
    sp.add_argument("run_b")
    sp.add_argument("--runs-dir")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--out", help="write comparison JSON to this path")
    sp.set_defaults(func=cmd_compare)

    sp = sub.add_parser("compare-experiments", help="run two experiment configurations and compare them")
    sp.add_argument("exp_a")
    sp.add_argument("exp_b")
    sp.add_argument("--task", action="append", help="restrict both runs to this task (repeatable)")
    sp.add_argument("--repetitions", type=int, help="override repetition count for both")
    sp.add_argument("--offline-mock", action="store_true")
    sp.add_argument("--runs-dir")
    sp.add_argument("--run-id-a")
    sp.add_argument("--run-id-b")
    sp.add_argument("--keep-workspaces", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--out", help="write comparison JSON to this path")
    sp.set_defaults(func=cmd_compare_experiments)

    sp = sub.add_parser("bench-list", help="list ATH-ELIA-BENCH-01 benchmark tasks")
    sp.add_argument("--profile", choices=["smoke", "standard", "extended"])
    sp.add_argument("--category", help="category letter A-F")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_bench_list)

    sp = sub.add_parser("bench-profiles", help="show benchmark profiles and task counts")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_bench_profiles)

    sp = sub.add_parser("bench-validate", help="validate benchmark fixtures, hidden checks, reference solutions and negative controls")
    sp.add_argument("--task", action="append", help="validate only this task (repeatable)")
    sp.add_argument("--no-negative", action="store_true", help="skip negative-control validation")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--out", help="write validation report JSON")
    sp.set_defaults(func=cmd_bench_validate)

    sp = sub.add_parser("bench-run", help="run a benchmark profile through the lab runner (offline scripted mock)")
    sp.add_argument("--profile", choices=["smoke", "standard", "extended"], default="smoke")
    sp.add_argument("--task", action="append", help="restrict to task(s) in the profile (repeatable)")
    sp.add_argument("--offline-mock", action="store_true", help="explicitly confirm offline scripted-mock benchmark execution (only mode enabled)")
    sp.add_argument("--harness", choices=["athelia", "opencode"], default="athelia")
    sp.add_argument("--ief-component", action="append", help="experimental IEF component id (repeatable; requires harness=athelia)")
    sp.add_argument("--repetitions", type=int, default=1)
    sp.add_argument("--seed", type=int, default=20261215)
    sp.add_argument("--runs-dir")
    sp.add_argument("--bench-run-id")
    sp.add_argument("--keep-workspaces", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--out", help="also write aggregate benchmark result JSON to this path")
    sp.set_defaults(func=cmd_bench_run)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except StorageError as e:
        print(f"storage error: {e}", file=sys.stderr)
        return 2
    except EngineSetupError as e:
        print(f"engine error: {e}", file=sys.stderr)
        return 2
    except BenchmarkError as e:
        print(f"benchmark error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted (safe to resume the run later with 'resume')", file=sys.stderr)
        return 130
