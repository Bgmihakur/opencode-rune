"""Local Markdown/text reporting for synthetic subscription economics simulations."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import SIM_SCHEMA


def _money(x: Any, digits: int = 4) -> str:
    return "n/a" if x is None else f"${float(x):,.{digits}f}"


def _num(x: Any, digits: int = 2) -> str:
    return "n/a" if x is None else f"{float(x):,.{digits}f}"


def _pct(x: Any, digits: int = 1) -> str:
    return "n/a" if x is None else f"{float(x) * 100:.{digits}f}%"


def format_simulation_text(sim: dict[str, Any], *, max_rows: int = 12) -> str:
    lines = [
        f"Simulation {sim.get('schema_version')}  scenario={sim.get('scenario_version')}  classification={sim.get('data_classification')}",
        f"Pricing: {sim['pricing']['entry_id']} ({sim['pricing']['entry_status']}, verified={sim['pricing']['price_verified']}, version={sim['pricing']['registry_version']})",
        f"Allocations: {', '.join(str(int(a*100)) + '%' for a in sim['allocation_scenarios'])}  IEF savings %: {', '.join(str(int(s)) for s in sim['ief_savings_scenarios_pct'])}",
        "Base scenarios (supported tasks/month at IEF savings 0%):",
    ]
    zero = [r for r in sim["base_scenarios"] if r.get("ief_savings_pct") == 0 and r.get("workload_mix") == sim["workload_mixes"][0]["id"]]
    for r in zero[:max_rows]:
        sm = r.get("supported_metrics") or {}
        lines.append(
            f"  {r['plan']:<10} alloc={r['allocation_label']:<5} mix={r['workload_mix']:<20} "
            f"effective=${r['effective_inference_cost_usd_per_task']:.6f}/task  tasks/month={_num(sm.get('supported_task_volume_per_month'), 1)}  "
            f"tokens/month={_num(sm.get('supported_token_volume_per_month'), 0)}")
    feas = sim.get("aspirational_12b_feasibility") or []
    zero_feas = [r for r in feas if r.get("ief_savings_pct") == 0 and r.get("status") != "pricing_unavailable"]
    lines.append(f"12B aspirational feasibility (IEF 0%): {sum(1 for r in zero_feas if r.get('feasible_at_reference_prices'))}/{len(zero_feas)} combinations feasible at reference prices with required cache distribution.")
    for r in zero_feas[:max_rows]:
        lines.append(
            f"  alloc={r.get('allocation_label')} mix={r.get('workload_mix'):<20} status={r.get('status')} "
            f"required_eff_blended=${_num(r.get('required_effective_blended_price_usd_per_million_tokens'), 4)}/M "
            f"req_cache_hit={_pct(r.get('required_cache_hit_rate_of_input_tokens'))}")
    lines.append("All projections are SYNTHETIC assumptions; never assumed commercially achievable.")
    return "\n".join(lines)


def render_simulation_markdown(sim: dict[str, Any]) -> str:
    pricing = sim["pricing"]
    lines = [
        "# Athelia Subscription Economics Simulation (local)",
        "",
        f"Schema: `{sim['schema_version']}`  ·  scenario `{sim['scenario_version']}`  ·  data classification: **{sim['data_classification']}**",
        "",
        f"> {sim.get('description', '')}",
        "",
        "## Explicit assumptions and data classification",
        "",
    ]
    for a in sim.get("assumptions") or []:
        lines.append(f"- {a}")
    lines += [
        "",
        "### Pricing registry used",
        "",
        f"- Entry: `{pricing['entry_id']}`  ·  registry version `{pricing['registry_version']}`  ·  status **{pricing['entry_status']}** (verified={pricing['price_verified']})  ·  currency {pricing['currency']}",
    ]
    ver = pricing.get("verification") or {}
    if ver:
        lines.append(f"- Verification source: {ver.get('source')} ({ver.get('status')})")
    lines += [
        "",
        "## Plan revenue, budgets and supported volume (IEF savings 0%)",
        "",
        "Per-subscriber monthly economics. Effective inference cost per task = independently calculated cost for the workload mix on the reference price card (downside multiplier 1.0, IEF savings applied once as `(1 - savings_pct/100)`).",
        "",
        "| Plan | Alloc | Workload mix | Gross | Tax | Payment fee | Net revenue | Allocation budget | Target-margin-capped budget | Effective $/task | Supported tasks/month | Supported tokens/month | Zero-margin break-even tokens | Target-margin break-even tokens |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sim["base_scenarios"]:
        if r.get("ief_savings_pct") != 0 or r.get("status") != "ok":
            continue
        rb = r["revenue_and_budget"]
        sm = r["supported_metrics"]
        be = r["break_even"]
        lines.append(
            f"| {r['plan']} | {r['allocation_label']} | {r['workload_mix']} | {_money(rb['gross_monthly_price'], 2)} | {_money(rb['tax_amount'], 2)} | "
            f"{_money(rb['payment_fee'], 2)} | {_money(rb['net_revenue'], 2)} | {_money(rb['inference_allocation_budget'], 2)} | "
            f"{_money(rb['binding_inference_budget'], 2)} | {_money(r['effective_inference_cost_usd_per_task'], 6)} | "
            f"{_num(sm['supported_task_volume_per_month'], 1)} | {_num(sm['supported_token_volume_per_month'], 0)} | "
            f"{_num(be['zero_margin_break_even_tokens'], 0)} | {_num(be['target_margin_break_even_tokens'], 0)} |")
    lines += [
        "",
        "### Binding budget interpretation",
        "",
        "- `allocation budget` = net revenue × inference allocation (60% or 70% scenario, simulated separately, never blended).",
        "- `target-margin-capped budget` = max(0, net revenue − infrastructure overhead − reserve − target contribution margin).",
        "- Supported volume uses the smaller of the two budgets as the binding inference budget, so the target contribution margin is protected when the allocation share exceeds what the target margin allows.",
        "",
        "## IEF savings sweep (0%–80%, applied exactly once to effective inference cost)",
        "",
        "Savings modify only the effective cost per task (`base_cost × (1 − savings_pct/100)`); token counts are not reduced again, preventing double application. Supported volume scales with the effective cost; break-even volume is the consumption that exhausts the manufacturing budget.",
        "",
    ]
    for alloc in sim["allocation_scenarios"]:
        label = f"{int(round(float(alloc) * 100))}pct"
        for mix in sim["workload_mixes"]:
            rows = [r for r in sim["base_scenarios"] if r["allocation_label"] == label and r["workload_mix"] == mix["id"]]
            if not rows or any(r.get("status") != "ok" for r in rows):
                continue
            lines += [
                f"### Allocation {label} · workload mix `{mix['id']}`",
                "",
                "| Plan | Savings | Effective $/task | Supported tasks/month | Supported tokens/month | Zero-margin break-even tasks | Target-margin break-even tasks |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ]
            for r in sorted(rows, key=lambda x: (x["plan"], x["ief_savings_pct"])):
                sm = r["supported_metrics"]
                be = r["break_even"]
                lines.append(
                    f"| {r['plan']} | {int(r['ief_savings_pct'])}% | {_money(r['effective_inference_cost_usd_per_task'], 6)} | "
                    f"{_num(sm['supported_task_volume_per_month'], 1)} | {_num(sm['supported_token_volume_per_month'], 0)} | "
                    f"{_num(be['zero_margin_break_even_tasks'], 1)} | {_num(be['target_margin_break_even_tasks'], 1)} |")
            lines.append("")
    lines += [
        "## Downside scenarios (IEF savings 0%; reported separately)",
        "",
        "Downside cases modify cache hit tokens, token volume and/or effective inference cost once per named case; they are synthetic sensitivity tests, not forecasts.",
        "",
        "| Plan | Alloc | Workload mix | Downside | Cache hit multiplier | Token volume multiplier | Cost multiplier | Effective $/task | Supported tasks/month | Supported tokens/month |",
        "|---|---:|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sim.get("downside_scenarios") or []:
        if r.get("status") != "ok":
            continue
        d = r["downside"]
        sm = r["supported_metrics"]
        lines.append(
            f"| {r['plan']} | {r['allocation_label']} | {r['workload_mix']} | {d['downside_id']} | {d['cache_hit_multiplier']} | "
            f"{d['token_volume_multiplier']} | {d['inference_cost_multiplier']} | {_money(r['effective_inference_cost_usd_per_task'], 6)} | "
            f"{_num(sm['supported_task_volume_per_month'], 1)} | {_num(sm['supported_token_volume_per_month'], 0)} |")
    target = sim.get("aspirational_target") if isinstance(sim.get("aspirational_target"), dict) else None
    lines += [
        "",
        "## Aspirational 12B monthly token target — feasibility analysis",
        "",
        "The 12B-token monthly target is treated strictly as a feasibility question and is **never assumed achievable**. For each synthetic subscriber portfolio, allocation, workload mix and IEF savings level this section reports the required effective blended price per million total tokens, the required provider blended price before IEF savings, the reference provider blended price from the price card, and the required cache-hit share of input tokens (holding total input tokens fixed and shifting between fresh and cached).",
        "",
    ]
    if target:
        lines.append(f"- Target: **{target['monthly_tokens']:,}** tokens/month (aspirational scenario only)")
        lines.append(f"- Synthetic subscriber portfolio: " + ", ".join(f"{p['plan']}={p['subscribers']:,}" for p in target["subscriber_portfolio"]))
        if target.get("portfolio_note"):
            lines.append(f"- {target['portfolio_note']}")
        lines.append("")
    lines += [
        "| Alloc | Workload mix | IEF savings | Status | Required effective blended $/M | Required provider blended $/M (before savings) | Reference provider blended $/M at mix | Required cache hit rate (of input tokens) | Min reference $/M at 100% cache | Reference mix meets target? |",
        "|---|---|---:|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in sim.get("aspirational_12b_feasibility") or []:
        if r.get("status") == "pricing_unavailable":
            lines.append(f"| {r.get('allocation_label')} | {r.get('workload_mix')} | {int(r.get('ief_savings_pct', 0))}% | pricing_unavailable | n/a | n/a | n/a | n/a | n/a | n/a |")
            continue
        f_req = r.get("required_cache_hit_rate_of_input_tokens")
        lines.append(
            f"| {r['allocation_label']} | {r['workload_mix']} | {int(r['ief_savings_pct'])}% | {r['status']} | "
            f"{_num(r['required_effective_blended_price_usd_per_million_tokens'], 4)} | {_num(r['required_provider_blended_price_before_ief_savings_usd_per_million_tokens'], 4)} | "
            f"{_num(r['reference_provider_blended_price_usd_per_million_tokens_at_workload_mix'], 4)} | "
            f"{_pct(f_req) if isinstance(f_req, (int, float)) else 'infeasible/impossible'} | "
            f"{_num(r['minimum_reference_provider_price_at_100pct_cache_usd_per_million_tokens'], 4)} | "
            f"{'yes' if r.get('reference_workload_mix_meets_target') else 'no'} |")
    lines += [
        "",
        "Feasibility logic:",
        "",
        "- `required effective blended $/M = portfolio monthly binding inference budget / (12,000,000,000 / 1,000,000)`.",
        "- `required provider blended $/M = required effective blended $/M / (1 − IEF savings_pct/100)` when savings are applied once to provider inference cost.",
        "- The required cache hit rate solves `provider_cost_per_task(cache_hit_rate) = required_provider_blended_price × tokens_per_task / 1,000,000` while holding total input tokens fixed. A result outside [0, 1] or a price below the 100%-cache cost at reference prices is reported as not feasible under reference pricing — never silently assumed achievable.",
        "- A status of `feasible_at_reference_prices_with_required_cache_distribution` means the reference price card can meet the target only if cache hit share is raised above the synthetic reference mix; it is not evidence that such cache behavior is achievable in production.",
        "",
        "## Limitations",
        "",
    ]
    for lim in sim.get("limitations") or []:
        lines.append(f"- {lim}")
    lines += [
        "",
        "See `runtime/athelia/lab/economics/FORMULAS.md` for complete formulas and definitions.",
        "",
    ]
    return "\n".join(lines)


def write_simulation_exports(sim: dict[str, Any], *, out_json: str | Path | None = None, out_md: str | Path | None = None) -> dict[str, str]:
    written: dict[str, str] = {}
    if out_json:
        p = Path(out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(sim, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written["json"] = str(p)
    if out_md:
        p = Path(out_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render_simulation_markdown(sim), encoding="utf-8")
        written["markdown"] = str(p)
    return written
