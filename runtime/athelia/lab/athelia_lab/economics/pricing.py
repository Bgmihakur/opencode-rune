"""Versioned pricing registry and independent token-cost calculation (ATH-ELIA-ECON-01).

Price data lives in JSON files (economics/pricing/*.json); this module only loads/validates
registries and performs calculations. Synthetic and unverified-assumption entries are explicitly
labelled and never presented as verified provider prices.
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

PRICING_SCHEMA = "athelia.econ.pricing.v1"
COST_SCHEMA = "athelia.econ.cost_calculation.v1"
TOKEN_SCHEMA = "athelia.econ.tokens.v1"

REASONING_MODES = ("output_rate", "separate_rate", "included_in_output", "not_billed")
PRICE_STATUSES = ("synthetic_fixture", "unverified_assumption", "verified")
DISCOUNT_TYPES = ("percent", "fixed_usd")
DISCOUNT_CATEGORIES = ("discount", "promotion")
DISCOUNT_STATUSES = ("contract", "promotional", "synthetic_fixture", "verified")


class PricingError(ValueError):
    pass


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _req(cond: bool, msg: str) -> None:
    if not cond:
        raise PricingError(msg)


def _check_keys(d: Any, allowed: set[str], where: str, required: set[str] | None = None) -> None:
    if not isinstance(d, dict):
        raise PricingError(f"{where} must be an object")
    extra = sorted(set(d) - allowed)
    _req(not extra, f"{where}: unknown field(s) {extra}")
    if required:
        missing = sorted(required - set(d))
        _req(not missing, f"{where}: missing field(s) {missing}")


def _parse_ts(value: Any, where: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except Exception as e:
            raise PricingError(f"{where}: invalid ISO-8601 timestamp {value!r}: {e}") from e
    else:
        raise PricingError(f"{where}: timestamp must be ISO-8601 string or datetime")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _d(value: Any, where: str = "value") -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise PricingError(f"{where}: expected number")
    try:
        return Decimal(str(value))
    except InvalidOperation as e:
        raise PricingError(f"{where}: invalid decimal {value!r}") from e


def _validate_rates(obj: Any, where: str, required: set[str] | None = None) -> None:
    required_set = {"fresh_input", "cached_input", "cache_write", "output"} if required is None else required
    _check_keys(obj, {"fresh_input", "cached_input", "cache_write", "output"}, where, required_set)
    for k, v in obj.items():
        _req(_is_num(v) and float(v) >= 0.0, f"{where}.{k} must be a non-negative number")


def _validate_reasoning(obj: Any, where: str) -> None:
    _check_keys(obj, {"mode", "rate_per_million"}, where, {"mode"})
    _req(obj["mode"] in REASONING_MODES, f"{where}.mode must be one of {REASONING_MODES}")
    if obj["mode"] == "separate_rate":
        _req("rate_per_million" in obj and _is_num(obj["rate_per_million"]) and float(obj["rate_per_million"]) >= 0.0,
             f"{where}.rate_per_million required non-negative number for separate_rate")
    elif obj.get("rate_per_million") is not None:
        _req(_is_num(obj["rate_per_million"]) and float(obj["rate_per_million"]) >= 0.0, f"{where}.rate_per_million must be non-negative")


def _validate_discount(d: Any, where: str) -> None:
    _check_keys(d, {"id", "category", "type", "value", "applies_to", "status", "effective_from", "effective_to", "description"}, where,
                {"id", "category", "type", "value"})
    _req(isinstance(d["id"], str) and d["id"].strip() != "", f"{where}.id required")
    _req(d["category"] in DISCOUNT_CATEGORIES, f"{where}.category must be one of {DISCOUNT_CATEGORIES}")
    _req(d["type"] in DISCOUNT_TYPES, f"{where}.type must be one of {DISCOUNT_TYPES}")
    _req(_is_num(d["value"]) and float(d["value"]) >= 0.0, f"{where}.value must be non-negative")
    _req(d.get("applies_to", "inference") == "inference", f"{where}.applies_to must be 'inference'")
    status = d.get("status", "synthetic_fixture")
    _req(status in DISCOUNT_STATUSES, f"{where}.status must be one of {DISCOUNT_STATUSES}")
    for k in ("effective_from", "effective_to"):
        if d.get(k) is not None:
            _parse_ts(d[k], f"{where}.{k}")


def validate_entry(entry: Any, where: str = "entry") -> None:
    _check_keys(entry, {
        "id", "name", "status", "verification", "provider", "route", "model", "model_revision", "currency", "unit",
        "effective_from", "effective_to", "base_rates", "reasoning_billing", "long_context", "tiered_rates",
        "time_of_day", "provider_fee", "discounts", "notes",
    }, where, {"id", "status", "provider", "route", "model", "model_revision", "currency", "unit", "base_rates", "reasoning_billing"})
    _req(isinstance(entry["id"], str) and entry["id"].strip() != "", f"{where}.id required")
    _req(entry["status"] in PRICE_STATUSES, f"{where}.status must be one of {PRICE_STATUSES}")
    if "verification" in entry:
        v = entry["verification"]
        _check_keys(v, {"status", "source", "verified_at", "notes"}, f"{where}.verification")
        _req(v.get("status") in PRICE_STATUSES, f"{where}.verification.status must be one of {PRICE_STATUSES}")
    for k in ("provider", "route", "model", "model_revision", "currency", "unit"):
        _req(isinstance(entry.get(k), str) and entry[k].strip() != "", f"{where}.{k} must be a non-empty string")
    _req(entry["unit"] == "per_million_tokens", f"{where}.unit must be 'per_million_tokens'")
    for k in ("effective_from", "effective_to"):
        if entry.get(k) is not None:
            _parse_ts(entry[k], f"{where}.{k}")
    _validate_rates(entry["base_rates"], f"{where}.base_rates")
    _validate_reasoning(entry["reasoning_billing"], f"{where}.reasoning_billing")
    lc = entry.get("long_context")
    if lc is not None:
        _check_keys(lc, {"threshold_input_tokens", "rates", "reasoning_billing"}, f"{where}.long_context", {"threshold_input_tokens", "rates"})
        _req(_is_int(lc["threshold_input_tokens"]) and lc["threshold_input_tokens"] >= 0, f"{where}.long_context.threshold_input_tokens must be non-negative integer")
        rates = lc["rates"]
        extra = sorted(set(rates) - {"fresh_input", "cached_input", "cache_write", "output"})
        _req(not extra, f"{where}.long_context.rates unknown field(s) {extra}")
        for k, v in rates.items():
            _req(k in ("fresh_input", "cached_input", "cache_write", "output"), f"{where}.long_context.rates invalid key {k}")
            _req(_is_num(v) and float(v) >= 0.0, f"{where}.long_context.rates.{k} must be non-negative number")
        if lc.get("reasoning_billing") is not None:
            _validate_reasoning(lc["reasoning_billing"], f"{where}.long_context.reasoning_billing")
    tiers = entry.get("tiered_rates", [])
    _req(isinstance(tiers, list), f"{where}.tiered_rates must be a list")
    for i, t in enumerate(tiers):
        _check_keys(t, {"id", "from_tokens", "to_tokens", "multiplier", "rates"}, f"{where}.tiered_rates[{i}]", {"id", "from_tokens", "to_tokens"})
        _req(_is_int(t["from_tokens"]) and t["from_tokens"] >= 0, f"{where}.tiered_rates[{i}].from_tokens must be non-negative integer")
        _req(t["to_tokens"] is None or (_is_int(t["to_tokens"]) and t["to_tokens"] > t["from_tokens"]), f"{where}.tiered_rates[{i}].to_tokens invalid")
        if t.get("multiplier") is not None:
            _req(_is_num(t["multiplier"]) and float(t["multiplier"]) >= 0.0, f"{where}.tiered_rates[{i}].multiplier must be non-negative")
        if t.get("rates") is not None:
            _validate_rates(t["rates"], f"{where}.tiered_rates[{i}].rates", set())
    if tiers:
        _req(tiers[0]["from_tokens"] == 0, f"{where}.tiered_rates must start at from_tokens=0")
        for i in range(1, len(tiers)):
            _req(tiers[i]["from_tokens"] == tiers[i - 1]["to_tokens"], f"{where}.tiered_rates must be contiguous")
        _req(tiers[-1]["to_tokens"] is None, f"{where}.tiered_rates last tier must have to_tokens=null")
    tod = entry.get("time_of_day")
    if tod is not None:
        _check_keys(tod, {"mode", "peak_multiplier", "off_peak_multiplier", "off_peak_utc_windows", "missing_timestamp_behavior"},
                    f"{where}.time_of_day", {"mode", "peak_multiplier", "off_peak_multiplier"})
        _req(tod["mode"] == "peak_off_peak", f"{where}.time_of_day.mode must be 'peak_off_peak'")
        for k in ("peak_multiplier", "off_peak_multiplier"):
            _req(_is_num(tod[k]) and float(tod[k]) >= 0.0, f"{where}.time_of_day.{k} must be non-negative")
        wins = tod.get("off_peak_utc_windows", [])
        _req(isinstance(wins, list), f"{where}.time_of_day.off_peak_utc_windows must be a list")
        for i, w in enumerate(wins):
            _check_keys(w, {"start", "end"}, f"{where}.time_of_day.off_peak_utc_windows[{i}]", {"start", "end"})
            for k in ("start", "end"):
                _req(isinstance(w[k], str) and len(w[k]) == 5 and w[k][2] == ":", f"{where}.time_of_day window {k} must be HH:MM")
                try:
                    hh, mm = int(w[k][:2]), int(w[k][3:])
                except Exception:
                    raise PricingError(f"{where}.time_of_day window {k} must be HH:MM")
                _req(0 <= hh <= 23 and 0 <= mm <= 59, f"{where}.time_of_day window {k} out of range")
        _req(tod.get("missing_timestamp_behavior", "unavailable") in ("unavailable", "peak"), f"{where}.time_of_day.missing_timestamp_behavior invalid")
    fee = entry.get("provider_fee") or {"percent": 0.0, "fixed_usd": 0.0, "per_request_usd": 0.0}
    _check_keys(fee, {"percent", "fixed_usd", "per_request_usd"}, f"{where}.provider_fee")
    for k, v in fee.items():
        _req(_is_num(v) and float(v) >= 0.0, f"{where}.provider_fee.{k} must be non-negative")
    discounts = entry.get("discounts", [])
    _req(isinstance(discounts, list), f"{where}.discounts must be a list")
    seen = set()
    for i, disc in enumerate(discounts):
        _validate_discount(disc, f"{where}.discounts[{i}]")
        _req(disc["id"] not in seen, f"{where}.discounts duplicate id {disc['id']!r}")
        seen.add(disc["id"])


class PricingRegistry:
    def __init__(self, entries: list[dict[str, Any]], registry_versions: dict[str, str], files: list[str] | None = None):
        self.entries = entries
        self.by_id = {e["id"]: e for e in entries}
        self.registry_versions = registry_versions
        self.files = files or []

    @classmethod
    def from_files(cls, paths: list[str | Path]) -> "PricingRegistry":
        entries: list[dict[str, Any]] = []
        versions: dict[str, str] = {}
        used_ids: set[str] = set()
        files: list[str] = []
        for path in paths:
            p = Path(path)
            if not p.is_file():
                raise PricingError(f"pricing registry file not found: {p}")
            import json
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                raise PricingError(f"cannot parse pricing registry {p}: {e}") from e
            _check_keys(doc, {"schema_version", "registry_version", "description", "currency", "entries"}, "pricing registry",
                        {"schema_version", "registry_version", "currency", "entries"})
            _req(doc["schema_version"] == PRICING_SCHEMA, f"pricing registry schema_version must be {PRICING_SCHEMA!r}")
            _req(isinstance(doc["registry_version"], str) and doc["registry_version"].strip() != "", "registry_version required")
            _req(isinstance(doc.get("currency"), str) and doc["currency"].strip() != "", "registry currency required")
            _req(isinstance(doc["entries"], list) and len(doc["entries"]) > 0, "registry entries must be non-empty list")
            for i, entry in enumerate(doc["entries"]):
                validate_entry(entry, f"{p.name}.entries[{i}]")
                _req(entry["id"] not in used_ids, f"duplicate pricing entry id {entry['id']!r}")
                used_ids.add(entry["id"])
                entries.append(entry)
                versions[entry["id"]] = doc["registry_version"]
            files.append(str(p))
        return cls(entries, versions, files)

    def version_for(self, entry_id: str) -> str:
        return self.registry_versions.get(entry_id, "unknown")

    def entry(self, entry_id: str) -> dict[str, Any]:
        if entry_id not in self.by_id:
            raise PricingError(f"pricing entry not found: {entry_id!r}")
        return self.by_id[entry_id]

    def list_entries(self) -> list[dict[str, Any]]:
        return [{
            "id": e["id"], "name": e.get("name", ""), "status": e["status"], "provider": e["provider"], "route": e["route"],
            "model": e["model"], "model_revision": e["model_revision"], "currency": e["currency"],
            "pricing_version": self.version_for(e["id"]), "verified": e["status"] == "verified",
            "base_rates": e["base_rates"], "reasoning_billing": e["reasoning_billing"],
            "long_context": e.get("long_context") is not None, "tiered_rates": len(e.get("tiered_rates", [])),
            "time_of_day": e.get("time_of_day") is not None, "discounts": len(e.get("discounts", [])),
        } for e in self.entries]

    def lookup(self, provider: str | None, route: str | None, model: str | None, model_revision: str | None, *,
               entry_id: str | None = None, timestamp_utc: Any = None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        if entry_id:
            if entry_id not in self.by_id:
                return None, {"status": "unavailable", "reason": f"pricing_entry_not_found:{entry_id}"}
            return self.by_id[entry_id], {"status": "selected", "reason": "explicit_entry_id"}
        if not all(isinstance(x, str) and x for x in (provider, route, model, model_revision)):
            return None, {"status": "unavailable", "reason": "incomplete_provider_route_model_revision_for_pricing_lookup"}
        matches = [e for e in self.entries if e["provider"] == provider and e["route"] == route and e["model"] == model and e["model_revision"] == model_revision]
        if timestamp_utc is not None:
            try:
                dt = _parse_ts(timestamp_utc, "lookup.timestamp_utc")
                active = []
                for e in matches:
                    ok = True
                    if e.get("effective_from") is not None and dt < _parse_ts(e["effective_from"], "effective_from"):
                        ok = False
                    if e.get("effective_to") is not None and dt > _parse_ts(e["effective_to"], "effective_to"):
                        ok = False
                    if ok:
                        active.append(e)
                matches = active
            except PricingError:
                return None, {"status": "unavailable", "reason": "invalid_lookup_timestamp"}
        if not matches:
            return None, {"status": "unavailable", "reason": "no_matching_pricing_entry"}
        if len(matches) > 1:
            return None, {"status": "ambiguous", "reason": "multiple_matching_pricing_entries", "matching_ids": [e["id"] for e in matches]}
        return matches[0], {"status": "matched", "reason": "provider_route_model_revision"}

    def calculate(self, entry_or_id: str | dict[str, Any], token_usage: dict[str, Any], *, billing_context: dict[str, Any] | None = None,
                  semantics: dict[str, Any] | None = None, already_normalized: bool = False) -> dict[str, Any]:
        if isinstance(entry_or_id, str):
            entry = self.entry(entry_or_id)
        else:
            entry = entry_or_id
            if entry.get("id") not in self.by_id:
                validate_entry(entry)
        version = self.version_for(entry["id"]) if entry["id"] in self.registry_versions else "unregistered-entry"
        if already_normalized:
            norm = token_usage
        else:
            norm = normalize_token_usage(token_usage, semantics)
        return calculate_token_cost(entry, norm, billing_context=billing_context, registry_version=version)


# ------------------------------------------------------------------------------------------------
# Token normalization (double-count prevention)
# ------------------------------------------------------------------------------------------------
def _int_or_none(value: Any, where: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise PricingError(f"{where}: expected integer token count, got {value!r}")
    if value < 0:
        raise PricingError(f"{where}: token count must be non-negative")
    return value


def normalize_token_usage(raw: Any, semantics: dict[str, Any] | None = None) -> dict[str, Any]:
    """Canonicalize token usage with explicit overlap semantics to prevent double counting.

    Canonical output decomposition:
      fresh_input_tokens      non-cached input tokens
      cached_input_tokens     input tokens served from cache
      cache_write_tokens      tokens written to cache (separate from input total)
      output_tokens           visible output tokens EXCLUDING reasoning tokens
      reasoning_tokens        reasoning tokens kept separate from visible output
      computed_total_tokens   fresh + cached + visible_output + reasoning (matches engine ledger)
      billable_tokens         fresh + cached + cache_write + visible_output + reasoning (pricing basis)
    Flags:
      input_includes_cached (raw input total includes cached tokens; subtract to get fresh)
      output_includes_reasoning (raw output total includes reasoning tokens; subtract to get visible)
      cache_write_included_in_input (raw input total includes cache-write tokens; subtract from fresh)
    """
    if raw is None:
        return {
            "schema_version": TOKEN_SCHEMA, "status": "unavailable", "reason": "no_token_usage_reported",
            "fresh_input_tokens": None, "cached_input_tokens": None, "cache_write_tokens": None,
            "output_tokens": None, "reasoning_tokens": None, "computed_total_tokens": None, "billable_tokens": None,
            "reported_total_tokens": None, "double_count_guard": None,
        }
    if not isinstance(raw, dict):
        raise PricingError("token usage must be an object")
    sem = dict(semantics or {})
    for k in ("input_includes_cached", "output_includes_reasoning", "cache_write_included_in_input"):
        if k in sem:
            _req(isinstance(sem[k], bool), f"token semantics {k} must be boolean")
    flags = {
        "input_includes_cached": bool(sem.get("input_includes_cached", False)),
        "output_includes_reasoning": bool(sem.get("output_includes_reasoning", False)),
        "cache_write_included_in_input": bool(sem.get("cache_write_included_in_input", False)),
    }

    def pick(names: list[str]) -> Any:
        for n in names:
            if n in raw and raw[n] is not None:
                return raw[n]
        return None

    canonical_fresh = pick(["fresh_input_tokens", "freshInputTokens"])
    raw_input = pick(["input_tokens", "prompt_tokens", "inputTokens", "raw_input_tokens"])
    raw_cached = _int_or_none(pick(["cached_input_tokens", "cached_tokens", "cache_read_input_tokens", "cache_read_tokens", "cachedInputTokens", "cacheReadTokens"]), "cached_input_tokens")
    raw_cache_write = _int_or_none(pick(["cache_write_tokens", "cache_creation_input_tokens", "cacheWriteTokens", "cache_write"]), "cache_write_tokens")
    raw_output = _int_or_none(pick(["output_tokens", "completion_tokens", "outputTokens"]), "output_tokens")
    raw_reasoning = _int_or_none(pick(["reasoning_tokens", "completion_reasoning_tokens", "reasoningTokens"]), "reasoning_tokens")
    reported_total = _int_or_none(pick(["reported_total_tokens", "total_tokens", "totalTokens"]), "reported_total_tokens")
    is_canonical = canonical_fresh is not None
    if is_canonical:
        fresh_base = _int_or_none(canonical_fresh, "fresh_input_tokens")
        semantics_source = "canonical_fields"
        # canonical fields are already non-overlapping by definition; explicit flags may still be provided
        if any(flags.values()):
            semantics_source = "canonical_fields_with_explicit_flags"
        raw_input_for_display = raw_input if raw_input is not None else fresh_base
    else:
        fresh_base = _int_or_none(raw_input, "input_tokens")
        semantics_source = "explicit_semantics" if semantics is not None else "default_false_flags_unverified"

    adjustments = {}
    # fresh input: subtract cached / cache-write if raw input total included them
    fresh = fresh_base
    if fresh is not None:
        if flags["input_includes_cached"] and not is_canonical:
            if raw_cached is None:
                fresh = None
                adjustments["fresh_input"] = "unknown_cached_tokens"
            else:
                adj = raw_cached
                fresh = max(0, fresh - adj)
                adjustments["fresh_input_subtracted_cached"] = adj
        if flags["cache_write_included_in_input"] and not is_canonical:
            if raw_cache_write is None:
                fresh = None
                adjustments["fresh_input_cache_write"] = "unknown_cache_write_tokens"
            else:
                adj = raw_cache_write
                fresh = max(0, fresh - adj)
                adjustments["fresh_input_subtracted_cache_write"] = adj

    cached = raw_cached
    cache_write = raw_cache_write
    visible_output = raw_output
    reasoning = raw_reasoning
    if flags["output_includes_reasoning"] and not is_canonical:
        if raw_output is None or raw_reasoning is None:
            visible_output = None
            adjustments["output_visible"] = "unknown_reasoning_tokens"
        else:
            adj = min(raw_output, raw_reasoning)
            visible_output = raw_output - adj
            adjustments["output_subtracted_reasoning"] = adj

    computed_total = None
    if all(x is not None for x in (fresh, cached, visible_output, reasoning)):
        computed_total = fresh + cached + visible_output + reasoning
    billable = None
    if all(x is not None for x in (fresh, cached, cache_write, visible_output, reasoning)):
        billable = fresh + cached + cache_write + visible_output + reasoning
    consistent = None
    if computed_total is not None and reported_total is not None:
        consistent = computed_total == reported_total
    status = "ok" if all(x is not None for x in (fresh, cached, cache_write, visible_output, reasoning)) else "partial"
    return {
        "schema_version": TOKEN_SCHEMA,
        "status": status,
        "reason": None if status == "ok" else "one_or_more_token_fields_unavailable",
        "fresh_input_tokens": fresh,
        "cached_input_tokens": cached,
        "cache_write_tokens": cache_write,
        "output_tokens": visible_output,
        "reasoning_tokens": reasoning,
        "computed_total_tokens": computed_total,
        "billable_tokens": billable,
        "reported_total_tokens": reported_total,
        "reported_total_matches_computed": consistent,
        "double_count_guard": {
            "semantics_source": semantics_source,
            **flags,
            "adjustments": adjustments,
            "canonical_is_non_overlapping": True,
            "raw_tokens": {k: v for k, v in raw.items() if isinstance(v, (int, float)) or v is None},
        },
    }


# ------------------------------------------------------------------------------------------------
# Cost calculation
# ------------------------------------------------------------------------------------------------
def _unavailable(entry: dict[str, Any], registry_version: str | None, reason: str, **extra: Any) -> dict[str, Any]:
    return {
        "schema_version": COST_SCHEMA, "status": "unavailable", "reason": reason,
        "pricing_entry_id": entry.get("id"), "pricing_version": registry_version or "unknown",
        "pricing_status": entry.get("status"), "price_verified": entry.get("status") == "verified",
        "currency": entry.get("currency"),
        "calculated_cost_usd": None, "calculated_cost_decimal": None,
        "calculated_cost_source": "independent_calculation_unavailable", **extra,
    }


def format_decimal(value: Decimal) -> str:
    q = value.quantize(Decimal("0.000000000001"), rounding=ROUND_HALF_UP)
    norm = format(q, "f")
    if "." in norm:
        norm = norm.rstrip("0").rstrip(".")
    return norm or "0"


def calculate_token_cost(entry: dict[str, Any], normalized: dict[str, Any], *, billing_context: dict[str, Any] | None = None,
                         registry_version: str | None = None) -> dict[str, Any]:
    """Calculate independent cost from a validated entry and normalized canonical tokens."""
    if not isinstance(normalized, dict) or normalized.get("status") != "ok":
        return _unavailable(entry, registry_version, "token_usage_unavailable")
    required = ("fresh_input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")
    if any(not isinstance(normalized.get(k), int) or isinstance(normalized.get(k), bool) for k in required):
        return _unavailable(entry, registry_version, "canonical_token_fields_unavailable")
    ctx = dict(billing_context or {})
    currency = entry["currency"]
    if ctx.get("currency") is not None and ctx["currency"] != currency:
        return _unavailable(entry, registry_version, "currency_mismatch", requested_currency=ctx["currency"], pricing_currency=currency)
    now = None
    if ctx.get("timestamp_utc") is not None:
        try:
            now = _parse_ts(ctx["timestamp_utc"], "billing_context.timestamp_utc")
        except PricingError as e:
            return _unavailable(entry, registry_version, f"invalid_timestamp:{e}")
    for k in ("effective_from", "effective_to"):
        if entry.get(k) is not None:
            if now is None:
                return _unavailable(entry, registry_version, f"missing_timestamp_for_effective_dates")
            bound = _parse_ts(entry[k], f"entry.{k}")
            if k == "effective_from" and now < bound:
                return _unavailable(entry, registry_version, "before_effective_from")
            if k == "effective_to" and now > bound:
                return _unavailable(entry, registry_version, "after_effective_to")
    fresh = normalized["fresh_input_tokens"]
    cached = normalized["cached_input_tokens"]
    cache_write = normalized["cache_write_tokens"]
    output = normalized["output_tokens"]
    reasoning = normalized["reasoning_tokens"]
    input_total = fresh + cached + cache_write

    # Long-context rate card override
    rates = dict(entry["base_rates"])
    reasoning_billing = dict(entry["reasoning_billing"])
    long_context_applied = False
    lc = entry.get("long_context")
    if lc is not None and input_total >= int(lc["threshold_input_tokens"]):
        rates.update(lc["rates"])
        if lc.get("reasoning_billing") is not None:
            reasoning_billing = dict(lc["reasoning_billing"])
        long_context_applied = True

    # Tiered rates selected by cumulative period tokens before this request
    tier_info = None
    tier_multiplier = Decimal("1")
    tiers = entry.get("tiered_rates") or []
    if tiers:
        period_before = ctx.get("period_tokens_before", 0)
        if not _is_int(period_before) or period_before < 0:
            return _unavailable(entry, registry_version, "invalid_period_tokens_before")
        chosen = None
        for t in tiers:
            if period_before >= t["from_tokens"] and (t["to_tokens"] is None or period_before < t["to_tokens"]):
                chosen = t
                break
        if chosen is None:
            return _unavailable(entry, registry_version, "no_matching_volume_tier")
        if chosen.get("rates"):
            rates.update(chosen["rates"])
        if chosen.get("multiplier") is not None:
            tier_multiplier = _d(chosen["multiplier"], "tier.multiplier")
        tier_info = {"id": chosen["id"], "from_tokens": chosen["from_tokens"], "to_tokens": chosen["to_tokens"], "multiplier": float(tier_multiplier)}

    # Peak/off-peak time-of-day multiplier
    time_info = None
    time_multiplier = Decimal("1")
    tod = entry.get("time_of_day")
    if tod is not None:
        if now is None:
            if tod.get("missing_timestamp_behavior", "unavailable") == "peak":
                window = "peak"
                time_info = {"window": window, "multiplier": float(_d(tod["peak_multiplier"])), "assumption": "missing_timestamp_defaulted_to_peak"}
                time_multiplier = _d(tod["peak_multiplier"])
            else:
                return _unavailable(entry, registry_version, "missing_timestamp_for_time_of_day")
        else:
            minutes = now.hour * 60 + now.minute
            off = False
            for w in tod.get("off_peak_utc_windows", []):
                sh, sm = int(w["start"][:2]), int(w["start"][3:])
                eh, em = int(w["end"][:2]), int(w["end"][3:])
                s, e = sh * 60 + sm, eh * 60 + em
                if s <= e:
                    if s <= minutes < e:
                        off = True
                else:
                    if minutes >= s or minutes < e:
                        off = True
            window = "off_peak" if off else "peak"
            mult = _d(tod["off_peak_multiplier"] if off else tod["peak_multiplier"])
            time_multiplier = mult
            time_info = {"window": window, "multiplier": float(mult)}
    try:
        d_fresh, d_cached, d_cw = _d(rates["fresh_input"]), _d(rates["cached_input"]), _d(rates["cache_write"])
        d_out = _d(rates["output"])
        M = Decimal("1000000")
        fresh_cost = _d(fresh) * d_fresh / M
        cached_cost = _d(cached) * d_cached / M
        cw_cost = _d(cache_write) * d_cw / M
        out_cost = _d(output) * d_out / M
        mode = reasoning_billing["mode"]
        if mode in ("output_rate", "included_in_output"):
            reasoning_rate = d_out
            reasoning_cost = _d(reasoning) * reasoning_rate / M
        elif mode == "separate_rate":
            if reasoning_billing.get("rate_per_million") is None:
                return _unavailable(entry, registry_version, "reasoning_separate_rate_missing")
            reasoning_rate = _d(reasoning_billing["rate_per_million"])
            reasoning_cost = _d(reasoning) * reasoning_rate / M
        elif mode == "not_billed":
            reasoning_rate = Decimal("0")
            reasoning_cost = Decimal("0")
        else:
            return _unavailable(entry, registry_version, f"unsupported_reasoning_mode:{mode}")
        base_token_charges = fresh_cost + cached_cost + cw_cost + out_cost + reasoning_cost
        combined_multiplier = tier_multiplier * time_multiplier
        inference_subtotal = base_token_charges * combined_multiplier
    except PricingError as e:
        return _unavailable(entry, registry_version, f"pricing_calculation_error:{e}")

    # Discounts and promotional adjustments (applied in declared order to inference subtotal)
    active_discounts = entry.get("discounts") or []
    applied_discounts = []
    discounted_inference = inference_subtotal
    for disc in active_discounts:
        has_bounds = disc.get("effective_from") is not None or disc.get("effective_to") is not None
        if has_bounds and now is None:
            return _unavailable(entry, registry_version, "missing_timestamp_for_discount_eligibility")
        if has_bounds:
            if disc.get("effective_from") is not None and now < _parse_ts(disc["effective_from"], "discount.effective_from"):
                continue
            if disc.get("effective_to") is not None and now > _parse_ts(disc["effective_to"], "discount.effective_to"):
                continue
        if disc["type"] == "percent":
            amount = discounted_inference * _d(disc["value"]) / Decimal("100")
        else:
            amount = min(discounted_inference, _d(disc["value"]))
        amount = max(Decimal("0"), amount)
        discounted_inference -= amount
        applied_discounts.append({
            "id": disc["id"], "category": disc["category"], "type": disc["type"], "value": float(disc["value"]),
            "status": disc.get("status", "synthetic_fixture"), "amount_usd": float(amount),
        })

    fee = entry.get("provider_fee") or {"percent": 0.0, "fixed_usd": 0.0, "per_request_usd": 0.0}
    try:
        fee_percent = discounted_inference * _d(fee.get("percent", 0)) / Decimal("100")
        fee_fixed = _d(fee.get("fixed_usd", 0))
        fee_per_req = _d(fee.get("per_request_usd", 0))
        fee_total = fee_percent + fee_fixed + fee_per_req
        total = discounted_inference + fee_total
    except PricingError as e:
        return _unavailable(entry, registry_version, f"fee_calculation_error:{e}")
    total = max(Decimal("0"), total)
    total_str = format_decimal(total)
    return {
        "schema_version": COST_SCHEMA,
        "status": "ok",
        "reason": None,
        "pricing_entry_id": entry["id"],
        "pricing_version": registry_version or "unregistered-entry",
        "pricing_status": entry["status"],
        "price_verified": entry["status"] == "verified",
        "currency": currency,
        "rates_used": {k: float(v) for k, v in rates.items()},
        "reasoning_billing": {"mode": mode, "rate_per_million": float(reasoning_rate) if mode != "not_billed" else 0.0},
        "long_context_applied": long_context_applied,
        "tier": tier_info,
        "time_of_day": time_info,
        "multipliers": {"tier": float(tier_multiplier), "time_of_day": float(time_multiplier), "combined": float(combined_multiplier)},
        "token_charges": {
            "fresh_input_usd": float(fresh_cost), "cached_input_usd": float(cached_cost),
            "cache_write_usd": float(cw_cost), "output_usd": float(out_cost),
            "reasoning_usd": float(reasoning_cost), "base_token_charges_usd": float(base_token_charges),
            "inference_subtotal_usd": float(inference_subtotal), "discounted_inference_usd": float(discounted_inference),
        },
        "discounts_applied": applied_discounts,
        "provider_fee": {
            "percent_amount_usd": float(fee_percent), "fixed_usd": float(fee_fixed),
            "per_request_usd": float(fee_per_req), "total_usd": float(fee_total),
        },
        "calculated_cost_usd": float(total),
        "calculated_cost_decimal": total_str,
        "calculated_cost_source": "independent_calculation",
        "pricing_status_note": "synthetic/unverified pricing fixture" if entry["status"] != "verified" else "verified",
    }


def default_lab_mock_registry_path(econ_root: Path) -> Path:
    return econ_root / "pricing" / "lab-mock-synthetic-v1.json"


def load_registry_for_scenario(scenario_path: str | Path, scenario: dict[str, Any]) -> PricingRegistry:
    """Load the pricing registry referenced by a subscription scenario (relative to its file)."""
    rel = scenario.get("pricing_registry")
    if rel:
        base = Path(scenario_path).resolve().parent
        p = (base / rel).resolve()
        return PricingRegistry.from_files([p])
    data_root = Path(__file__).resolve().parents[2] / "economics"
    return PricingRegistry.from_files([default_lab_mock_registry_path(data_root)])
