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
from .economics import (
    LAB_MOCK_REGISTRY_PATH, SYNTHETIC_SCENARIO_PATH, SYNTHETIC_TEST_REGISTRY_PATH,
)
from .economics.pricing import PricingError, PricingRegistry, normalize_token_usage
from .economics.report import format_simulation_text, write_simulation_exports
from .economics.simulator import SimulatorError, load_scenario, run_simulation
from .economics.telemetry import TelemetryError, analyze_sources, format_analysis_text, write_exports
from .ief_analysis import (
    IefAnalysisError, format_analysis_text as format_ief_analysis_text, render_markdown as render_ief_markdown,
    retrieve_trial_evidence, run_analysis as run_ief_analysis, write_analysis_exports as write_ief_analysis_exports,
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
from .util import atomic_write_json, atomic_write_text, now_iso, read_json, sha256_file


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
    provider_routing = None
    if getattr(args, "provider_routing_file", None):
        try:
            provider_routing = read_json(Path(args.provider_routing_file))
        except Exception as e:  # noqa: BLE001
            raise ConfigError(f"could not read --provider-routing-file: {type(e).__name__}: {e}")
        if not isinstance(provider_routing, dict):
            raise ConfigError("--provider-routing-file must contain a JSON object")
    agg_path, doc = run_benchmark(
        args.profile, task_filter=args.task or None, harness=args.harness,
        ief_components=args.ief_component or [], provider_routing=provider_routing,
        repetitions=args.repetitions, seed=args.seed, runs_dir=rd, bench_run_id=args.bench_run_id,
        keep_workspaces=args.keep_workspaces,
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


def _econ_registries(values: list[str] | None) -> PricingRegistry:
    paths: list[Any] = list(values) if values else [LAB_MOCK_REGISTRY_PATH, SYNTHETIC_TEST_REGISTRY_PATH]
    return PricingRegistry.from_files(paths)


def cmd_econ_pricing_list(args: argparse.Namespace) -> int:
    reg = _econ_registries(args.registry)
    entries = reg.list_entries()
    if args.json:
        _print_json({"files": reg.files, "entries": entries})
    else:
        for e in entries:
            v = "verified" if e["verified"] else "UNVERIFIED/SYNTHETIC"
            print(f"{e['id']}  [{e['status']}] {v}  version={e['pricing_version']}  currency={e['currency']}")
            print(f"    {e['provider']}/{e['route']}  {e['model']}@{e['model_revision']}  base_rates(per M)={e['base_rates']} reasoning={e['reasoning_billing']}")
            flags = []
            if e["long_context"]: flags.append("long_context")
            if e["tiered_rates"]: flags.append(f"tiers={e['tiered_rates']}")
            if e["time_of_day"]: flags.append("peak/off_peak")
            if e["discounts"]: flags.append(f"discounts={e['discounts']}")
            if flags:
                print("    features: " + ", ".join(flags))
        print(f"{len(entries)} pricing entr{'y' if len(entries)==1 else 'ies'} from {len(reg.files)} registry file(s)")
    return 0


def cmd_econ_pricing_show(args: argparse.Namespace) -> int:
    reg = _econ_registries(args.registry)
    entry = reg.entry(args.entry)
    out = {"registry_version": reg.version_for(entry["id"]), "registry_files": reg.files, "entry": entry}
    if args.json:
        _print_json(out)
    else:
        print(f"Entry: {entry['id']}  registry_version={out['registry_version']}  status={entry['status']}  verified={entry['status'] == 'verified'}  currency={entry['currency']}")
        print(f"  {entry['provider']}/{entry['route']} {entry['model']}@{entry['model_revision']}  unit={entry['unit']}")
        print(f"  base_rates={entry['base_rates']}  reasoning_billing={entry['reasoning_billing']}")
        for k in ("long_context", "tiered_rates", "time_of_day", "provider_fee", "discounts", "effective_from", "effective_to"):
            if entry.get(k) not in (None, [], {}):
                print(f"  {k}={entry[k]}")
        ver = entry.get("verification") or {}
        print(f"  verification: status={ver.get('status')} source={ver.get('source')} verified_at={ver.get('verified_at')}")
        if entry.get("notes"):
            print(f"  notes: {entry['notes']}")
    return 0


def cmd_econ_pricing_calculate(args: argparse.Namespace) -> int:
    reg = _econ_registries(args.registry)
    if args.tokens_file:
        raw_text = Path(args.tokens_file).read_text(encoding="utf-8")
    else:
        raw_text = args.tokens
    if not raw_text:
        raise PricingError("provide --tokens JSON or --tokens-file")
    try:
        tokens = json.loads(raw_text)
    except Exception as e:
        raise PricingError(f"invalid --tokens JSON: {e}") from e
    semantics = None
    if args.semantics:
        try:
            semantics = json.loads(args.semantics)
        except Exception as e:
            raise PricingError(f"invalid --semantics JSON: {e}") from e
    entry = reg.entry(args.entry)
    normalized = normalize_token_usage(tokens, semantics)
    ctx: dict[str, Any] = {}
    if args.timestamp:
        ctx["timestamp_utc"] = args.timestamp
    if args.period_tokens_before is not None:
        ctx["period_tokens_before"] = args.period_tokens_before
    if args.currency:
        ctx["currency"] = args.currency
    calc = reg.calculate(entry, normalized, billing_context=ctx, already_normalized=True)
    _print_json({
        "registry_version": reg.version_for(entry["id"]), "entry_id": entry["id"], "entry_status": entry["status"],
        "price_verified": entry["status"] == "verified", "normalized_tokens": normalized,
        "billing_context": ctx, "calculation": calc,
    })
    return 0 if calc["status"] == "ok" else 1


def cmd_econ_analyze(args: argparse.Namespace) -> int:
    reg = _econ_registries(args.pricing_registry)
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else None
    analysis = analyze_sources(args.inputs, runs_dir=rd, registry=reg, pricing_entry_id=args.pricing_entry)
    written = write_exports(
        analysis, out_json=args.out_json, out_jsonl=args.out_jsonl, out_csv_dir=args.out_csv,
        out_md=args.out_md,
    )
    if args.json:
        _print_json(analysis)
    else:
        print(format_analysis_text(analysis))
        for kind, path in written.items():
            print(f"Wrote {kind}: {path}")
    return 0


def cmd_econ_simulate(args: argparse.Namespace) -> int:
    scenario_path = Path(args.scenario).expanduser().resolve() if args.scenario else SYNTHETIC_SCENARIO_PATH
    scenario = load_scenario(scenario_path)
    registry = _econ_registries(args.pricing_registry) if args.pricing_registry else None
    sim = run_simulation(scenario, registry=registry, pricing_entry_id=args.pricing_entry, include_downside=not args.no_downside)
    written = write_simulation_exports(sim, out_json=args.out_json, out_md=args.out_md)
    if args.json:
        _print_json(sim)
    else:
        print(format_simulation_text(sim))
        for kind, path in written.items():
            print(f"Wrote {kind}: {path}")
    return 0


def cmd_ief_compare(args: argparse.Namespace) -> int:
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else None
    analysis = run_ief_analysis(args.inputs, runs_dir=rd)
    written = write_ief_analysis_exports(analysis, out_json=args.out_json, out_md=args.out_md)
    if args.json:
        _print_json(analysis)
    else:
        print(format_ief_analysis_text(analysis))
        for kind, path in written.items():
            print(f"Wrote {kind}: {path}")
    return 0


def cmd_ief_evidence(args: argparse.Namespace) -> int:
    rd = Path(args.runs_dir).expanduser().resolve() if args.runs_dir else None
    res = retrieve_trial_evidence(args.run, args.trial, args.ref, runs_dir=rd, start_line=args.start_line, end_line=args.end_line, max_chars=args.max_chars)
    if args.json:
        _print_json(res)
    else:
        print(res["text"])
    return 0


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
    sp.add_argument("--provider-routing-file", help="JSON file containing an offline simulated provider_routing object (mock provider only)")
    sp.add_argument("--repetitions", type=int, default=1)
    sp.add_argument("--seed", type=int, default=20261215)
    sp.add_argument("--runs-dir")
    sp.add_argument("--bench-run-id")
    sp.add_argument("--keep-workspaces", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--out", help="also write aggregate benchmark result JSON to this path")
    sp.set_defaults(func=cmd_bench_run)

    # ---- ATH-ELIA-ECON-01 economics commands -------------------------------------------------
    sp = sub.add_parser("econ-pricing-list", help="list versioned pricing registry entries (synthetic/unverified entries clearly marked)")
    sp.add_argument("--registry", action="append", help="pricing registry JSON file (repeatable; default both bundled registries)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_econ_pricing_list)

    sp = sub.add_parser("econ-pricing-show", help="show one pricing registry entry")
    sp.add_argument("entry", help="pricing entry id")
    sp.add_argument("--registry", action="append")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_econ_pricing_show)

    sp = sub.add_parser("econ-pricing-calculate", help="calculate independent token cost from a pricing entry and raw/normalized token usage JSON")
    sp.add_argument("entry", help="pricing entry id")
    sp.add_argument("--registry", action="append")
    sp.add_argument("--tokens", help="token usage JSON object")
    sp.add_argument("--tokens-file", help="path to JSON file containing token usage")
    sp.add_argument("--semantics", help="token semantics JSON, e.g. {\"input_includes_cached\": true, \"output_includes_reasoning\": true}")
    sp.add_argument("--timestamp", help="ISO-8601 UTC timestamp for effective-date/peak-off-peak pricing")
    sp.add_argument("--period-tokens-before", type=int, help="cumulative period tokens before this request for tiered pricing")
    sp.add_argument("--currency", help="requested currency; mismatch yields explicit unavailable")
    sp.set_defaults(func=cmd_econ_pricing_calculate)

    sp = sub.add_parser("econ-analyze", help="analyze telemetry from lab run directories and/or benchmark aggregate JSON files (offline measured telemetry)")
    sp.add_argument("inputs", nargs="+", help="lab run directory/id or benchmark aggregate JSON file")
    sp.add_argument("--runs-dir", help="lab runs root for resolving run ids")
    sp.add_argument("--pricing-registry", action="append", help="pricing registry JSON file (repeatable; default both bundled registries)")
    sp.add_argument("--pricing-entry", help="explicit pricing entry override (otherwise lookup by provider/route/model/revision)")
    sp.add_argument("--out-json", help="write full analysis JSON")
    sp.add_argument("--out-jsonl", help="write record-level JSONL (meta + task/request/tool records)")
    sp.add_argument("--out-csv", help="write CSV directory (requests.csv, tools.csv, tasks.csv)")
    sp.add_argument("--out-md", help="write local Markdown report")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_econ_analyze)

    sp = sub.add_parser("econ-simulate", help="run synthetic subscription economics simulation (60%/70% allocations, 0-80%% IEF savings, 12B feasibility)")
    sp.add_argument("scenario", nargs="?", help="scenario JSON (default bundled synthetic subscription scenarios)")
    sp.add_argument("--pricing-registry", action="append")
    sp.add_argument("--pricing-entry", help="pricing entry id override")
    sp.add_argument("--no-downside", action="store_true", help="skip downside scenario grid")
    sp.add_argument("--out-json", help="write simulation JSON")
    sp.add_argument("--out-md", help="write local Markdown simulation report")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_econ_simulate)

    # ---- ATH-ELIA-IEF-01 experimental comparison / evidence retrieval -------------------------
    sp = sub.add_parser("ief-compare", help="compare baseline vs IEF component runs (offline context measurements, prefix stability, retrieval reduction, preservation, overhead)")
    sp.add_argument("inputs", nargs="+", help="lab run directories/ids or benchmark aggregate JSON files; first input is the baseline")
    sp.add_argument("--runs-dir", help="lab runs root for resolving run ids")
    sp.add_argument("--out-json", help="write full IEF comparison analysis JSON")
    sp.add_argument("--out-md", help="write local Markdown IEF comparison report")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_ief_compare)

    sp = sub.add_parser("ief-evidence", help="retrieve persisted local full evidence for a truncated IEF tool result (on-demand evidence access)")
    sp.add_argument("run", help="lab run directory/id")
    sp.add_argument("trial", help="trial id")
    sp.add_argument("ref", help="evidence ref from marker, e.g. ief-evidence/<file>.txt")
    sp.add_argument("--runs-dir")
    sp.add_argument("--start-line", type=int)
    sp.add_argument("--end-line", type=int)
    sp.add_argument("--max-chars", type=int, default=8000)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_ief_evidence)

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
    except (PricingError, SimulatorError, TelemetryError) as e:
        print(f"economics error: {e}", file=sys.stderr)
        return 2
    except IefAnalysisError as e:
        print(f"ief error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted (safe to resume the run later with 'resume')", file=sys.stderr)
        return 130
