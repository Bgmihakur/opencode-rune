#!/usr/bin/env python3
"""Convenience entry point for the Athelia laboratory CLI.

Usage:
    python runtime/athelia/lab/lab.py --help
    python -m athelia_lab --help     (with runtime/athelia/lab on PYTHONPATH)
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from athelia_lab.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
