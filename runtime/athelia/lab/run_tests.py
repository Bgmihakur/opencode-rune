#!/usr/bin/env python3
"""Run the Athelia laboratory test suite (unit + offline engine integration).

Examples:
    python runtime/athelia/lab/run_tests.py                 # everything (offline loopback only)
    python runtime/athelia/lab/run_tests.py --unit-only     # fast, no engine processes
    python runtime/athelia/lab/run_tests.py --skip-integration
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import unittest
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
TESTS_DIR = LAB_DIR / "tests"


def main() -> int:
    ap = argparse.ArgumentParser(description="Athelia laboratory test runner")
    ap.add_argument("--unit-only", action="store_true", help="run only fast unit tests")
    ap.add_argument("--integration-only", action="store_true", help="run only offline engine integration tests")
    ap.add_argument("--skip-integration", action="store_true", help="skip engine integration tests")
    args = ap.parse_args()
    if args.unit_only or args.skip_integration:
        os.environ["ATHELIA_LAB_SKIP_INTEGRATION"] = "1"
    if args.unit_only:
        modules = ["test_lab_unit", "test_lab_benchmark", "test_lab_economics", "test_lab_ief", "test_lab_overnight", "test_lab_phase2"]
    elif args.integration_only:
        modules = ["test_lab_integration", "test_lab_benchmark", "test_lab_ief", "test_lab_overnight", "test_lab_phase2"]
    else:
        modules = ["test_lab_unit", "test_lab_integration", "test_lab_benchmark", "test_lab_economics", "test_lab_ief", "test_lab_overnight", "test_lab_phase2"]
    sys.path.insert(0, str(LAB_DIR))
    sys.path.insert(0, str(TESTS_DIR))
    t0 = time.time()
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite()
    for m in modules:
        suite.addTests(loader.loadTestsFromName(m))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    elapsed = time.time() - t0
    ran = result.testsRun
    failed = len(result.failures) + len(result.errors)
    skipped = len(result.skipped)
    print(f"\nLAB TESTS SUMMARY: ran={ran} passed={ran - failed - skipped} failed={failed} skipped={skipped} elapsed_s={int(elapsed)}")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
