"""Configurable subscription economics simulator (ATH-ELIA-ECON-01).

All bundled inputs are SYNTHETIC ASSUMPTIONS / PROJECTIONS (plans, subscriber portfolio, workload
mixes, provider pricing fixture). Outputs are projections, never measured live economics, and the
12B-token aspirational target is treated strictly as a feasibility question (never assumed
achievable).
"""
from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from .pricing import (
    PricingError,
    PricingRegistry,
    _d,
    _is_int,
    _is_num,
    _parse_ts,
    load_registry_for_scenario,
    normalize_token_usage,
)

SUBSCRIPTION_SCHEMA = "athelia.econ.subscription_scenarios.v1"
SIMULATION_SCHEMA = "athelia.econ.simulation.v1"
REQUIRED_PLANS = ["Student", "Pro", "Developer", "Max"]


class SimulatorError(ValueError):
    pass


def _req(cond: bool, msg: str) -> None:
    if not cond:
        raise SimulatorError(msg)


def _check_keys(d: Any, allowed: set[str], where: str, required: set[str] | None = None) -> None:
    if not isinstance(d, dict):
        raise SimulatorError(f"{where} must be an object")
    extra = sorted(set(d) - allowed)
    _req(not extra, f"{where}: unknown field(s) {extra}")
    if required:
        missing = sorted(required - set(d))
        _req(not missing, f"{where}: missing field(s) {missing}")


def _f(x: Decimal | float | int) -> float:
    return float(x)


def _round_tokens(x: float) -> int:
    return int(Decimal(str(x)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _validate_scenario_doc(doc: Any, source_path: Path | None = None) -> dict[str, Any]:
    _check_keys(doc, {
        "schema_version", "scenario_version", "description", "currency", "pricing_registry", "pricing_entry_id",
        "allocation_scenarios", "ief_savings_scenarios_pct", "plans", "workload_mixes", "downside_cases",
        "aspirational_target", "billing_assumptions", "_source_path",
    }, "scenario", {"schema_version", "scenario_version", "currency", "plans", "workload_mixes", "allocation_scenarios", "ief_savings_scenarios_pct", "aspirational_target"})
    _req(doc["schema_version"] == SUBSCRIPTION_SCHEMA, f"scenario schema_version must be {SUBSCRIPTION_SCHEMA!r}")
    _req(isinstance(doc["scenario_version"], str) and doc["scenario_version"].strip() != "", "scenario_version required")
    _req(isinstance(doc["currency"], str) and doc["currency"].strip() != "", "scenario currency required")
    allocs = doc["allocation_scenarios"]
    _req(isinstance(allocs, list) and len(allocs) > 0 and all(_is_num(a) and 0 < float(a) <= 1 for a in allocs), "allocation_scenarios must be fractions in (0,1]")
    _req(len(set(float(a) for a in allocs)) == len(allocs), "allocation_scenarios must be unique")
    savings = doc["ief_savings_scenarios_pct"]
    _req(isinstance(savings, list) and len(savings) > 0 and all(_is_num(s) and 0 <= float(s) <= 100 for s in savings), "ief_savings_scenarios_pct must be percentages in [0,100]")
    _req(len(set(float(s) for s in savings)) == len(savings), "ief_savings_scenarios_pct must be unique")
    plans = doc["plans"]
    _req(isinstance(plans, list) and len(plans) > 0, "plans must be non-empty")
    names = []
    for i, pl in enumerate(plans):
        _check_keys(pl, {
            "name", "monthly_price", "currency", "tax_rate", "payment_fee_rate", "payment_fee_fixed",
            "inference_allocation", "infrastructure_overhead_monthly", "reserve_rate", "target_contribution_margin_rate",
        }, f"plans[{i}]", {"name", "monthly_price", "currency", "tax_rate", "payment_fee_rate", "payment_fee_fixed", "inference_allocation", "infrastructure_overhead_monthly", "reserve_rate", "target_contribution_margin_rate"})
        _req(isinstance(pl["name"], str) and pl["name"].strip() != "", f"plans[{i}].name required")
        for k in ("monthly_price", "tax_rate", "payment_fee_rate", "payment_fee_fixed", "inference_allocation", "infrastructure_overhead_monthly", "reserve_rate", "target_contribution_margin_rate"):
            _req(_is_num(pl[k]) and float(pl[k]) >= 0.0, f"plans[{i}].{k} must be a non-negative number")
        _req(pl["monthly_price"] > 0, f"plans[{i}].monthly_price must be > 0")
        for k in ("tax_rate", "payment_fee_rate", "reserve_rate", "target_contribution_margin_rate"):
            _req(0 <= float(pl[k]) <= 1, f"plans[{i}].{k} must be a fraction in [0,1]")
        _req(0 < float(pl["inference_allocation"]) <= 1, f"plans[{i}].inference_allocation must be in (0,1]")
        _req(pl["currency"] == doc["currency"], f"plans[{i}].currency must match scenario currency {doc['currency']!r}")
        _req(pl["name"] not in names, f"duplicate plan name {pl['name']!r}")
        names.append(pl["name"])
    for req_plan in REQUIRED_PLANS:
        _req(req_plan in names, f"scenario must define required plan {req_plan!r} (or add it); found {names}")
    mixes = doc["workload_mixes"]
    _req(isinstance(mixes, list) and len(mixes) > 0, "workload_mixes must be non-empty")
    mix_ids = []
    for i, mix in enumerate(mixes):
        _check_keys(mix, {"id", "description", "fresh_input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens", "requests_per_task"},
                    f"workload_mixes[{i}]", {"id", "fresh_input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens", "requests_per_task"})
        _req(isinstance(mix["id"], str) and mix["id"] not in mix_ids, f"workload_mixes[{i}].id invalid/duplicate")
        for k in ("fresh_input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens"):
            _req(_is_num(mix[k]) and mix[k] >= 0, f"workload_mixes[{i}].{k} must be non-negative")
        _req(_is_int(mix["requests_per_task"]) and mix["requests_per_task"] >= 1, f"workload_mixes[{i}].requests_per_task must be positive integer")
        mix_ids.append(mix["id"])
    downs = doc.get("downside_cases") or []
    _req(isinstance(downs, list), "downside_cases must be a list")
    down_ids = []
    for i, dcase in enumerate(downs):
        _check_keys(dcase, {"id", "description", "cache_hit_multiplier", "token_volume_multiplier", "inference_cost_multiplier"},
                    f"downside_cases[{i}]", {"id"})
        _req(isinstance(dcase["id"], str) and dcase["id"] not in down_ids, f"downside_cases[{i}].id invalid/duplicate")
        for k in ("cache_hit_multiplier", "token_volume_multiplier", "inference_cost_multiplier"):
            if k in dcase:
                _req(_is_num(dcase[k]) and dcase[k] >= 0, f"downside_cases[{i}].{k} must be non-negative")
        down_ids.append(dcase["id"])
    target = doc["aspirational_target"]
    _check_keys(target, {"monthly_tokens", "description", "subscriber_portfolio", "portfolio_note"}, "aspirational_target", {"monthly_tokens", "subscriber_portfolio"})
    _req(_is_int(target["monthly_tokens"]) and target["monthly_tokens"] > 0, "aspirational_target.monthly_tokens must be positive integer")
    port = target["subscriber_portfolio"]
    _req(isinstance(port, list) and len(port) > 0, "aspirational_target.subscriber_portfolio must be non-empty")
    for i, row in enumerate(port):
        _check_keys(row, {"plan", "subscribers"}, f"aspirational_target.subscriber_portfolio[{i}]", {"plan", "subscribers"})
        _req(row["plan"] in names, f"aspirational_target.subscriber_portfolio[{i}].plan unknown {row['plan']!r}")
        _req(_is_int(row["subscribers"]) and row["subscribers"] >= 0, f"aspirational_target.subscriber_portfolio[{i}].subscribers must be non-negative integer")
    ba = doc.get("billing_assumptions") or {}
    _check_keys(ba, {"timestamp_utc", "period_tokens_before", "currency", "note"}, "billing_assumptions")
    if ba.get("timestamp_utc") is not None:
        _parse_ts(ba["timestamp_utc"], "billing_assumptions.timestamp_utc")
    if ba.get("period_tokens_before") is not None:
        _req(_is_int(ba["period_tokens_before"]) and ba["period_tokens_before"] >= 0, "billing_assumptions.period_tokens_before must be non-negative integer")
    if source_path is not None:
        doc["_source_path"] = str(source_path.resolve())
    return doc


def load_scenario(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise SimulatorError(f"scenario file not found: {p}")
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        raise SimulatorError(f"cannot parse scenario {p}: {e}") from e
    return _validate_scenario_doc(doc, p)


def workload_token_fields(mix: dict[str, Any]) -> dict[str, Any]:
    return {
        "fresh_input_tokens": int(mix["fresh_input_tokens"]), "cached_input_tokens": int(mix["cached_input_tokens"]),
        "cache_write_tokens": int(mix["cache_write_tokens"]), "output_tokens": int(mix["output_tokens"]),
        "reasoning_tokens": int(mix["reasoning_tokens"]),
    }


def mix_totals(tokens: dict[str, Any]) -> dict[str, Any]:
    fresh, cached, cw = tokens["fresh_input_tokens"], tokens["cached_input_tokens"], tokens["cache_write_tokens"]
    out, reas = tokens["output_tokens"], tokens["reasoning_tokens"]
    total = fresh + cached + out + reas
    billable = fresh + cached + cw + out + reas
    input_total = fresh + cached
    return {
        "fresh_input_tokens": fresh, "cached_input_tokens": cached, "cache_write_tokens": cw,
        "output_tokens": out, "reasoning_tokens": reas,
        "total_tokens": total, "billable_tokens_for_pricing": billable, "input_tokens": input_total,
        "baseline_cache_hit_rate_of_input_tokens": (cached / input_total) if input_total > 0 else None,
    }


def apply_downside(mix: dict[str, Any], downside: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    tokens = workload_token_fields(mix)
    applied = {"downside_id": None, "cache_hit_multiplier": 1.0, "token_volume_multiplier": 1.0, "inference_cost_multiplier": 1.0, "notes": []}
    if not downside:
        return tokens, applied
    applied["downside_id"] = downside["id"]
    chm = float(downside.get("cache_hit_multiplier", 1.0))
    tvm = float(downside.get("token_volume_multiplier", 1.0))
    icm = float(downside.get("inference_cost_multiplier", 1.0))
    applied.update({"cache_hit_multiplier": chm, "token_volume_multiplier": tvm, "inference_cost_multiplier": icm})
    if chm != 1.0:
        input_total = tokens["fresh_input_tokens"] + tokens["cached_input_tokens"]
        cached_new = min(input_total, _round_tokens(tokens["cached_input_tokens"] * chm))
        tokens["cached_input_tokens"] = cached_new
        tokens["fresh_input_tokens"] = input_total - cached_new
        applied["notes"].append("cache hit tokens scaled; input total held constant and shifted to/from fresh input")
    if tvm != 1.0:
        for k in ("fresh_input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens"):
            tokens[k] = _round_tokens(tokens[k] * tvm)
        applied["notes"].append("token volume scaled; integer rounding to nearest token applied")
    return tokens, applied


def billing_context_from_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    ba = scenario.get("billing_assumptions") or {}
    ctx = {"currency": scenario["currency"]}
    if ba.get("timestamp_utc") is not None:
        ctx["timestamp_utc"] = ba["timestamp_utc"]
    if ba.get("period_tokens_before") is not None:
        ctx["period_tokens_before"] = ba["period_tokens_before"]
    return ctx


def _price_mix(entry: dict[str, Any], registry: PricingRegistry, tokens: dict[str, Any], billing_context: dict[str, Any] | None) -> dict[str, Any]:
    norm = normalize_token_usage(tokens, {"input_includes_cached": False, "output_includes_reasoning": False, "cache_write_included_in_input": False})
    return registry.calculate(entry, norm, billing_context=billing_context, already_normalized=True)


def simulate_plan(
    plan: dict[str, Any], allocation_scenario: float, mix: dict[str, Any], entry: dict[str, Any], registry: PricingRegistry,
    *, ief_savings_pct: float = 0.0, downside: dict[str, Any] | None = None, billing_context: dict[str, Any] | None = None,
    compact: bool = False,
) -> dict[str, Any]:
    alloc = Decimal(str(allocation_scenario))
    savings = Decimal(str(ief_savings_pct))
    if savings < 0 or savings > 100:
        raise SimulatorError("ief_savings_pct must be in [0, 100]")
    entry_version = registry.version_for(entry["id"])
    tokens, applied_downside = apply_downside(mix, downside)
    totals = mix_totals(tokens)
    pricing = _price_mix(entry, registry, tokens, billing_context)
    allocation_label = f"{int(round(float(allocation_scenario) * 100))}pct"
    base_record: dict[str, Any] = {
        "plan": plan["name"], "allocation_scenario": float(allocation_scenario), "allocation_label": allocation_label,
        "workload_mix": mix["id"], "ief_savings_pct": float(ief_savings_pct), "ief_savings_applied_once": True,
        "ief_savings_formula": "effective_inference_cost_per_task = base_cost_after_downside * (1 - ief_savings_pct/100); applied once",
        "downside": applied_downside,
        "data_classification": "synthetic_projection",
        "currency": plan["currency"],
    }
    if pricing["status"] != "ok":
        return {
            **base_record, "status": "pricing_unavailable", "reason": pricing.get("reason"),
            "pricing_entry_id": entry["id"], "pricing_version": entry_version, "pricing_status": entry["status"],
            "price_verified": entry["status"] == "verified",
            "supported_task_volume": None, "supported_token_volume": None,
        }
    gross = _d(plan["monthly_price"])
    tax = gross * _d(plan["tax_rate"])
    payment_fee = gross * _d(plan["payment_fee_rate"]) + _d(plan["payment_fee_fixed"])
    net_revenue = gross - tax - payment_fee
    if net_revenue <= 0:
        return {
            **base_record, "status": "invalid_plan_economics", "reason": "net_revenue_non_positive_after_tax_and_payment_fees",
            "pricing_entry_id": entry["id"], "pricing_version": entry_version, "pricing_status": entry["status"],
            "price_verified": entry["status"] == "verified",
            "supported_task_volume": None, "supported_token_volume": None,
        }
    inference_allocation_budget = net_revenue * alloc
    reserve = net_revenue * _d(plan["reserve_rate"])
    overhead = _d(plan["infrastructure_overhead_monthly"])
    target_margin = net_revenue * _d(plan["target_contribution_margin_rate"])
    available_before_inference = net_revenue - overhead - reserve
    max_inference_for_target = max(Decimal("0"), available_before_inference - target_margin)
    max_inference_zero_margin = max(Decimal("0"), available_before_inference)
    binding_budget = min(inference_allocation_budget, max_inference_for_target)
    base_cost = _d(pricing["calculated_cost_usd"])
    downside_cost_multiplier = _d(applied_downside["inference_cost_multiplier"])
    ief_factor = Decimal("1") - savings / Decimal("100")
    effective_cost_per_task = base_cost * downside_cost_multiplier * ief_factor
    allocation_capped_by_target_margin = inference_allocation_budget > max_inference_for_target
    if effective_cost_per_task <= 0:
        return {
            **base_record, "status": "zero_effective_inference_cost",
            "reason": "effective cost per task is zero; supported task volume is unbounded/undefined",
            "pricing_entry_id": entry["id"], "pricing_version": entry_version, "pricing_status": entry["status"],
            "price_verified": entry["status"] == "verified",
            "supported_task_volume": None, "supported_token_volume": None,
        }
    supported_tasks = binding_budget / effective_cost_per_task
    supported_tokens = supported_tasks * Decimal(totals["total_tokens"])
    supported_billable_tokens = supported_tasks * Decimal(totals["billable_tokens_for_pricing"])
    supported_requests = supported_tasks * Decimal(mix["requests_per_task"])
    zero_be_tasks = max_inference_zero_margin / effective_cost_per_task
    zero_be_tokens = zero_be_tasks * Decimal(totals["total_tokens"])
    target_be_tasks = max_inference_for_target / effective_cost_per_task
    target_be_tokens = target_be_tasks * Decimal(totals["total_tokens"])
    contrib_at_alloc = net_revenue - overhead - reserve - inference_allocation_budget
    contrib_at_binding = net_revenue - overhead - reserve - binding_budget
    margin_at_alloc = contrib_at_alloc / net_revenue
    margin_at_binding = contrib_at_binding / net_revenue
    record: dict[str, Any] = {
        **base_record,
        "status": "ok",
        "pricing_entry_id": entry["id"], "pricing_version": entry_version,
        "pricing_status": entry["status"], "price_verified": entry["status"] == "verified",
        "pricing_status_note": pricing.get("pricing_status_note"),
        "pricing_calculation": {
            "base_cost_usd_per_task_before_ief_and_downside_multiplier": float(base_cost),
            "downside_inference_cost_multiplier": float(downside_cost_multiplier),
            "ief_savings_factor": float(ief_factor),
            "effective_cost_usd_per_task": float(effective_cost_per_task),
            "base_cost_decimal": pricing["calculated_cost_decimal"], "currency": pricing["currency"],
            "token_charges": pricing["token_charges"], "discounts_applied": pricing["discounts_applied"],
            "provider_fee": pricing["provider_fee"], "rates_used": pricing["rates_used"],
            "long_context_applied": pricing["long_context_applied"], "tier": pricing["tier"],
            "time_of_day": pricing["time_of_day"], "multipliers": pricing["multipliers"],
        },
        "base_inference_cost_usd_per_task": float(base_cost),
        "effective_inference_cost_usd_per_task": float(effective_cost_per_task),
        "tokens_per_task": totals,
        "requests_per_task": mix["requests_per_task"],
        "revenue_and_budget": {
            "gross_monthly_price": float(gross), "tax_amount": float(tax), "payment_fee": float(payment_fee),
            "net_revenue": float(net_revenue), "inference_allocation": float(alloc),
            "inference_allocation_budget": float(inference_allocation_budget),
            "infrastructure_overhead": float(overhead), "reserve_amount": float(reserve),
            "target_contribution_margin_amount": float(target_margin),
            "max_inference_spend_for_target_margin": float(max_inference_for_target),
            "max_inference_spend_zero_margin": float(max_inference_zero_margin),
            "binding_inference_budget": float(binding_budget),
            "allocation_budget_capped_by_target_margin": bool(allocation_capped_by_target_margin),
            "contribution_margin_at_allocation_budget": float(margin_at_alloc),
            "contribution_margin_at_binding_budget": float(margin_at_binding),
            "target_contribution_margin_rate": float(plan["target_contribution_margin_rate"]),
            "surplus_vs_target_at_allocation_budget": float(contrib_at_alloc - target_margin),
            "surplus_vs_target_at_binding_budget": float(contrib_at_binding - target_margin),
        },
        "supported_metrics": {
            "supported_task_volume_per_month": float(supported_tasks),
            "supported_token_volume_per_month": float(supported_tokens),
            "supported_billable_token_volume_per_month": float(supported_billable_tokens),
            "supported_requests_per_month": float(supported_requests),
        },
        "break_even": {
            "zero_margin_break_even_tasks": float(zero_be_tasks),
            "zero_margin_break_even_tokens": float(zero_be_tokens),
            "target_margin_break_even_tasks": float(target_be_tasks),
            "target_margin_break_even_tokens": float(target_be_tokens),
            "definition": "Break-even consumption = tasks/tokens that fully consume the implied inference budget after infrastructure overhead and reserve; target-margin variant additionally protects the configured target contribution margin.",
        },
        "currency": plan["currency"],
    }
    if compact:
        keep = [
            "plan", "allocation_scenario", "allocation_label", "workload_mix", "ief_savings_pct", "ief_savings_applied_once",
            "ief_savings_formula", "downside", "data_classification", "currency", "status", "pricing_entry_id",
            "pricing_version", "pricing_status", "price_verified", "pricing_status_note", "revenue_and_budget",
            "tokens_per_task", "requests_per_task", "supported_metrics", "break_even",
        ]
        compact_rec = {k: record[k] for k in keep if k in record}
        compact_rec["effective_inference_cost_usd_per_task"] = float(effective_cost_per_task)
        compact_rec["base_inference_cost_usd_per_task"] = float(base_cost)
        return compact_rec
    return record


def _solve_cache_hit_rate(entry: dict[str, Any], registry: PricingRegistry, mix: dict[str, Any], target_provider_cost_usd_per_task: Decimal,
                          billing_context: dict[str, Any] | None) -> dict[str, Any]:
    """Solve cached share of input tokens f in [0,1] such that provider cost/task equals target.

    Total input tokens are held fixed: cached=f*I, fresh=(1-f)*I. Returns required f and feasibility;
    if target is below cost at 100% cache hit, returns extrapolated f>1 with feasible=false (never
    claims achievability).
    """
    base_tokens = workload_token_fields(mix)
    input_total = base_tokens["fresh_input_tokens"] + base_tokens["cached_input_tokens"]
    if input_total <= 0:
        return {"status": "unavailable", "reason": "zero_input_tokens"}

    def cost_at(f: float) -> Decimal | None:
        cached = _round_tokens(f * input_total)
        fresh = input_total - cached
        toks = dict(base_tokens)
        toks["cached_input_tokens"] = cached
        toks["fresh_input_tokens"] = fresh
        res = _price_mix(entry, registry, toks, billing_context)
        if res["status"] != "ok":
            return None
        return _d(res["calculated_cost_usd"])

    c0 = cost_at(0.0)
    c1 = cost_at(1.0)
    if c0 is None or c1 is None:
        return {"status": "unavailable", "reason": "pricing_calculation_unavailable_for_cache_solve"}
    if c0 == c1:
        if c0 <= target_provider_cost_usd_per_task:
            f_req = 0.0
            feasible = True
        else:
            f_req = None
            feasible = False
        return {"status": "ok", "required_cache_hit_rate_of_input_tokens": f_req, "feasible_at_reference_prices": feasible,
                "cost_at_0_cache_usd_per_task": float(c0), "cost_at_100_cache_usd_per_task": float(c1)}
    if c1 < c0:
        # cost decreases as cache hit rate rises (expected when cached price < fresh price)
        if target_provider_cost_usd_per_task >= c0:
            f_req, feasible = 0.0, True
        else:
            f_req_dec = (c0 - target_provider_cost_usd_per_task) / (c0 - c1)
            f_req = float(f_req_dec)
            feasible = 0.0 <= f_req <= 1.0
        return {"status": "ok", "required_cache_hit_rate_of_input_tokens": f_req, "feasible_at_reference_prices": feasible,
                "cost_at_0_cache_usd_per_task": float(c0), "cost_at_100_cache_usd_per_task": float(c1)}
    # cost increases with cache hit rate (cached price > fresh price); only f=0 can be minimal
    if c0 <= target_provider_cost_usd_per_task:
        return {"status": "ok", "required_cache_hit_rate_of_input_tokens": 0.0, "feasible_at_reference_prices": True,
                "cost_at_0_cache_usd_per_task": float(c0), "cost_at_100_cache_usd_per_task": float(c1)}
    return {"status": "ok", "required_cache_hit_rate_of_input_tokens": None, "feasible_at_reference_prices": False,
            "reason": "cached_price_not_lower_than_fresh_price_and_target_below_cost_at_zero_cache",
            "cost_at_0_cache_usd_per_task": float(c0), "cost_at_100_cache_usd_per_task": float(c1)}


def _portfolio_totals(plan_budget_rows: list[dict[str, Any]], scenario: dict[str, Any]) -> dict[str, Any]:
    # plan_budget_rows: one row per portfolio plan with subscribers and per-subscriber financials
    totals = {
        "subscribers": 0, "monthly_gross_revenue_usd": 0.0, "monthly_net_revenue_usd": 0.0,
        "monthly_inference_allocation_budget_usd": 0.0, "monthly_binding_inference_budget_usd": 0.0,
        "monthly_infrastructure_overhead_usd": 0.0, "monthly_reserve_usd": 0.0,
        "monthly_contribution_at_binding_usd": 0.0,
    }
    for row in plan_budget_rows:
        n = row["subscribers"]
        f = row["per_subscriber_financials"]
        totals["subscribers"] += n
        totals["monthly_gross_revenue_usd"] += n * f["gross_monthly_price"]
        totals["monthly_net_revenue_usd"] += n * f["net_revenue"]
        totals["monthly_inference_allocation_budget_usd"] += n * f["inference_allocation_budget"]
        totals["monthly_binding_inference_budget_usd"] += n * f["binding_inference_budget"]
        totals["monthly_infrastructure_overhead_usd"] += n * f["infrastructure_overhead"]
        totals["monthly_reserve_usd"] += n * f["reserve_amount"]
        totals["monthly_contribution_at_binding_usd"] += n * (f["net_revenue"] - f["infrastructure_overhead"] - f["reserve_amount"] - f["binding_inference_budget"])
    net = totals["monthly_net_revenue_usd"]
    totals["portfolio_contribution_margin_at_binding_budget"] = (
        totals["monthly_contribution_at_binding_usd"] / net if net > 0 else None
    )
    return totals


def run_simulation(scenario: dict[str, Any] | str | Path, registry: PricingRegistry | None = None, *,
                   pricing_entry_id: str | None = None, include_downside: bool = True) -> dict[str, Any]:
    if not isinstance(scenario, dict):
        scenario_path = Path(scenario)
        scenario = load_scenario(scenario_path)
    else:
        raw = deepcopy(scenario)
        scenario_path = Path(raw.get("_source_path")) if raw.get("_source_path") else None
        scenario = _validate_scenario_doc(raw, scenario_path)
    if registry is None:
        if scenario_path is None:
            raise SimulatorError("pricing registry required when scenario has no source path")
        registry = load_registry_for_scenario(scenario_path, scenario)
    entry_id = pricing_entry_id or scenario.get("pricing_entry_id")
    if not entry_id:
        # select first entry matching scenario pricing registry; require explicit otherwise
        if len(registry.entries) == 1:
            entry_id = registry.entries[0]["id"]
        else:
            raise SimulatorError("scenario must define pricing_entry_id or caller must provide pricing_entry_id")
    entry = registry.entry(entry_id)
    entry_version = registry.version_for(entry["id"])
    billing_ctx = billing_context_from_scenario(scenario)
    plans_by_name = {p["name"]: p for p in scenario["plans"]}
    mixes = scenario["workload_mixes"]
    allocation_scenarios = scenario["allocation_scenarios"]
    savings_scenarios = scenario["ief_savings_scenarios_pct"]
    downsides = {d["id"]: d for d in (scenario.get("downside_cases") or [])}
    base_grid: list[dict[str, Any]] = []
    for pl in scenario["plans"]:
        for alloc in allocation_scenarios:
            for mix in mixes:
                for s in savings_scenarios:
                    base_grid.append(simulate_plan(pl, alloc, mix, entry, registry, ief_savings_pct=s, downside=None, billing_context=billing_ctx, compact=True))
    downside_grid: list[dict[str, Any]] = []
    if include_downside:
        for pl in scenario["plans"]:
            for alloc in allocation_scenarios:
                for mix in mixes:
                    for did, dcase in downsides.items():
                        r = simulate_plan(pl, alloc, mix, entry, registry, ief_savings_pct=0, downside=dcase, billing_context=billing_ctx, compact=True)
                        r["scenario_kind"] = "downside_0pct_ief"
                        downside_grid.append(r)
    target = scenario["aspirational_target"]
    portfolio_rows = target["subscriber_portfolio"]
    portfolio_grid: list[dict[str, Any]] = []
    for alloc in allocation_scenarios:
        for mix in mixes:
            for s in savings_scenarios:
                plan_rows = []
                for prow in portfolio_rows:
                    pl = plans_by_name[prow["plan"]]
                    # full simulation gives per-subscriber financials; subscribers scale linearly
                    one = simulate_plan(pl, alloc, mix, entry, registry, ief_savings_pct=s, billing_context=billing_ctx, compact=False)
                    if one["status"] != "ok":
                        plan_rows = []
                        break
                    fin = one["revenue_and_budget"]
                    plan_rows.append({"plan": pl["name"], "subscribers": int(prow["subscribers"]), "per_subscriber_financials": fin,
                                      "per_subscriber_supported_tasks": one["supported_metrics"]["supported_task_volume_per_month"],
                                      "per_subscriber_supported_tokens": one["supported_metrics"]["supported_token_volume_per_month"]})
                if not plan_rows:
                    portfolio_grid.append({"allocation_scenario": float(alloc), "allocation_label": f"{int(round(float(alloc)*100))}pct", "workload_mix": mix["id"], "ief_savings_pct": float(s), "status": "pricing_unavailable"})
                    continue
                tot = _portfolio_totals(plan_rows, scenario)
                supported_tasks = sum(r["subscribers"] * r["per_subscriber_supported_tasks"] for r in plan_rows)
                supported_tokens = sum(r["subscribers"] * r["per_subscriber_supported_tokens"] for r in plan_rows)
                portfolio_grid.append({
                    "allocation_scenario": float(alloc), "allocation_label": f"{int(round(float(alloc)*100))}pct",
                    "workload_mix": mix["id"], "ief_savings_pct": float(s), "ief_savings_applied_once": True,
                    "status": "ok", **tot,
                    "portfolio_supported_task_volume_per_month": supported_tasks,
                    "portfolio_supported_token_volume_per_month": supported_tokens,
                    "data_classification": "synthetic_portfolio_projection",
                })
    feasibility: list[dict[str, Any]] = []
    target_tokens = int(target["monthly_tokens"])
    for alloc in allocation_scenarios:
        for mix in mixes:
            mix_tok = workload_token_fields(mix)
            total_tokens_per_task = mix_tokens_total = mix_totals(mix_tok)["total_tokens"]
            for s in savings_scenarios:
                plan_rows = []
                for prow in portfolio_rows:
                    pl = plans_by_name[prow["plan"]]
                    one = simulate_plan(pl, alloc, mix, entry, registry, ief_savings_pct=s, billing_context=billing_ctx, compact=False)
                    if one["status"] != "ok":
                        plan_rows = []
                        break
                    plan_rows.append({"plan": pl["name"], "subscribers": int(prow["subscribers"]), "per_subscriber_financials": one["revenue_and_budget"]})
                label = f"{int(round(float(alloc)*100))}pct"
                if not plan_rows:
                    feasibility.append({"allocation_scenario": float(alloc), "allocation_label": label, "workload_mix": mix["id"], "ief_savings_pct": float(s), "status": "pricing_unavailable"})
                    continue
                tot = _portfolio_totals(plan_rows, scenario)
                budget_binding = _d(tot["monthly_binding_inference_budget_usd"])
                budget_alloc = _d(tot["monthly_inference_allocation_budget_usd"])
                savings_factor = Decimal("1") - Decimal(str(s)) / Decimal("100")
                # required blended prices per million total tokens
                req_eff_price = budget_binding / (Decimal(target_tokens) / Decimal("1000000"))
                req_provider_price = (req_eff_price / savings_factor) if savings_factor > 0 else Decimal("0")
                target_provider_cost_per_task = req_provider_price * Decimal(total_tokens_per_task) / Decimal("1000000")
                solve = _solve_cache_hit_rate(entry, registry, mix, target_provider_cost_per_task, billing_ctx)
                base_pricing = _price_mix(entry, registry, mix_tok, billing_ctx)
                base_blended = None
                if base_pricing["status"] == "ok":
                    base_cost = _d(base_pricing["calculated_cost_usd"])
                    base_blended = float(base_cost / Decimal(total_tokens_per_task) * Decimal("1000000")) if total_tokens_per_task > 0 else None
                    ref_f = (mix_tok["cached_input_tokens"] / (mix_tok["fresh_input_tokens"] + mix_tok["cached_input_tokens"])) if (mix_tok["fresh_input_tokens"] + mix_tok["cached_input_tokens"]) > 0 else 0.0
                    min_usd_per_m = None
                    try:
                        if solve.get("cost_at_100_cache_usd_per_task") is not None and total_tokens_per_task > 0:
                            min_usd_per_m = float(_d(solve["cost_at_100_cache_usd_per_task"]) / Decimal(total_tokens_per_task) * Decimal("1000000"))
                    except Exception:
                        pass
                else:
                    ref_f = None
                    min_usd_per_m = None
                f_req = solve.get("required_cache_hit_rate_of_input_tokens")
                input_tokens = mix_tok["fresh_input_tokens"] + mix_tok["cached_input_tokens"]
                feasible = bool(solve.get("feasible_at_reference_prices")) and base_pricing["status"] == "ok"
                reference_meets_target = None
                if base_pricing["status"] == "ok" and total_tokens_per_task > 0:
                    ref_effective_price_after_savings = (_d(base_pricing["calculated_cost_usd"]) * savings_factor) / Decimal(total_tokens_per_task) * Decimal("1000000")
                    reference_meets_target = bool(ref_effective_price_after_savings <= req_eff_price)
                if solve.get("status") != "ok":
                    status = "pricing_unavailable"
                elif not feasible:
                    status = "not_feasible_under_reference_pricing"
                elif reference_meets_target:
                    status = "feasible_at_reference_prices_at_reference_workload_mix"
                else:
                    status = "feasible_at_reference_prices_with_required_cache_distribution"
                record = {
                    "allocation_scenario": float(alloc), "allocation_label": label, "workload_mix": mix["id"],
                    "ief_savings_pct": float(s), "ief_savings_applied_once": True,
                    "target_monthly_tokens": target_tokens,
                    "portfolio_subscribers": tot["subscribers"],
                    "portfolio_monthly_binding_inference_budget_usd": float(budget_binding),
                    "portfolio_monthly_inference_allocation_budget_usd": float(budget_alloc),
                    "required_effective_blended_price_usd_per_million_tokens": float(req_eff_price),
                    "required_provider_blended_price_before_ief_savings_usd_per_million_tokens": float(req_provider_price),
                    "reference_provider_blended_price_usd_per_million_tokens_at_workload_mix": base_blended,
                    "reference_provider_cache_hit_rate_at_workload_mix": ref_f,
                    "minimum_reference_provider_price_at_100pct_cache_usd_per_million_tokens": min_usd_per_m,
                    "required_cache_hit_rate_of_input_tokens": f_req,
                    "required_cached_share_of_total_tokens": (f_req * input_tokens / total_tokens_per_task) if (isinstance(f_req, (int, float)) and total_tokens_per_task > 0) else None,
                    "feasible_at_reference_prices": feasible,
                    "reference_workload_mix_meets_target": reference_meets_target,
                    "baseline_reference_cache_hit_rate": ref_f,
                    "additional_cache_hit_rate_above_reference_needed": (
                        max(0.0, float(f_req) - float(ref_f))
                        if (feasible and isinstance(f_req, (int, float)) and ref_f is not None) else None
                    ),
                    "max_possible_cache_hit_rate_of_input_tokens": 1.0,
                    "status": status,
                    "solve_detail": solve,
                    "never_assumed_achievable": True,
                    "data_classification": "synthetic_feasibility_projection",
                    "note": "Aspirational 12B monthly token target is a feasibility question only; this projection is not a commercial claim or subscriber forecast.",
                }
                feasibility.append(record)
    return {
        "schema_version": SIMULATION_SCHEMA,
        "scenario_version": scenario["scenario_version"],
        "scenario_source": scenario.get("_source_path"),
        "currency": scenario["currency"],
        "data_classification": "synthetic_projection",
        "description": scenario.get("description", ""),
        "pricing": {
            "registry_version": entry_version, "entry_id": entry["id"], "entry_status": entry["status"],
            "price_verified": entry["status"] == "verified", "currency": entry["currency"],
            "verification": entry.get("verification"),
        },
        "assumptions": [
            "All plan prices, taxes, payment fees, overhead, reserves, target margin, subscriber portfolio, workload mixes and provider prices in the bundled scenario are SYNTHETIC illustrative inputs, not real offers or verified provider prices.",
            "IEF savings percentages (0..80%) are applied exactly once to effective inference cost per task: effective_cost = base_cost_after_downside * (1 - savings_pct/100); token counts are not reduced by the same savings factor, preventing double application.",
            "60% and 70% inference allocation scenarios are simulated separately and never blended together.",
            "Downside scenarios modify token mix/cost once per named case and are reported separately from base projections.",
            "The 12B monthly token target is an aspirational feasibility scenario only and is never assumed achievable.",
        ],
        "allocation_scenarios": [float(a) for a in allocation_scenarios],
        "ief_savings_scenarios_pct": [float(s) for s in savings_scenarios],
        "plans": [p["name"] for p in scenario["plans"]],
        "workload_mixes": mixes,
        "aspirational_target": {
            "monthly_tokens": target_tokens,
            "description": target.get("description", ""),
            "subscriber_portfolio": target["subscriber_portfolio"],
            "portfolio_note": target.get("portfolio_note"),
        },
        "base_scenarios": base_grid,
        "downside_scenarios": downside_grid,
        "portfolio_scenarios": portfolio_grid,
        "aspirational_12b_feasibility": feasibility,
        "limitations": [
            "Projections depend entirely on synthetic inputs; no live inference, spending or provider quotes are involved.",
            "Plan volumes/per-subscriber assumptions and linear scaling ignore churn, overage, annual discounts, taxes beyond configured rate and provider minimums.",
            "Pricing registry entry status is reported explicitly; synthetic/unverified prices are not verified provider prices.",
        ],
    }
