"""Offline synthetic profile for the founder's observed DeepSeek cache-heavy workload.

Provenance: observed averages come from founder-provided OpenCode Go usage dashboards
(2026-12-16) for DeepSeek usage. They are NOT Velona measurements and are not reproduced by
paid inference here. This module generates synthetic text only and runs deterministic local
prefix/economic analysis with zero network calls and zero spend.

Reviewer direction (2026-12-16): investigate cache preservation, prefix stability and economic
sensitivity; use synthetic content exclusively; never attempt to reproduce the full 29,832-request
or ~412k-token-per-request volume through paid inference.
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from .economics import inr

WORKLOAD_PROFILE_SCHEMA = "athelia.velona.real_workload_profile.v1"
OBSERVED_SOURCE = (
    "founder-provided OpenCode Go dashboard screenshots (2026-12-16), DeepSeek usage; "
    "NOT Velona measurements and NOT independently re-measured by this lab"
)
OBSERVED_DEEPSEEK_WORKLOAD = {
    "requests": 29832,
    "avg_fresh_input_tokens_per_request": 3416,
    "avg_cached_input_tokens_per_request": 408890,
    "avg_output_tokens_per_request": 751,
    "reported_input_cache_hit_rate_percent": 99.17,
    "derived_avg_input_tokens_per_request": 412306,
    "derived_cached_share_fraction": round(408890 / 412306, 6),
    "derived_fresh_share_fraction": round(3416 / 412306, 6),
    "dashboard_model_label": "deepseek-v4.1-flash",
    "provenance_status": "observed_founder_account_data_not_velona_verified",
}


def _synthetic_text(label: str, approx_chars: int) -> str:
    """Deterministic synthetic filler; contains no real repository, user or provider content."""
    unit = f"[{label}: synthetic offline workload content only; no real data] "
    return (unit * ((approx_chars // len(unit)) + 1))[:approx_chars]


def _synthetic_conversation(n_requests: int = 8) -> list[list[dict[str, str]]]:
    system = _synthetic_text("stable-system", 2400)
    tools = _synthetic_text("stable-tool-schema", 1800)
    repo_map = _synthetic_text("stable-repository-map", 3200)
    user_task = _synthetic_text("synthetic-user-task", 360)
    conversations: list[list[dict[str, str]]] = []
    history: list[dict[str, str]] = [
        {"role": "system", "content": system},
        {"role": "system", "content": tools},
        {"role": "system", "content": repo_map},
        {"role": "user", "content": user_task},
    ]
    for i in range(n_requests):
        if i > 0:
            call_id = f"synthetic_call_{i}"
            history.append({
                "role": "assistant",
                "content": f"synthetic tool request {i} for offline profile; no real task",
            })
            # Repeated synthetic tool-result suffix emulates repetitive exploration content.
            repeated_tail = _synthetic_text(f"tool-result-{i}", 6000)
            history.append({"role": "tool", "content": f"tool_call_id={call_id}\n" + repeated_tail})
        conversations.append(copy.deepcopy(history))
    return conversations


def _serialize_messages(messages: list[dict[str, str]]) -> bytes:
    """Serialize each message separately and concatenate so appending a message preserves the
    exact previous byte prefix (excluding JSON array closing brackets)."""
    return b"".join(
        json.dumps(m, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
        for m in messages
    )


def _common_prefix_len(a: bytes, b: bytes) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def _stable_prefix_analysis() -> dict[str, Any]:
    """Compare consecutive synthetic request serializations for prefix stability."""
    convs = _synthetic_conversation(8)
    n = len(convs)
    static_blocks = [convs[0][0], convs[0][1], convs[0][2]]
    static_serialized = _serialize_messages(static_blocks)
    static_base_content = convs[0][0]["content"]
    static_base_serialized_prefix = (
        b'{"content":' + json.dumps(static_base_content, ensure_ascii=False).encode("utf-8")[:-1]
    )

    def scenario(dynamic_first_block: bool) -> dict[str, Any]:
        pairs = []
        for i in range(1, n):
            prev_msgs = copy.deepcopy(convs[i - 1])
            cur_msgs = copy.deepcopy(convs[i])
            if dynamic_first_block:
                # Mirrors the observed OpenCode serialization risk where dynamic task state is
                # appended inside the first system block after the static base instructions.
                prev_msgs[0]["content"] = static_base_content + "\n" + _synthetic_text(f"dynamic-task-state-turn-{i - 1}", 900)
                cur_msgs[0]["content"] = static_base_content + "\n" + _synthetic_text(f"dynamic-task-state-turn-{i}", 900)
            a = _serialize_messages(prev_msgs)
            b = _serialize_messages(cur_msgs)
            lcp = _common_prefix_len(a, b)
            pairs.append({
                "pair": f"{i - 1}->{i}",
                "previous_request_bytes": len(a),
                "current_request_bytes": len(b),
                "strict_byte_prefix_lcp_bytes": lcp,
                "strict_byte_prefix_retention_fraction": round(lcp / len(a), 6) if a else 0.0,
                "static_system_tools_prefix_retained": b.startswith(static_serialized) and a.startswith(static_serialized),
                "static_base_instructions_prefix_retained": a.startswith(static_base_serialized_prefix) and b.startswith(static_base_serialized_prefix),
            })
        retentions = [p["strict_byte_prefix_retention_fraction"] for p in pairs]
        return {
            "pairs": pairs,
            "mean_strict_byte_prefix_retention_fraction": round(sum(retentions) / len(retentions), 6) if retentions else 0.0,
            "min_strict_byte_prefix_retention_fraction": min(retentions) if retentions else 0.0,
            "static_system_tools_prefix_retained_pairs": sum(1 for p in pairs if p["static_system_tools_prefix_retained"]),
            "static_base_instructions_prefix_retained_pairs": sum(1 for p in pairs if p["static_base_instructions_prefix_retained"]),
            "total_pairs": len(pairs),
        }

    stable = scenario(dynamic_first_block=False)
    risk = scenario(dynamic_first_block=True)
    return {
        "synthetic_requests_analyzed": n,
        "synthetic_content_only": True,
        "metric_definition": "strict_byte_prefix_lcp_bytes compares full serialized message arrays between consecutive synthetic requests; estimated-token/latency/cache-hit effects are not provider-verified",
        "static_system_tools_prefix_bytes": len(static_serialized),
        "stable_prefix_dynamic_tail": stable,
        "dynamic_content_in_first_system_block_risk": risk,
        "finding": (
            "Appending only dynamic tail messages preserves all prior message bytes as a prefix (synthetic retention 1.0), "
            "whereas appending dynamic state after the static base inside the first system block collapses strict byte-prefix "
            "retention to the static base instructions of that block and breaks the full static system/tools prefix. "
            "This is an offline synthetic stress profile, not a Velona cache measurement."
        ),
        "cache_preservation_disclosure": (
            "No provider cache-hit claim is made. Prefix-preservation risk is measured on synthetic serializations only; "
            "cached-input pricing was not provided by Velona (conservatively charged at full input rate in cost math)."
        ),
    }


def _synthetic_average_request_body() -> dict[str, Any]:
    """Synthetic request sized so the disclosed UTF-8 upper-bound estimator sees ~412k input tokens."""
    acct = inr.accounting_defaults_for_velona()
    target_input_tokens = int(OBSERVED_DEEPSEEK_WORKLOAD["derived_avg_input_tokens_per_request"])
    # Solve iteratively for synthetic content length; estimator adds fixed/template overhead and JSON bytes.
    overhead = (
        int(acct["limits"]["input_upper_bound_overhead_fixed_tokens"])
        + int(acct["limits"]["input_upper_bound_overhead_per_message"])
    )
    base_body = {
        "model": "deepseek/deepseek-v4.1-flash-1214",
        "messages": [{"role": "user", "content": ""}],
        "max_tokens": 751,
    }
    base_bytes = len(json.dumps(base_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    content_chars = max(0, target_input_tokens - overhead - base_bytes)
    base_body["messages"][0]["content"] = _synthetic_text("avg-request-synthetic-context", content_chars)
    return base_body


def economic_sensitivity() -> dict[str, Any]:
    """Arithmetic sensitivity for the observed averages using supplied rates; no live calls."""
    acct = inr.accounting_defaults_for_velona()
    rates = acct["rates_per_million_tokens"]
    input_rate = float(rates["input"])
    output_rate = float(rates["output"])
    obs = OBSERVED_DEEPSEEK_WORKLOAD
    fresh = int(obs["avg_fresh_input_tokens_per_request"])
    cached = int(obs["avg_cached_input_tokens_per_request"])
    output = int(obs["avg_output_tokens_per_request"])
    requests = int(obs["requests"])

    def per_request_inr(cached_rate: float) -> float:
        return round((fresh * input_rate + cached * cached_rate + output * output_rate) / 1_000_000, 6)

    def total_inr(per_req: float) -> float:
        return round(per_req * requests, 2)

    conservative_per_req = per_request_inr(input_rate)
    scenarios = [
        {
            "id": "conservative_unknown_cached_rate_charged_at_input_rate",
            "cached_rate_inr_per_million": input_rate,
            "rate_status": "conservative_policy_because_cached_price_not_provided",
            "cost_per_avg_request_inr": conservative_per_req,
            "full_29832_request_projection_inr": total_inr(conservative_per_req),
            "authorized": False,
        }
    ]
    # Hypothetical cached-rate sensitivity ONLY; these are not Velona quotes and not used by the
    # ledger unless explicitly configured after provider evidence.
    for label, ratio in (
        ("hypothetical_cached_rate_50pct_of_input", 0.50),
        ("hypothetical_cached_rate_10pct_of_input", 0.10),
        ("hypothetical_cached_rate_1pct_of_input", 0.01),
    ):
        cr = round(input_rate * ratio, 6)
        pr = per_request_inr(cr)
        scenarios.append({
            "id": label,
            "cached_rate_inr_per_million": cr,
            "rate_status": "hypothetical_sensitivity_only_not_provider_quote_not_configured",
            "cost_per_avg_request_inr": pr,
            "full_29832_request_projection_inr": total_inr(pr),
            "authorized": False,
        })

    # Validate the average-sized synthetic request against the actual proxy reservation estimator.
    body = _synthetic_average_request_body()
    est = inr.estimate_request_cost_inr(body, acct)
    limit = acct["limits"]
    return {
        "currency": "INR",
        "basis": "founder_supplied_velona_model_card_rates_price_verified_false",
        "pricing_source": acct["pricing_source"],
        "price_verified": acct["price_verified"],
        "rates_per_million_tokens_inr": {"input": input_rate, "output": output_rate, "cached_input": None},
        "observed_distribution_used": {
            "avg_fresh_input_tokens_per_request": fresh,
            "avg_cached_input_tokens_per_request": cached,
            "avg_output_tokens_per_request": output,
            "requests_full_observed_volume": requests,
        },
        "conservative_cost_per_avg_request_inr": conservative_per_req,
        "conservative_full_observed_volume_projection_inr": total_inr(conservative_per_req),
        "wallet_balance_inr": float(limit["wallet_balance_inr"]),
        "full_volume_projection_exceeds_wallet": total_inr(conservative_per_req) > float(limit["wallet_balance_inr"]),
        "full_volume_paid_replay_authorized": False,
        "full_volume_paid_replay_note": "Arithmetic projection only. Do NOT attempt to reproduce the full 29,832-request or ~412k-token-per-request volume through paid inference; it exceeds wallet and per-request caps.",
        "synthetic_average_request_reservation": {
            "estimated_input_tokens": est["input_estimate"]["estimated_input_tokens"],
            "requested_max_output_tokens": est["requested_max_output_tokens"],
            "estimated_reservation_inr": est["reservation_inr"],
            "reservation_method": est["input_estimate"]["method"],
            "billing_uncertainty_disclosed": est["billing_uncertainty_disclosed"],
        },
        "average_request_exceeds_max_per_request_cap_inr": float(limit["max_per_request_inr"]),
        "average_request_would_be_refused_by_proxy_before_dispatch": est["reservation_inr"] > float(limit["max_per_request_inr"]),
        "initial_spending_target_inr": float(limit["initial_spending_target_inr"]),
        "sensitivity_scenarios": scenarios,
        "interpretation": (
            "With cached-input price unknown, the conservative ledger charges cached tokens at the full input rate; "
            "cache hits therefore do not reduce calculated cost until provider evidence changes the rate. The hypothetical "
            "rows show why verifying the cached-input rate matters economically, but they are not provider quotes and are "
            "not configured in accounting. A single observed-average synthetic request would already exceed the current "
            "per-request cap and be refused locally before dispatch."
        ),
    }


def build_real_workload_profile() -> dict[str, Any]:
    """Build the standalone offline observed-average synthetic workload profile (no network/spend)."""
    prefix = _stable_prefix_analysis()
    econ = economic_sensitivity()
    return {
        "schema_version": WORKLOAD_PROFILE_SCHEMA,
        "id": "ATH-ELIA-REAL-WORKLOAD-01-offline-synthetic-profile",
        "data_classification": "offline_synthetic_profile_no_live_requests_no_spend",
        "observed_deepseek_workload": OBSERVED_DEEPSEEK_WORKLOAD,
        "observed_source": OBSERVED_SOURCE,
        "synthetic_content_only": True,
        "live_requests_performed": False,
        "spend_inr": 0.0,
        "full_volume_paid_replay_authorized": False,
        "first_class_prefix_preservation_requirement": {
            "requirement": "IEF optimizations must preserve the static system/tools/base prefix byte-for-byte and place dynamic task state only in a trailing block.",
            "synthetic_evidence": {
                "stable_prefix_dynamic_tail_mean_strict_byte_prefix_retention": prefix["stable_prefix_dynamic_tail"]["mean_strict_byte_prefix_retention_fraction"],
                "dynamic_state_in_first_system_block_mean_strict_byte_prefix_retention": prefix["dynamic_content_in_first_system_block_risk"]["mean_strict_byte_prefix_retention_fraction"],
            },
            "status": "first_class_requirement_from_offline_synthetic_stress_not_provider_cache_evidence",
            "provider_confirmed_cache_hits": "still_require_genuine_live_measurement",
        },
        "purpose": [
            "investigate cache preservation (prefix retention and invalidation risk) on synthetic content",
            "investigate prefix stability between consecutive synthetic requests",
            "compute economic sensitivity using the supplied Velona rate card without inventing cached rates",
            "support future separately-authorized cache-heavy experiment design without reproducing 29,832 paid requests",
        ],
        "prefix_stability_and_cache_preservation": prefix,
        "economic_sensitivity": econ,
        "recommended_next_experiment_guardrails": [
            "Never replay the observed full volume (29,832 requests) or observed-average ~412k-token requests through paid inference.",
            "Any future cache-heavy live experiment requires separate founder approval, an explicit budget ceiling, synthetic fixtures and verification of the cached-input rate via qualification/wallet evidence.",
            "Preserve the static system/tool prefix byte-for-byte; place dynamic task state only in a tail block so strict prefix retention is not reduced.",
            "Measure provider cache reporting and wallet reconciliation empirically before claiming any cache-related savings.",
        ],
    }


def render_real_workload_profile_md(prof: dict[str, Any]) -> str:
    obs = prof["observed_deepseek_workload"]
    pre = prof["prefix_stability_and_cache_preservation"]
    econ = prof["economic_sensitivity"]
    stable = pre["stable_prefix_dynamic_tail"]
    risk = pre["dynamic_content_in_first_system_block_risk"]
    lines = [
        "# ATH-ELIA-REAL-WORKLOAD-01 — offline synthetic observed-average profile (NO LIVE REQUESTS)",
        "",
        f"- Classification: **{prof['data_classification']}**",
        f"- Observed source: {prof['observed_source']}",
        f"- Live requests performed: **{prof['live_requests_performed']}**; spend: **₹{prof['spend_inr']:.2f}**",
        f"- Full-volume paid replay authorized: **{prof['full_volume_paid_replay_authorized']}**",
        "",
        "## Observed DeepSeek averages (reference distribution only; not Velona-verified)",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Requests (observed reference volume) | {obs['requests']:,} |",
        f"| Fresh input tokens / request | {obs['avg_fresh_input_tokens_per_request']:,} |",
        f"| Cached input tokens / request | {obs['avg_cached_input_tokens_per_request']:,} |",
        f"| Output tokens / request | {obs['avg_output_tokens_per_request']:,} |",
        f"| Reported input cache-hit rate | {obs['reported_input_cache_hit_rate_percent']}% |",
        f"| Derived avg input tokens / request | {obs['derived_avg_input_tokens_per_request']:,} |",
        "",
        "## Prefix stability and cache preservation (synthetic content only)",
        "",
        f"- Synthetic requests analyzed: {pre['synthetic_requests_analyzed']}; static system/tools prefix bytes: {pre['static_system_tools_prefix_bytes']:,}",
        f"- Stable-prefix + dynamic-tail scenario: mean strict byte-prefix retention **{stable['mean_strict_byte_prefix_retention_fraction']:.4f}**, full static system/tools prefix retained {stable['static_system_tools_prefix_retained_pairs']}/{stable['total_pairs']} pairs",
        f"- Dynamic state in first system block (risk) scenario: mean strict byte-prefix retention **{risk['mean_strict_byte_prefix_retention_fraction']:.4f}**, full static system/tools prefix retained {risk['static_system_tools_prefix_retained_pairs']}/{risk['total_pairs']} pairs, static base instructions retained {risk['static_base_instructions_prefix_retained_pairs']}/{risk['total_pairs']} pairs",
        f"- Finding: {pre['finding']}",
        f"- Disclosure: {pre['cache_preservation_disclosure']}",
        f"- First-class IEF requirement: {prof['first_class_prefix_preservation_requirement']['requirement']} (provider-confirmed cache hits still require genuine live measurement)",
        "",
        "## Economic sensitivity (INR; supplied Velona card, cached-input price unknown)",
        "",
        f"- Conservative calculated cost per observed-average request: **₹{econ['conservative_cost_per_avg_request_inr']:.6f}**",
        f"- Full observed-volume arithmetic projection: **₹{econ['conservative_full_observed_volume_projection_inr']:,.2f}** (exceeds wallet ₹{econ['wallet_balance_inr']:.2f}: **{econ['full_volume_projection_exceeds_wallet']}**; NOT authorized)",
        f"- Synthetic average-request pre-dispatch reservation: **₹{econ['synthetic_average_request_reservation']['estimated_reservation_inr']:.6f}** vs per-request cap ₹{econ['average_request_exceeds_max_per_request_cap_inr']:.2f} — refused before dispatch: **{econ['average_request_would_be_refused_by_proxy_before_dispatch']}**",
        "",
        "| Scenario | Cached rate (₹/1M) | Rate status | Cost/avg request (₹) | Full 29,832 projection (₹) | Authorized |",
        "|---|---:|---|---:|---:|---|",
    ]
    for s in econ["sensitivity_scenarios"]:
        lines.append(
            f"| {s['id']} | {s['cached_rate_inr_per_million']:.6f} | {s['rate_status']} | "
            f"{s['cost_per_avg_request_inr']:.6f} | {s['full_29832_request_projection_inr']:,.2f} | {s['authorized']} |"
        )
    lines += ["", f"- Interpretation: {econ['interpretation']}", "", "## Guardrails for any future live cache-heavy experiment", ""]
    for g in prof["recommended_next_experiment_guardrails"]:
        lines.append(f"- {g}")
    lines += ["", "## Notes", "",
              "- Observed averages come from the founder's OpenCode Go DeepSeek dashboards, not from Velona; tokenization/behavior may differ.",
              "- This profile runs fully offline with synthetic content; it does not reproduce the observed token volume with paid inference.",
              ""]
    return "\n".join(lines)


def write_profile_assets(out_dir: Any) -> dict[str, Any]:
    """Write real-workload-profile.json + .md into a directory (offline only)."""
    from pathlib import Path
    from .util import atomic_write_json
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    prof = build_real_workload_profile()
    atomic_write_json(out / "real-workload-profile.json", prof)
    (out / "real-workload-profile.md").write_text(render_real_workload_profile_md(prof), encoding="utf-8", newline="\n")
    return prof
