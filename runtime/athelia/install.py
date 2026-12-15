#!/usr/bin/env python3
"""Install the Athelia runtime plugin into an OpenCode engine config directory.

Usage: python install.py --config-dir <dir> [--runtime-dir <dir>]

Copies plugin/athelia-runtime.js to <config-dir>/plugin/athelia-runtime.js. The local engine
(@opencode/cli 2.4.2) loads every .js file in <config-dir>/plugin/ automatically.
"""
import argparse, pathlib, shutil, sys

HERE = pathlib.Path(__file__).resolve().parent
PLUGIN = HERE / "plugin" / "athelia-runtime.js"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config-dir", required=True)
    ap.add_argument("--runtime-dir", default="")
    args = ap.parse_args()
    cfg = pathlib.Path(args.config_dir).expanduser().resolve()
    dst = cfg / "plugin" / "athelia-runtime.js"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(PLUGIN, dst)
    print(f"installed {dst}")
    if args.runtime_dir:
        rd = pathlib.Path(args.runtime_dir).expanduser().resolve()
        rd.mkdir(parents=True, exist_ok=True)
        print(f"runtime dir: {rd} (set ATHELIA_RUNTIME_DIR={rd})")
    else:
        print("runtime dir: $ATHELIA_RUNTIME_DIR or ~/.athelia/runtime")


if __name__ == "__main__":
    main()
