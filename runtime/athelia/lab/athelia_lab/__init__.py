"""Athelia Intelligence Experimentation Laboratory (ATH-ELIA-LAB-01).

Offline-first, stdlib-only experiment laboratory integrated with the existing OpenCode/Rune
execution infrastructure and the Athelia runtime plugin. Live providers are intentionally
disabled in this build; all experiments run against a deterministic loopback scripted mock.
"""
from __future__ import annotations

from pathlib import Path

LAB_VERSION = "0.1.0"
RESULT_FORMAT = "athelia.lab.result.v1"

EXPERIMENT_SCHEMA = "athelia.lab.experiment.v1"
SUITE_SCHEMA = "athelia.lab.suite.v1"
RUN_SCHEMA = "athelia.lab.run.v1"
TRIAL_SCHEMA = "athelia.lab.trial.v1"
SUMMARY_SCHEMA = "athelia.lab.summary.v1"
COMPARISON_SCHEMA = "athelia.lab.comparison.v1"

LAB_ROOT = Path(__file__).resolve().parent.parent
SUITES_DIR = LAB_ROOT / "suites"
EXPERIMENTS_DIR = LAB_ROOT / "experiments"
FIXTURES_DIR = LAB_ROOT / "fixtures"
IEF_PLUGIN = LAB_ROOT / "ief" / "athelia-ief.js"
RUNTIME_PLUGIN = LAB_ROOT.parent / "plugin" / "athelia-runtime.js"
SCRIPTED_MOCK = LAB_ROOT.parent / "verify" / "scripted_mock.py"

# Experimental IEF component registry. Components are implemented in ief/athelia-ief.js as real
# OpenCode plugin-hook transformations, installed only in isolated experiment trial configs.
IEF_COMPONENTS = {
    "tool_output_compaction": {
        "description": "Cap large tool outputs head/tail with an explicit omission marker before the next model request.",
        "default_params": {"max_chars": 1200},
        "extra_params": {},
    },
    "observation_dedup": {
        "description": "Replace a repeated identical tool output in the same session with a compact reference to the earlier result.",
        "default_params": {"min_chars": 400},
        "extra_params": {},
    },
    "adaptive_effort": {
        "description": "Select reasoning effort per model request (initial vs escalated on tool failure or after N steps).",
        "default_params": {"initial": "low", "escalated": "high", "escalate_after_steps": 1, "on_failure": True},
        "extra_params": {},
    },
    "failure_hint": {
        "description": "Inject a concise system reminder after a failed tool call describing the failed tool and error excerpt.",
        "default_params": {},
        "extra_params": {},
    },
}
