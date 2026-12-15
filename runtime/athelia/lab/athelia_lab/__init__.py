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
    # ATH-ELIA-IEF-01 context intelligence components (all experimental, opt-in, independently toggleable)
    "context_accounting": {
        "description": "Categorize and estimate context consumption (system, tool definitions, user requests, conversation, file content, search results, shell output, patches, verification evidence, generated summaries, other metadata) with estimated tokens clearly separated from provider-confirmed usage.",
        "default_params": {"tokenizer": "auto"},
        "extra_params": {},
    },
    "revision_file_cache": {
        "description": "Workspace-scoped revision-aware file knowledge cache with canonical paths, revision fingerprints, loaded ranges, explicit invalidation after writes/edits/external changes and verified no-stale cache references.",
        "default_params": {"min_chars": 120, "max_entries": 256, "max_cached_bytes": 4194304},
        "extra_params": {},
    },
    "tool_output_reduction": {
        "description": "Deterministic strategy-based reduction for terminal/test/search/listing/read/diff/repeated-log outputs preserving errors, commands, exit codes and locations, with explicit markers, local full evidence and the ief_evidence_get retrieval tool.",
        "default_params": {
            "max_chars": 1600, "max_lines": 60, "head_lines": 12, "tail_lines": 12, "min_chars": 200,
            "dedupe_repeated_lines": True, "evidence": True, "evidence_max_bytes": 2000000, "retrieval_tool": True,
        },
        "extra_params": {},
    },
    "context_deduplication": {
        "description": "Safe semantic deduplication of identical tool observations keyed by tool + canonical inputs + exact output; preserves user/policy text, verification evidence, failures and meaningful repeated observations.",
        "default_params": {"min_chars": 200, "preserve_verification": True, "preserve_failures": True},
        "extra_params": {},
    },
    "prefix_cache_optimization": {
        "description": "Stable-base/dynamic-tail system ordering, deterministic canonical serialization and byte-identical prefix retention measurement across successive requests; never reports provider cache hits without provider evidence.",
        "default_params": {"canonical_tools_order": False},
        "extra_params": {},
    },
    "structured_task_memory": {
        "description": "Compact revision-aware task-state representation (objective, constraints, files, observed facts, applied changes, remaining work, verification, unresolved failures, evidence, decisions) with observed facts distinct from model interpretations and survival across context compaction.",
        "default_params": {"max_chars": 1800, "include_model_interpretations": True},
        "extra_params": {},
    },
}
