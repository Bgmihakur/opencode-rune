#!/usr/bin/env python3
"""Planning calculator for the first genuine (live provider) Athelia IEF experiment.

This script NEVER executes inference or contacts a provider. Pricing and token assumptions in the
default file are explicit synthetic planning placeholders, not provider quotes. Replace them with
provider-verified figures from the qualification stage before requesting founder approval.

Usage:
    python runtime/athelia/lab/plan_genuine_experiment.py --out-json plan.json --out-md plan.md
    python runtime/athelia/lab/plan_genuine_experiment.py --assumptions custom.json --out-json ...
"""
from __future__ import annotations

import argparse
import copy
import json
import math
from pathlib import Path
from typing import Any

SCHEMA = "athelia.genuine-experiment-plan.v1"

DEFAULT_ASSUMPTIONS: dict[str, Any] = {
    "plan_version": "1.0-planning-only",
    "candidate": {
        "name": "DeepSeek V4.1 Flash 1214",
        "status": "unverified_candidate_only",
        "note": "Candidate suggested for qualification only. Availability, model identifier, capabilities, price and data policy were NOT confirmed in the offline campaign (no external communication or live call was made).",
    },
    "pricing_scenarios_usd_per_million_tokens": {
        "low_placeholder": {"input": 0.10, "cached_input": 0.02, "output": 0.30, "status": "synthetic_placeholder_not_a_quote"},
        "medium_placeholder": {"input": 0.50, "cached_input": 0.10, "output": 1.50, "status": "synthetic_placeholder_not_a_quote"},
        "high_placeholder": {"input": 1.50, "cached_input": 0.30, "output": 4.50, "status": "synthetic_placeholder_not_a_quote"},
    },
    "workload_profiles_tokens_per_task_attempt": {
        "light": {"input_tokens": 20000, "output_tokens": 1000},
        "medium": {"input_tokens": 80000, "output_tokens": 3000},
        "heavy": {"input_tokens": 200000, "output_tokens": 10000},
    },
    "assumed_cached_input_fraction": 0.0,
    "assumed_ief_input_savings_fraction": 0.0,
    "budget_ceilings_usd": [1, 3, 5, 10],
    "qualification_reserve_usd": 0.25,
    "savings_sensitivity_fractions": [0.0, 0.25, 0.50],
    "cost_basis": "One task attempt = one full multi-turn baseline trajectory; output tokens include visible+reasoning if provider bills them. Plans assume zero cache-hit discount and zero IEF savings for affordability unless sensitivity table is consulted.",
    "plans": {
        "1": {
            "name": "Qualification + smoke pilot (descriptive)",
            "arms": ["baseline_opencode", "combined_ief_context"],
            "profile": "smoke", "task_count": 6, "repetitions": 1,
            "design": "Phase 0 qualification canary cap $0.25 (stop if it fails). Then 6 smoke tasks x 2 arms x 1 rep = 12 task runs. Purpose: prove live plumbing, token/cost telemetry, freeze qualification record; no statistical claim.",
        },
        "3": {
            "name": "Qualification + smoke component screen",
            "arms": ["baseline_opencode", "context_accounting", "revision_file_cache", "tool_output_reduction", "context_deduplication", "prefix_cache_optimization", "structured_task_memory", "combined_ief_context"],
            "profile": "smoke", "task_count": 6, "repetitions": 1,
            "design": "Phase 0 qualification canary cap $0.25. Then 6 smoke tasks x 8 arms x 1 rep = 48 task runs. Purpose: single-arm screen on the same frozen tasks; exploratory only.",
        },
        "5": {
            "name": "Qualification + smoke screen + standard paired main",
            "arms": ["baseline_opencode", "combined_ief_context"],
            "profile": "standard", "task_count": 18, "repetitions": 2,
            "extra": {"arms": ["context_only", "legacy_execution_hooks_only"], "profile": "smoke", "task_count": 6, "repetitions": 1},
            "design": "Phase 0 qualification canary cap $0.25. Standard 18 tasks x 2 arms x 2 reps = 72 runs (paired baseline vs combined context IEF) plus smoke 6 tasks x 2 arms (context-only, legacy execution hooks) x 1 rep = 12 runs. Total 84 task runs.",
        },
        "10": {
            "name": "Qualification + smoke component screen + standard main with contingency",
            "arms": ["baseline_opencode", "context_only", "legacy_execution_hooks_only", "combined_implemented_ief"],
            "profile": "standard", "task_count": 18, "repetitions": 2,
            "extra": {"arms": ["context_accounting", "revision_file_cache", "tool_output_reduction", "context_deduplication", "prefix_cache_optimization", "structured_task_memory", "combined_ief_context", "combined_implemented_ief"], "profile": "smoke", "task_count": 6, "repetitions": 1},
            "design": "Phase 0 qualification canary cap $0.25. Standard 18 tasks x 4 arms x 2 reps = 144 runs plus smoke 6 tasks x 8 component/combined arms x 1 rep = 48 runs; total 192 task runs with ~12% planned contingency.",
        },
    },
    "stop_conditions": [
        "No paid call until explicit founder approval and a completed provider qualification record (model ID/revision, price, limits, tool/reasoning support, data policy, rate limits).",
        "Hard stop at the approved budget ceiling; the separately authorized live runner must enforce per-task runtime budgets and refuse further paid tasks when projected/observed spend reaches the ceiling (not yet implemented/authorized).",
        "Stop before benchmark if qualification canary fails, returns ambiguous model identity, lacks tool-calling/usage fields, or exposes credentials/policy mismatch.",
        "Pause if provider spend telemetry cannot be reconciled with independent pricing arithmetic, or if provider-reported and local cost differ beyond configured tolerance.",
        "Pause on unexpected token/latency outliers (e.g. >3x planned per-task ceiling), repeated provider failures/retries exhausted, rate-limit storm, or incomplete usage.",
        "Pause if any credential appears in logs/artifacts, if protected checks are modified, or if privacy/data-handling terms do not match the qualification record.",
    ],
    "privacy_controls": [
        "No credentials in repository, experiment JSON, logs or artifacts; API keys supplied only via host environment variable and OpenCode {env:VAR} substitution.",
        "Send only the frozen benchmark task prompt/fixture files required for that task; no unrelated user repositories, personal data, or cross-task history.",
        "Fresh isolated workspace/session per trial; loopback-athelia-runtime checks before dispatch; no prompt text or raw model output persisted when retention.store_prompt_text=false (default).",
        "Sanitize provider/request metadata and redact secret patterns before persisting artifacts; keep token counts, hashes, sizes, check outcomes and timing.",
        "Confirm provider data retention/training policy during qualification; if policy is unacceptable, do not run the paid experiment.",
    ],
    "statistical_limitations": [
        "The 30-task benchmark is a deterministic internal fixture set, not a random sample; 6/18/30 tasks provide descriptive comparison only.",
        "Small paired binary outcomes produce wide Wilson intervals; report counts and paired differences, avoid claims of statistical significance or general model quality.",
        "One candidate model/provider at a single revision/date does not generalize to other models, providers, tasks or time.",
        "Offline scripted-mock measurements are not evidence of real inference savings or quality; only the future authorized live experiment can measure real usage, cache behavior and cost.",
        "The 30-50% aspirational savings target is not assumed; report measured per-task savings with uncertainty and never backfill missing usage.",
    ],
}


def cost_per_task(profile: dict[str, Any], price: dict[str, Any], *, savings_fraction: float = 0.0,
                  cached_fraction: float = 0.0) -> dict[str, Any]:
    if not (0.0 <= savings_fraction <= 1.0) or not (0.0 <= cached_fraction <= 1.0):
        raise ValueError("fractions must be in [0, 1]")
    inp = float(profile["input_tokens"]) * (1.0 - savings_fraction)
    out = float(profile["output_tokens"])
    cached = inp * cached_fraction
    fresh = inp - cached
    fresh_cost = fresh / 1e6 * float(price["input"])
    cached_cost = cached / 1e6 * float(price["cached_input"])
    out_cost = out / 1e6 * float(price["output"])
    total = fresh_cost + cached_cost + out_cost
    return {
        "input_tokens_after_savings": round(inp, 2), "output_tokens": out,
        "fresh_input_tokens": round(fresh, 2), "cached_input_tokens": round(cached, 2),
        "fresh_input_cost_usd": round(fresh_cost, 8), "cached_input_cost_usd": round(cached_cost, 8),
        "output_cost_usd": round(out_cost, 8), "total_cost_usd": round(total, 8),
    }


def affordable_tasks(budget: float, reserve: float, per_task: float) -> int:
    if per_task <= 0:
        return 0
    return max(0, int(math.floor((float(budget) - float(reserve)) / per_task)))


def plan_cost(plan: dict[str, Any], assumptions: dict[str, Any], price_name: str = "medium_placeholder",
              profile_name: str | None = None, savings_fraction: float = 0.0) -> dict[str, Any]:
    pricing = assumptions["pricing_scenarios_usd_per_million_tokens"][price_name]
    profiles = assumptions["workload_profiles_tokens_per_task_attempt"]
    cached = float(assumptions.get("assumed_cached_input_fraction", 0.0))
    token_profile_name = profile_name or plan.get("token_profile") or "medium"
    main_prof = profiles[token_profile_name]
    main_runs = len(plan["arms"]) * int(plan["task_count"]) * int(plan["repetitions"])
    main_cpt = cost_per_task(main_prof, pricing, savings_fraction=savings_fraction, cached_fraction=cached)["total_cost_usd"]
    extra = plan.get("extra")
    extra_runs = 0
    extra_cpt = 0.0
    if extra:
        extra_prof = profiles[extra.get("token_profile") or token_profile_name]
        extra_runs = len(extra["arms"]) * int(extra["task_count"]) * int(extra["repetitions"])
        extra_cpt = cost_per_task(extra_prof, pricing, savings_fraction=savings_fraction, cached_fraction=cached)["total_cost_usd"]
    bench_cost = main_runs * main_cpt + extra_runs * extra_cpt
    reserve = float(assumptions["qualification_reserve_usd"])
    return {
        "price_scenario": price_name, "benchmark_profile": plan.get("profile"), "token_profile": token_profile_name,
        "main_runs": main_runs, "extra_runs": extra_runs, "total_task_runs": main_runs + extra_runs,
        "main_cost_per_task_usd": main_cpt, "extra_cost_per_task_usd": extra_cpt if extra else None,
        "benchmark_cost_usd": round(bench_cost, 6), "qualification_reserve_usd": reserve,
        "total_planned_usd": round(bench_cost + reserve, 6),
    }


def build_plan(assumptions: dict[str, Any]) -> dict[str, Any]:
    prices = assumptions["pricing_scenarios_usd_per_million_tokens"]
    profiles = assumptions["workload_profiles_tokens_per_task_attempt"]
    ceilings = [float(b) for b in assumptions["budget_ceilings_usd"]]
    reserve = float(assumptions["qualification_reserve_usd"])
    savings_sens = [float(x) for x in assumptions.get("savings_sensitivity_fractions", [0.0, 0.25, 0.50])]
    # Cost matrix and affordability table under medium placeholder price.
    matrix = []
    for pname, price in prices.items():
        row = {"price_scenario": pname, "status": price.get("status"), "rates": dict(price), "profiles": {}}
        for prof_name, profile in profiles.items():
            row["profiles"][prof_name] = {
                "cost_per_task_usd": cost_per_task(profile, price, cached_fraction=0.0)["total_cost_usd"],
                "affordable_tasks_by_budget_usd": {
                    str(int(b) if float(b).is_integer() else b): affordable_tasks(b, reserve, cost_per_task(profile, price)["total_cost_usd"])
                    for b in ceilings
                },
            }
        matrix.append(row)
    plans = []
    for b in ceilings:
        key = str(int(b))
        template = (assumptions.get("plans") or {}).get(key)
        entry: dict[str, Any] = {"budget_ceiling_usd": b}
        if not template:
            entry["status"] = "no_plan_defined"
            plans.append(entry)
            continue
        calc = plan_cost(template, assumptions, price_name="medium_placeholder", profile_name="medium",
                         savings_fraction=float(assumptions.get("assumed_ief_input_savings_fraction", 0.0)))
        calc["remaining_usd"] = round(b - calc["total_planned_usd"], 6)
        calc["fits_budget_under_medium_placeholder"] = calc["total_planned_usd"] <= b
        entry.update({
            "status": "planning_only_not_authorized",
            "name": template["name"], "design": template["design"],
            "arms": template["arms"], "profile": template["profile"],
            "task_count": template["task_count"], "repetitions": template["repetitions"],
            "extra": template.get("extra"), "cost_calculation": calc,
        })
        plans.append(entry)
    # Savings sensitivity under medium price/profile/base reserve for each budget.
    medium_cost = cost_per_task(profiles["medium"], prices["medium_placeholder"], cached_fraction=float(assumptions.get("assumed_cached_input_fraction", 0.0)))
    sensitivity = {}
    for s in savings_sens:
        c = cost_per_task(profiles["medium"], prices["medium_placeholder"], savings_fraction=s, cached_fraction=float(assumptions.get("assumed_cached_input_fraction", 0.0)))["total_cost_usd"]
        sensitivity[f"{int(round(s * 100))}pct_ief_savings"] = {
            "cost_per_medium_task_usd": c,
            "affordable_tasks_by_budget_usd": {str(int(b)): affordable_tasks(b, reserve, c) for b in ceilings},
            "note": "Savings fraction is an explicit what-if sensitivity only; no savings level is assumed established.",
        }
    return {
        "schema_version": SCHEMA,
        "data_classification": "planning_only_no_live_execution",
        "live_execution_authorized": False,
        "spend_usd": 0.0,
        "assumptions": assumptions,
        "affordability_matrix": matrix,
        "plans_by_budget": plans,
        "savings_sensitivity_medium": sensitivity,
        "notes": [
            "Every pricing rate and token-per-task value is a configurable synthetic planning placeholder unless replaced by qualification evidence.",
            "No paid or genuine model call was executed to produce this plan; spend is $0.",
            "Plan costs exclude unexpected retries/failures beyond the task-attempt model; stop conditions and contingency are required.",
        ],
    }


def render_markdown(plan: dict[str, Any]) -> str:
    a = plan["assumptions"]
    lines = [
        "# First genuine model experiment plan (ready for future approval; NOT executed)",
        "",
        "**Status:** planning only — no live inference, provider contact, account creation or spend occurred (`$0`).",
        "",
        f"**Initial candidate:** {a['candidate']['name']} — `{a['candidate']['status']}`.",
        f"> {a['candidate']['note']}",
        "",
        "## Pricing and token assumptions (synthetic placeholders, NOT quotes)",
        "",
        "| Price scenario | Input $/M | Cached input $/M | Output $/M | Status |",
        "|---|---:|---:|---:|---|",
    ]
    for name, p in a["pricing_scenarios_usd_per_million_tokens"].items():
        lines.append(f"| {name} | {p['input']:.2f} | {p['cached_input']:.2f} | {p['output']:.2f} | {p.get('status', 'placeholder')} |")
    lines += [
        "",
        "| Workload profile | Input tokens/task attempt | Output tokens/task attempt |",
        "|---|---:|---:|",
    ]
    for name, p in a["workload_profiles_tokens_per_task_attempt"].items():
        lines.append(f"| {name} | {p['input_tokens']:,} | {p['output_tokens']:,} |")
    lines += [
        "",
        f"Assumed cached input fraction: `{a.get('assumed_cached_input_fraction', 0.0)}`; assumed established IEF savings for base affordability: `{a.get('assumed_ief_input_savings_fraction', 0.0)}`; qualification canary reserve: `${a.get('qualification_reserve_usd', 0.25):.2f}`. {a.get('cost_basis')}",
        "",
        "**Formula:** `cost_per_task = fresh_input_tokens/1e6 * input_rate + cached_input_tokens/1e6 * cached_input_rate + output_tokens/1e6 * output_rate`; `affordable_task_attempts = floor((budget_ceiling - qualification_reserve) / cost_per_task)`.",
        "",
        "## Affordability matrix (task attempts; synthetic planning rates)",
        "",
        "| Price scenario | Profile | Cost/task | $1 | $3 | $5 | $10 |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for row in plan["affordability_matrix"]:
        for pname, pdata in row["profiles"].items():
            at = pdata["affordable_tasks_by_budget_usd"]
            lines.append(f"| {row['price_scenario']} | {pname} | ${pdata['cost_per_task_usd']:.4f} | {at.get('1')} | {at.get('3')} | {at.get('5')} | {at.get('10')} |")
    lines += [
        "",
        "## Proposed experiment plans by budget ceiling",
        "",
    ]
    for p in plan["plans_by_budget"]:
        c = p.get("cost_calculation") or {}
        lines += [
            f"### ${p['budget_ceiling_usd']:.0f} — {p.get('name', 'n/a')}",
            "",
            f"- **Design:** {p.get('design', 'n/a')}",
            f"- **Arms:** {', '.join(p.get('arms') or [])}",
            f"- **Main:** profile `{p.get('profile')}`, {p.get('task_count')} tasks × {len(p.get('arms') or [])} arms × {p.get('repetitions')} rep(s)",
        ]
        if p.get("extra"):
            ex = p["extra"]
            lines.append(f"- **Extra:** profile `{ex['profile']}`, {ex['task_count']} tasks × {len(ex['arms'])} arms × {ex['repetitions']} rep(s): {', '.join(ex['arms'])}")
        lines += [
            f"- **Cost under `medium_placeholder` / medium workload:** {c.get('main_runs')} + {c.get('extra_runs')} = {c.get('total_task_runs')} task runs; benchmark `${c.get('benchmark_cost_usd')}` + canary reserve `${c.get('qualification_reserve_usd')}` = **${c.get('total_planned_usd')}**; remaining **${c.get('remaining_usd')}**; fits budget: **{c.get('fits_budget_under_medium_placeholder')}**.",
            "",
        ]
    if "medium" in a["workload_profiles_tokens_per_task_attempt"]:
        lines += [
            "## Savings sensitivity (what-if only; not a claim)",
            "",
            "| Assumed IEF input-token saving | Cost/medium task | $1 affordable | $3 affordable | $5 affordable | $10 affordable |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for k, v in plan["savings_sensitivity_medium"].items():
            at = v["affordable_tasks_by_budget_usd"]
            lines.append(f"| {k.replace('_', ' ')} | ${v['cost_per_medium_task_usd']:.4f} | {at.get('1')} | {at.get('3')} | {at.get('5')} | {at.get('10')} |")
        lines.append("")
    lines += [
        "## Required experiment controls",
        "",
        "### 1. Provider qualification (before any paid benchmark call)",
        "- Founder authorization names provider, budget ceiling and payment/account owner; credential supplied only through host environment variable.",
        "- Confirm documented exact model identifier/revision, endpoint, context/output limits, tool-calling/streaming behavior, reasoning parameter/billing semantics, cached-token reporting, rate limits, retention/training policy and tariff effective date; record in a signed/dated qualification JSON.",
        "- Paid canary under the qualification reserve cap (<= $0.25): one small text completion, one tool-call/streaming request, one usage-field/reasoning check; verify model identity, usage counters, cost arithmetic, timeout/retry behavior and zero credential leakage. Stop if any check fails.",
        "",
        "### 2. Frozen benchmark and controls",
        "- Benchmark: `athelia-internal-swe-bench@1.0.0`; manifest/fixture/check hashes frozen and verified before/after every run; `smoke` for pilot/screen, `standard` for main; `extended` only if separately funded.",
        "- Same task prompt, fixture revision, timeout, model/reasoning settings and max limits across arms; fresh workspace/session per trial; independent hidden acceptance+regression checks + runtime verification where enabled.",
        "- Baseline: existing OpenCode harness (`opencode`, IEF disabled) with no Athelia plugins. Compare against Athelia runtime IEF disabled and IEF arms using identical fixtures.",
        "- Individual IEF arms: IEF-01 components one at a time; legacy execution hooks explicitly labelled legacy (IEF-02 is absent and must not be represented as tested). Combined IEF: six IEF-01 components, and all implemented components separately labelled.",
        "",
        "### 3. Evaluation criteria",
        "- Primary: independently verified success (hidden acceptance + regression + runtime verification if enabled) per task; paired per-task outcome differences with counts.",
        "- Secondary: real provider usage tokens (fresh/cached input, output, reasoning), independently reconciled cost, wall-clock latency/TTFT/throughput, tool operations, retry/failure/recovery rates, budget accounting.",
        "- IEF diagnostics: offline-labelled measurement replaced by real request/usage telemetry where available; context size from telemetry, tool-result availability/evidence retrieval, task-memory compaction survival, cache invalidation; provider cache hits only if provider explicitly reports them.",
        "- No claim of real savings/quality until verified live usage and outcomes pass analysis; no 30-50% target assumed.",
        "",
        "### 4. Required telemetry (local, sanitized)",
        "- Per physical request attempt: experiment/trial/task IDs, provider/model/revision, status, latency/TTFT, finish reason, retry count, provider-reported token usage (fresh/cached/cache-write/output/reasoning), independent cost, request body/context size + hash (content-free), error classification.",
        "- Per tool op: tool, args hash, status, exit code, duration, output bytes/chars/hash, files accessed/changed, permission decisions, evidence ref; per task: classification, acceptance/check outcomes, workspace tree digest, verification state, usage ledger totals, IEF event summary.",
        "- Qualification record, pricing snapshot, experiment config fingerprints, raw run manifests and stop/pause events. Raw prompt/model text not stored by default (`store_prompt_text=false`).",
        "",
        "### 5. Repetitions and statistical limits",
        "- Repetitions are stated per plan (1 for exploratory smoke screen; 2 for $5/$10 main paired runs; increase only with more budget).",
        "- Small deterministic fixtures and few repetitions => descriptive statistics only; report Wilson 95% intervals for rates, paired outcome tables, exact paired tests where appropriate as exploratory, never broad model/provider quality claims.",
        "- Note provider nondeterminism/model revision drift; pin model revision/date and rerun qualification if provider changes.",
        "",
        "### 6. Privacy and credential controls",
    ]
    for x in a.get("privacy_controls", []):
        lines.append(f"- {x}")
    lines += ["", "### 7. Stop conditions (hard gates)"]
    for x in a.get("stop_conditions", []):
        lines.append(f"- {x}")
    lines += [
        "",
        "### 8. Planning limitations",
    ]
    for x in a.get("statistical_limitations", []):
        lines.append(f"- {x}")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate genuine-model experiment budget plan (no inference)")
    ap.add_argument("--assumptions", help="optional JSON file overriding default assumptions")
    ap.add_argument("--out-json")
    ap.add_argument("--out-md")
    args = ap.parse_args()
    assumptions = copy.deepcopy(DEFAULT_ASSUMPTIONS)
    if args.assumptions:
        custom = json.loads(Path(args.assumptions).read_text(encoding="utf-8"))
        if not isinstance(custom, dict):
            raise SystemExit("assumptions file must be a JSON object")
        # Shallow merge top-level groups is enough for configurable planning overrides; nested user
        # configs can replace any top-level group.
        assumptions.update(custom)
    plan = build_plan(assumptions)
    if args.out_json:
        p = Path(args.out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    if args.out_md:
        p = Path(args.out_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render_markdown(plan), encoding="utf-8", newline="\n")
    if not args.out_json and not args.out_md:
        print(render_markdown(plan))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
