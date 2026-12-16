#!/usr/bin/env python3
"""ATH-ELIA-IEF-Phase-02 Velona preparation and gated execution CLI.

Offline preparation commands never contact Velona or spend credit:
  prepare    write frozen profile/tasks/arms/order/qualification assets
  preflight  emit the founder preflight readiness report (no network)
  reconcile  reconcile an existing INR ledger against manual before/after wallet balances
  qualify    stage 1 GATED: run Q1-Q5 probes, persist immutable evidence (never accepts predicted after-wallet)
  finalize-qualification  stage 2: reconcile Q6 against original ledger with actual observed after-wallet, no paid retries
  run-arm / run-sequence  run prepared arms (GATED, required explicit flag + env gates + finalized live qualification)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LAB_DIR))

from athelia_lab import phase2, workload_profile  # noqa: E402
from athelia_lab.config import ConfigError, VELONA_BENCHMARK_AUTHORIZATION_ENV, VELONA_LIVE_AUTHORIZATION_ENV  # noqa: E402
from athelia_lab.util import atomic_write_json  # noqa: E402


def _write_or_print(doc: dict, out_json: str | None, out_md: str | None, md: str | None) -> None:
    if out_json:
        atomic_write_json(Path(out_json), doc)
    if out_md and md is not None:
        p = Path(out_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(md, encoding="utf-8", newline="\n")
    if not out_json and not out_md:
        print(json.dumps(doc, indent=2, ensure_ascii=False))


def main() -> int:
    ap = argparse.ArgumentParser(description="ATH-ELIA-IEF-Phase-02 Velona preparation CLI (offline by default)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("prepare", help="write phase2 profile/frozen tasks/arms/execution order/qualification assets")
    sp.add_argument("--out", default=str(phase2.PHASE2_DIR))

    sp = sub.add_parser("preflight", help="emit preflight readiness report (no network, no spend)")
    sp.add_argument("--out-json")
    sp.add_argument("--out-md")

    sp = sub.add_parser("workload-profile", help="offline synthetic observed-average workload profile (no network/spend)")
    sp.add_argument("--out-json")
    sp.add_argument("--out-md")

    sp = sub.add_parser("qualify", help="GATED stage 1: run Q1-Q5 probes and persist immutable evidence (needs both live env gates + credential env)")
    sp.add_argument("--out-dir", required=True)
    sp.add_argument("--wallet-before-inr", type=float, help="observed wallet balance BEFORE probes (optional here; can be supplied to finalize if recorded)")
    sp.add_argument("--loopback-upstream-url", help="offline loopback validation only; never for paid Velona endpoint")
    sp.add_argument("--timeout", type=float, default=60.0)

    sp = sub.add_parser("finalize-qualification", help="stage 2: finalize Q6 wallet reconciliation against original ledger without repeating paid requests")
    sp.add_argument("--qualification-dir", required=True)
    sp.add_argument("--wallet-before-inr", type=float, help="observed wallet balance BEFORE probes (must match stage-1 recorded value if present)")
    sp.add_argument("--wallet-after-inr", type=float, required=True, help="actual observed wallet balance AFTER probes; never predict this in advance")
    sp.add_argument("--tolerance-inr", type=float, default=0.01)

    sp = sub.add_parser("reconcile", help="reconcile ledger usage cost against manual wallet before/after balances")
    sp.add_argument("--ledger", required=True)
    sp.add_argument("--wallet-before-inr", type=float)
    sp.add_argument("--wallet-after-inr", type=float)
    sp.add_argument("--tolerance-inr", type=float, default=0.01)
    sp.add_argument("--out-json")

    sp = sub.add_parser("run-arm", help="GATED: run one prepared Velona arm (A/B/C) over the frozen smoke tasks")
    sp.add_argument("--arm", required=True, choices=["A_baseline", "B_runtime_no_ief", "C_ief01_context"])
    sp.add_argument("--runs-dir", required=True)
    sp.add_argument("--run-id")
    sp.add_argument("--qualification-report", required=True, help="passed live qualification-report.json from 'qualify'")
    sp.add_argument("--confirm-live-spend", action="store_true")

    sp = sub.add_parser("run-sequence", help="GATED: run frozen counterbalanced 6 tasks x 3 arms order (one task per run)")
    sp.add_argument("--runs-dir", required=True)
    sp.add_argument("--run-id-prefix", default="velona-phase2")
    sp.add_argument("--qualification-report", required=True, help="passed live qualification-report.json from 'qualify'")
    sp.add_argument("--confirm-live-spend", action="store_true")

    args = ap.parse_args()
    if args.cmd == "prepare":
        res = phase2.write_phase2_assets(Path(args.out))
        print(f"Prepared phase2 assets in {res['dir']}")
        return 0
    if args.cmd == "preflight":
        rep = phase2.preflight_report()
        _write_or_print(rep, args.out_json, args.out_md, phase2.render_preflight_markdown(rep))
        print(f"Preflight readiness: {rep['readiness']['status']} (live_execution_performed={rep['live_execution_performed']}, spend_inr={rep['spend_inr']:.2f})")
        return 0
    if args.cmd == "workload-profile":
        prof = workload_profile.build_real_workload_profile()
        _write_or_print(prof, args.out_json, args.out_md, workload_profile.render_real_workload_profile_md(prof))
        print(f"Offline synthetic workload profile: {prof['id']} (live_requests_performed={prof['live_requests_performed']}, spend_inr={prof['spend_inr']:.2f})")
        return 0
    if args.cmd == "reconcile":
        res = phase2.reconcile_ledger_file(args.ledger, wallet_before_inr=args.wallet_before_inr,
                                           wallet_after_inr=args.wallet_after_inr, tolerance_inr=args.tolerance_inr)
        if args.out_json:
            atomic_write_json(Path(args.out_json), res)
        else:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["wallet_reconciliation"]["reconciled"] is not False else 2
    if args.cmd == "qualify":
        up = args.loopback_upstream_url
        if up:
            from urllib.parse import urlparse
            u = urlparse(up)
            if (u.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
                raise ConfigError("--loopback-upstream-url is restricted to loopback hosts for offline validation only")
        rep = phase2.run_qualification(out_dir=args.out_dir, upstream_base_url=up,
                                       wallet_before_inr=args.wallet_before_inr, timeout=args.timeout)
        print(f"Qualification stage 1 (Q1-Q5) probes_passed={rep['probes_passed']} finalized={rep['qualification_finalized']} "
              f"passed={rep['qualification_passed']} actual_cost_inr={rep['actual_calculated_cost_inr']} "
              f"evidence_sha256={rep['qualification_evidence_sha256']} next={rep['next_step']}")
        return 0 if rep["probes_passed"] else 2
    if args.cmd == "finalize-qualification":
        rep = phase2.finalize_qualification(args.qualification_dir, wallet_before_inr=args.wallet_before_inr,
                                            wallet_after_inr=args.wallet_after_inr, tolerance_inr=args.tolerance_inr)
        print(f"Qualification finalized={rep['qualification_finalized']} passed={rep['qualification_passed']} "
              f"probes_passed={rep['probes_passed']} wallet_status={rep['wallet_reconciliation']['status']} "
              f"actual_cost_inr={rep['actual_calculated_cost_inr']} next={rep['next_step']}")
        return 0 if rep["qualification_passed"] else 2
    # Paid execution commands are gated by both explicit flag and env gates (run_experiment also enforces).
    import os
    if not args.confirm_live_spend:
        raise ConfigError("live Velona arm execution requires --confirm-live-spend and explicit env gates after founder approval; no request was dispatched")
    if os.environ.get("ATHELIA_LAB_ALLOW_LIVE") != "1" or os.environ.get(VELONA_LIVE_AUTHORIZATION_ENV) != "1":
        raise ConfigError("live Velona execution gates are not set (ATHELIA_LAB_ALLOW_LIVE=1 and ATHELIA_LAB_ALLOW_VELONA_LIVE=1 required)")
    if os.environ.get(VELONA_BENCHMARK_AUTHORIZATION_ENV) != "1":
        raise ConfigError(
            "benchmark arm spending is not authorized separately from qualification: set "
            f"{VELONA_BENCHMARK_AUTHORIZATION_ENV}=1 only after founder approval of benchmark spend"
        )
    # Validate passed live qualification (Q1-Q6 incl. reconciled wallet) before any arm dispatch.
    phase2.validate_qualification_report(args.qualification_report)
    if args.cmd == "run-arm":
        res = phase2.run_arm(args.arm, runs_dir=Path(args.runs_dir), run_id=args.run_id,
                             qualification_report=args.qualification_report)
        print(json.dumps({"arm": res["arm"], "run_dir": res["run_dir"]}, indent=2))
        return 0
    if args.cmd == "run-sequence":
        res = phase2.run_sequence(runs_dir=Path(args.runs_dir), qualification_report=args.qualification_report,
                                  run_id_prefix=args.run_id_prefix)
        print(json.dumps(res, indent=2))
        return 0 if not res["stopped_early"] else 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
