#!/usr/bin/env python3
"""ATH-ELIA-EXPERIMENT-01 offline overnight integration/validation campaign runner.

Offline loopback scripted-mock only; no live inference, credentials, spend or external network.
Usage:
    python runtime/athelia/lab/run_overnight_campaign.py --out <evidence-dir> --stage all
    python runtime/athelia/lab/run_overnight_campaign.py --out <evidence-dir> --stage campaign
    python runtime/athelia/lab/run_overnight_campaign.py --out <evidence-dir> --stage stress
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LAB_DIR))

from athelia_lab.overnight import run_campaign, run_stress  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="ATH-ELIA-EXPERIMENT-01 offline campaign runner")
    ap.add_argument("--out", required=True, help="evidence output directory")
    ap.add_argument("--stage", choices=["all", "campaign", "stress"], default="all")
    args = ap.parse_args()
    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    if args.stage in ("all", "campaign"):
        s = run_campaign(out)
        print(f"campaign complete: {len(s['configs'])} configurations, elapsed={s['elapsed_s']}s")
    if args.stage in ("all", "stress"):
        s = run_stress(out)
        print(f"stress complete: {len(s['scenarios'])} scenarios, elapsed={s['elapsed_s']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
