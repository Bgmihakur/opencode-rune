"""INR-denominated accounting and cumulative spend ledger for ATH-ELIA-IEF-Phase-02 (Velona).

All calculations are local, deterministic and independent of provider claims. Rates must be
supplied explicitly in experiment ``accounting`` configuration; unknown cached-input or
reasoning rates are never invented as discounts - they are charged conservatively and the
assumption is recorded. Provider wallet-deduction reconciliation uses optional explicit
before/after balance evidence; absence is reported as unavailable rather than assumed.
"""
from __future__ import annotations

import json
import math
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from ..util import atomic_write_json, read_json

CURRENCY = "INR"
LEDGER_SCHEMA = "athelia.velona.ledger.v1"
COST_SCHEMA = "athelia.velona.cost.v1"
ESTIMATE_SCHEMA = "athelia.velona.estimate.v1"
RECON_SCHEMA = "athelia.velona.reconciliation.v1"
MICRO = Decimal("0.000001")
MINIMUM_CHARGE_INR = Decimal("0.01")  # Velona docs: minimum charge for a call is 1 paise


class InrAccountingError(ValueError):
    pass


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _d(v: Any) -> Decimal:
    if isinstance(v, Decimal):
        return v
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise InrAccountingError(f"expected number, got {v!r}")
    try:
        return Decimal(str(v))
    except Exception as e:
        raise InrAccountingError(f"invalid decimal {v!r}") from e


def _round_micro(v: Decimal) -> Decimal:
    return v.quantize(MICRO, rounding=ROUND_HALF_UP)


def _ceil_micro(v: Decimal) -> Decimal:
    return v.quantize(MICRO, rounding=ROUND_CEILING)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def estimate_input_tokens_upper_bound(body: Any, *, overhead_fixed: int = 512, overhead_per_message: int = 48,
                                      overhead_per_tool: int = 64) -> dict[str, Any]:
    """Defensible pre-dispatch *upper-bound style* input reservation (never called exact tokenizer).

    A byte-level tokenizer cannot emit more tokens than input bytes when each token spans at least
    one UTF-8 byte; chat-template/tool-schema special tokens are bounded by an explicit conservative
    overhead assumption included below. This is intentionally much more conservative than chars/4
    and is still disclosed as an upper-bound heuristic because provider tokenizer/template behavior
    has not been verified offline. Output limits are additionally enforced by the proxy.
    """
    if overhead_fixed < 0 or overhead_per_message < 0 or overhead_per_tool < 0:
        raise InrAccountingError("overhead bounds must be non-negative")
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    nbytes = len(text.encode("utf-8"))
    messages = body.get("messages") if isinstance(body, dict) and isinstance(body.get("messages"), list) else []
    tools = body.get("tools") if isinstance(body, dict) and isinstance(body.get("tools"), list) else []
    overhead = int(overhead_fixed) + int(overhead_per_message) * len(messages) + int(overhead_per_tool) * len(tools)
    upper_tokens = max(0, nbytes + overhead)
    return {
        "method": "utf8_byte_upper_bound_plus_explicit_template_tool_overhead_assumption",
        "request_utf8_bytes": nbytes,
        "message_count": len(messages),
        "tool_count": len(tools),
        "overhead_fixed_tokens": int(overhead_fixed),
        "overhead_per_message_tokens": int(overhead_per_message),
        "overhead_per_tool_tokens": int(overhead_per_tool),
        "template_tool_overhead_tokens": overhead,
        "estimated_input_tokens": upper_tokens,
        "includes_system_prompts_tools_history": True,
        "note": "Conservative reservation upper-bound style, NOT a provider-verified tokenizer count. Upstream billing semantics/template overhead can differ; residual billing uncertainty is disclosed and enforced with output caps + cumulative ledger stop conditions.",
    }


def _limits(accounting: dict[str, Any]) -> dict[str, Any]:
    lim = accounting.get("limits")
    if not isinstance(lim, dict):
        raise InrAccountingError("accounting.limits must be an object")
    for k in ("wallet_balance_inr", "max_cumulative_spend_inr", "max_per_request_inr", "stop_buffer_inr"):
        if not _is_num(lim.get(k)) or float(lim[k]) < 0:
            raise InrAccountingError(f"accounting.limits.{k} must be a non-negative number")
    if float(lim["max_cumulative_spend_inr"]) > float(lim["wallet_balance_inr"]):
        raise InrAccountingError("accounting.limits.max_cumulative_spend_inr cannot exceed wallet_balance_inr")
    if float(lim["stop_buffer_inr"]) >= float(lim["max_cumulative_spend_inr"]):
        raise InrAccountingError("accounting.limits.stop_buffer_inr must be smaller than max_cumulative_spend_inr")
    return lim


def estimate_request_cost_inr(body: dict[str, Any], accounting: dict[str, Any]) -> dict[str, Any]:
    """Worst-case pre-dispatch INR reservation for one chat completion request."""
    if not isinstance(body, dict):
        raise InrAccountingError("request body must be an object")
    rates = accounting.get("rates_per_million_tokens") or {}
    input_rate = _d(rates["input"])
    output_rate = _d(rates["output"])
    lim = _limits(accounting)
    default_out = int(lim.get("default_max_output_tokens", 512))
    cap = int(lim.get("max_output_tokens_per_request", 2048))
    req_out = body.get("max_tokens")
    if req_out is None:
        req_out = body.get("max_completion_tokens")
    if req_out is not None and (not _is_int(req_out) or req_out <= 0):
        raise InrAccountingError("max_tokens/max_completion_tokens must be a positive integer")
    requested_output = int(req_out) if req_out is not None else default_out
    input_est = estimate_input_tokens_upper_bound(
        body,
        overhead_fixed=int(lim.get("input_upper_bound_overhead_fixed_tokens", 512)),
        overhead_per_message=int(lim.get("input_upper_bound_overhead_per_message", 48)),
        overhead_per_tool=int(lim.get("input_upper_bound_overhead_per_tool", 64)),
    )
    input_tokens = input_est["estimated_input_tokens"]
    input_cost = Decimal(input_tokens) * input_rate / Decimal("1000000")
    output_cost = Decimal(requested_output) * output_rate / Decimal("1000000")
    raw_reservation = _ceil_micro(input_cost + output_cost)
    reservation = max(raw_reservation, MINIMUM_CHARGE_INR)
    return {
        "schema_version": ESTIMATE_SCHEMA,
        "currency": CURRENCY,
        "input_estimate": input_est,
        "requested_max_output_tokens": requested_output,
        "default_max_output_tokens": default_out,
        "max_output_tokens_per_request": cap,
        "output_tokens_exceed_cap": requested_output > cap,
        "output_tokens_missing_in_request": req_out is None,
        "rates_used": {"input_per_million_inr": float(input_rate), "output_per_million_inr": float(output_rate)},
        "estimated_input_cost_inr": float(_ceil_micro(input_cost)),
        "estimated_output_cost_inr": float(_ceil_micro(output_cost)),
        "minimum_charge_inr": float(MINIMUM_CHARGE_INR),
        "minimum_charge_applied": reservation == MINIMUM_CHARGE_INR and raw_reservation < MINIMUM_CHARGE_INR,
        "reservation_inr": float(reservation),
        "reservation_decimal": str(reservation),
        "basis": "conservative_pre_dispatch_upper_bound_style_not_provider_verified_tokenizer_or_quote_including_1_paise_minimum_call_charge",
        "billing_uncertainty_disclosed": True,
        "billing_uncertainty_note": "Reservation uses UTF-8 byte upper-bound style + explicit template/tool overhead assumptions and output cap; provider tokenizer/template/reasoning billing semantics remain unverified until qualification/wallet reconciliation.",
    }


def _extract_usage(usage: Any) -> dict[str, Any]:
    if not isinstance(usage, dict):
        return {"status": "missing_usage", "missing_fields": ["usage"], "usage_present": False}
    prompt = usage.get("prompt_tokens")
    if prompt is None:
        prompt = usage.get("input_tokens")
    completion = usage.get("completion_tokens")
    if completion is None:
        completion = usage.get("output_tokens")
    details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    cdetails = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    cached = details.get("cached_tokens", usage.get("cached_tokens", 0))
    reasoning = cdetails.get("reasoning_tokens", usage.get("reasoning_tokens", 0))
    missing = []
    if not _is_int(prompt) or prompt < 0:
        missing.append("prompt_tokens")
    if not _is_int(completion) or completion < 0:
        missing.append("completion_tokens")
    if cached is None:
        cached = 0
    if reasoning is None:
        reasoning = 0
    if not _is_int(cached) or cached < 0:
        missing.append("cached_tokens")
        cached = 0
    if not _is_int(reasoning) or reasoning < 0:
        missing.append("reasoning_tokens")
        reasoning = 0
    total = usage.get("total_tokens")
    fields = {
        "prompt_tokens": prompt if _is_int(prompt) else None,
        "completion_tokens": completion if _is_int(completion) else None,
        "cached_tokens": cached if _is_int(cached) else None,
        "reasoning_tokens": reasoning if _is_int(reasoning) else None,
        "total_tokens": total if _is_int(total) else None,
    }
    return {
        "status": "complete" if not missing else "incomplete_usage",
        "missing_fields": missing,
        "usage_present": bool(fields["prompt_tokens"] is not None or fields["completion_tokens"] is not None),
        **fields,
    }


def calculate_usage_cost_inr(usage: Any, accounting: dict[str, Any]) -> dict[str, Any]:
    """Independently calculate INR cost from provider-returned OpenAI-compatible usage."""
    rates = accounting.get("rates_per_million_tokens") or {}
    input_rate = _d(rates["input"])
    output_rate = _d(rates["output"])
    cached_rate_raw = rates.get("cached_input")
    cached_rate = None if cached_rate_raw is None else _d(cached_rate_raw)
    ext = _extract_usage(usage)
    if ext["status"] != "complete":
        return {
            "schema_version": COST_SCHEMA, "status": "unavailable", "reason": "usage_incomplete_or_missing",
            "currency": CURRENCY, "usage_fields": ext, "cost_inr": None, "cost_decimal": None,
            "assumptions": ["Conservative reservation must be used when usage is unavailable/incomplete."],
        }
    prompt = int(ext["prompt_tokens"])
    completion = int(ext["completion_tokens"])
    cached = int(ext["cached_tokens"])
    reasoning = int(ext["reasoning_tokens"])
    # Suspend on inconsistent usage instead of silently charging a guessed number.
    inconsistent = []
    if cached > prompt:
        inconsistent.append(f"cached_tokens({cached})_exceeds_prompt_tokens({prompt})")
    if ext.get("total_tokens") is not None and ext["total_tokens"] != prompt + completion:
        inconsistent.append(f"total_tokens({ext['total_tokens']})_differs_from_prompt_plus_completion({prompt + completion})")
    if reasoning > completion:
        inconsistent.append(f"reasoning_tokens({reasoning})_exceeds_completion_tokens({completion})")
    if inconsistent:
        return {
            "schema_version": COST_SCHEMA, "status": "unavailable", "reason": "inconsistent_usage",
            "currency": CURRENCY, "usage_fields": ext, "cost_inr": None, "cost_decimal": None,
            "inconsistencies": inconsistent, "assumptions": [],
        }
    fresh = prompt - cached
    # Unknown cached-input rate: charge at full input rate (never invent a discount).
    cached_rate_known = cached_rate is not None
    cached_rate_used = cached_rate if cached_rate is not None else input_rate
    # OpenAI-compatible completion_tokens normally already includes reasoning_tokens. Reasoning
    # is therefore NOT added again; it is only metadata. If a future gateway reports reasoning
    # outside completion, consistency checks/qualification must update this policy explicitly.
    output_billed = completion
    input_cost = Decimal(fresh) * input_rate / Decimal("1000000")
    cached_cost = Decimal(cached) * cached_rate_used / Decimal("1000000")
    output_cost = Decimal(output_billed) * output_rate / Decimal("1000000")
    raw_total = _round_micro(input_cost + cached_cost + output_cost)
    minimum_applied = raw_total < MINIMUM_CHARGE_INR
    total = max(raw_total, MINIMUM_CHARGE_INR)
    assumptions = []
    if cached_rate is None:
        assumptions.append("cached_input_rate_unknown_charged_at_input_rate_conservatively")
    if reasoning > 0:
        assumptions.append("reasoning_tokens_assumed_included_in_completion_tokens_not_double_counted")
    if minimum_applied:
        assumptions.append("minimum_charge_1_paise_per_call_applied_velona_docs")
    return {
        "schema_version": COST_SCHEMA,
        "status": "ok",
        "reason": None,
        "currency": CURRENCY,
        "rates_used": {
            "input_per_million_inr": float(input_rate),
            "output_per_million_inr": float(output_rate),
            "cached_input_per_million_inr": float(cached_rate) if cached_rate is not None else None,
        },
        "usage_fields": ext,
        "fresh_input_tokens": fresh,
        "cached_input_tokens": cached,
        "reasoning_tokens": reasoning,
        "output_tokens": completion,
        "output_billed_tokens": output_billed,
        "input_cost_inr": float(_round_micro(input_cost)),
        "cached_input_cost_inr": float(_round_micro(cached_cost)),
        "output_cost_inr": float(_round_micro(output_cost)),
        "raw_usage_cost_inr": float(raw_total),
        "minimum_charge_inr": float(MINIMUM_CHARGE_INR),
        "minimum_charge_applied": minimum_applied,
        "cost_inr": float(total),
        "cost_decimal": str(total),
        "assumptions": assumptions,
        "cached_input_rate_known": cached_rate_known,
        "pricing_source": accounting.get("pricing_source"),
        "price_verified": bool(accounting.get("price_verified", False)),
        "note": "Independent local INR calculation from provider-reported usage and supplied rate card; not a provider invoice.",
    }


class SpendLedger:
    """Cross-trial persistent cumulative INR spend ledger with reservations and hard stops.

    Pre-dispatch callers must call ``reserve`` before forwarding a request; after response they
    call ``settle``. If usage or upstream outcome is uncertain, settle conservatively at the full
    reservation and stop the campaign. All state transitions are locked with a sidecar lock file.
    """

    def __init__(self, path: str | Path, *, ceiling_inr: float | None = None, wallet_balance_inr: float | None = None,
                 stop_buffer_inr: float | None = None, max_per_request_inr: float | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_args = {
            "ceiling_inr": ceiling_inr, "wallet_balance_inr": wallet_balance_inr,
            "stop_buffer_inr": stop_buffer_inr, "max_per_request_inr": max_per_request_inr,
        }

    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def _lock(self, timeout: float = 8.0):
        deadline = time.time() + timeout
        fd = None
        while time.time() < deadline:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                break
            except FileExistsError:
                # Recover very old orphaned lock files only after a long timeout.
                try:
                    if time.time() - self.lock_path.stat().st_mtime > 60:
                        self.lock_path.unlink(missing_ok=True)
                        continue
                except Exception:
                    pass
                time.sleep(0.03)
        if fd is None:
            raise TimeoutError(f"timed out acquiring Velona spend ledger lock: {self.lock_path}")
        try:
            yield
        finally:
            try:
                os.close(fd)
            except Exception:
                pass
            try:
                self.lock_path.unlink(missing_ok=True)
            except Exception:
                pass

    def _fresh_doc(self) -> dict[str, Any]:
        a = self._init_args
        if a["ceiling_inr"] is None or a["wallet_balance_inr"] is None:
            raise InrAccountingError("ledger initialization requires ceiling_inr and wallet_balance_inr")
        if float(a["ceiling_inr"]) > float(a["wallet_balance_inr"]):
            raise InrAccountingError("ceiling_inr cannot exceed wallet_balance_inr")
        return {
            "schema_version": LEDGER_SCHEMA,
            "currency": CURRENCY,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "max_cumulative_spend_inr": float(a["ceiling_inr"]),
            "wallet_balance_inr": float(a["wallet_balance_inr"]),
            "stop_buffer_inr": float(a["stop_buffer_inr"] or 0.0),
            "max_per_request_inr": float(a["max_per_request_inr"]) if a["max_per_request_inr"] is not None else None,
            "stopped": False,
            "stop_reason": None,
            "entries": [],
            "rejections": [],
        }

    def _load_locked(self) -> dict[str, Any]:
        if not self.path.is_file():
            doc = self._fresh_doc()
            atomic_write_json(self.path, doc)
            return doc
        doc = read_json(self.path)
        if not isinstance(doc, dict) or doc.get("schema_version") != LEDGER_SCHEMA:
            raise InrAccountingError(f"invalid or unsupported Velona ledger file: {self.path}")
        # Allow tightening limits downward across trials, never silently relaxing stored limits.
        a = self._init_args
        if a["ceiling_inr"] is not None:
            doc["max_cumulative_spend_inr"] = min(float(doc.get("max_cumulative_spend_inr", a["ceiling_inr"])), float(a["ceiling_inr"]))
        if a["wallet_balance_inr"] is not None:
            doc["wallet_balance_inr"] = min(float(doc.get("wallet_balance_inr", a["wallet_balance_inr"])), float(a["wallet_balance_inr"]))
        if a["stop_buffer_inr"] is not None:
            doc["stop_buffer_inr"] = max(float(doc.get("stop_buffer_inr", 0.0)), float(a["stop_buffer_inr"]))
        if a["max_per_request_inr"] is not None:
            prev = doc.get("max_per_request_inr")
            doc["max_per_request_inr"] = float(a["max_per_request_inr"]) if prev is None else min(float(prev), float(a["max_per_request_inr"]))
        return doc

    @staticmethod
    def _summarize(doc: dict[str, Any]) -> dict[str, Any]:
        open_entries = [e for e in doc.get("entries", []) if e.get("status") == "open"]
        settled = [e for e in doc.get("entries", []) if e.get("status") == "settled"]
        unresolved = [e for e in doc.get("entries", []) if e.get("status") == "unresolved_conservative"]
        open_total = sum((_d(e.get("reservation_inr", 0)) for e in open_entries), Decimal("0"))
        settled_total = sum((_d(e.get("actual_inr", 0)) for e in settled), Decimal("0"))
        unresolved_total = sum((_d(e.get("unresolved_charge_inr", 0)) for e in unresolved), Decimal("0"))
        committed = settled_total + open_total + unresolved_total
        ceiling = _d(doc.get("max_cumulative_spend_inr", 0))
        buffer = _d(doc.get("stop_buffer_inr", 0))
        remaining = ceiling - committed
        return {
            "currency": CURRENCY,
            "ceiling_inr": float(ceiling),
            "wallet_balance_inr": float(doc.get("wallet_balance_inr", 0)),
            "stop_buffer_inr": float(buffer),
            "max_per_request_inr": doc.get("max_per_request_inr"),
            "settled_inr": float(_round_micro(settled_total)),
            "reserved_open_inr": float(_round_micro(open_total)),
            "unresolved_conservative_charge_inr": float(_round_micro(unresolved_total)),
            "committed_inr": float(_round_micro(committed)),
            "remaining_inr": float(_round_micro(remaining)),
            "remaining_to_buffer_inr": float(_round_micro(remaining - buffer)),
            "open_reservations": len(open_entries),
            "settled_requests": len(settled),
            "unresolved_requests": len(unresolved),
            "rejections": len(doc.get("rejections", [])),
            "stopped": bool(doc.get("stopped")),
            "stop_reason": doc.get("stop_reason"),
            "updated_at": doc.get("updated_at"),
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            return {"summary": self._summarize(doc), "entries": doc.get("entries", []), "rejections": doc.get("rejections", [])}

    def summary(self) -> dict[str, Any]:
        return self.snapshot()["summary"]

    def reserve(self, request_id: str, reservation_inr: float, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        reservation = _d(reservation_inr)
        if reservation < 0:
            raise InrAccountingError("reservation_inr must be non-negative")
        with self._lock():
            doc = self._load_locked()
            lim = _limits({"limits": {
                "wallet_balance_inr": doc["wallet_balance_inr"],
                "max_cumulative_spend_inr": doc["max_cumulative_spend_inr"],
                "max_per_request_inr": doc.get("max_per_request_inr") or 0.0,
                "stop_buffer_inr": doc.get("stop_buffer_inr", 0.0),
            }})
            summary = self._summarize(doc)
            reason = None
            if doc.get("stopped"):
                reason = f"ledger_stopped:{doc.get('stop_reason')}"
            elif doc.get("max_per_request_inr") is not None and reservation > _d(doc["max_per_request_inr"]):
                reason = "max_per_request_exceeded"
            elif len(doc.get("entries", [])) > 0 and any(e.get("status") == "open" for e in doc.get("entries", [])):
                reason = "concurrent_paid_request_limit_1"
            elif _d(summary["committed_inr"]) + reservation > _d(doc["max_cumulative_spend_inr"]) - _d(doc.get("stop_buffer_inr", 0)):
                reason = "cumulative_ceiling_or_stop_buffer_reached"
            if reason:
                doc.setdefault("rejections", []).append({
                    "request_id": request_id, "time": _now_iso(), "reason": reason,
                    "reservation_inr": float(_round_micro(reservation)), "committed_inr": summary["committed_inr"],
                    "ceiling_inr": float(doc["max_cumulative_spend_inr"]), "stop_buffer_inr": float(doc.get("stop_buffer_inr", 0)),
                })
                # Keep rejection history bounded on disk.
                doc["rejections"] = doc["rejections"][-500:]
                doc["updated_at"] = _now_iso()
                atomic_write_json(self.path, doc)
                return {"allowed": False, "reason": reason, "summary": self._summarize(doc), "entry": None}
            entry = {
                "request_id": request_id, "status": "open", "time_created": _now_iso(),
                "reservation_inr": float(_round_micro(reservation)), "actual_inr": None,
                "metadata": metadata if isinstance(metadata, dict) else {},
            }
            doc.setdefault("entries", []).append(entry)
            doc["updated_at"] = _now_iso()
            atomic_write_json(self.path, doc)
            return {"allowed": True, "reason": None, "summary": self._summarize(doc), "entry": entry}

    def settle(self, request_id: str, *, actual_inr: float | None = None, outcome: str = "success",
               reason: str | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            entry = next((e for e in doc.get("entries", []) if e.get("request_id") == request_id and e.get("status") == "open"), None)
            if entry is None:
                return {"ok": False, "reason": "open_reservation_not_found", "summary": self._summarize(doc)}
            entry["time_settled"] = _now_iso()
            entry["outcome"] = outcome
            if metadata:
                entry["settlement"] = metadata
            if actual_inr is None:
                # Conservative: usage unavailable or upstream error => charge full reservation and stop campaign.
                reservation = float(entry.get("reservation_inr", 0.0))
                entry["status"] = "unresolved_conservative"
                entry["unresolved_charge_inr"] = reservation
                entry["reason"] = reason or "usage_unavailable_or_upstream_error_conservative_charge"
                doc["stopped"] = True
                doc["stop_reason"] = f"conservative_unresolved_charge:{entry['reason']}"
            else:
                actual = _round_micro(_d(actual_inr))
                if actual < 0:
                    raise InrAccountingError("actual_inr must be non-negative")
                reservation = _d(entry.get("reservation_inr", 0.0))
                entry["status"] = "settled"
                entry["actual_inr"] = float(actual)
                entry["reason"] = reason
                if actual > reservation:
                    entry["over_reservation"] = True
                    entry["over_reservation_inr"] = float(_round_micro(actual - reservation))
                    # The pre-dispatch reservation was asserted as a conservative upper bound;
                    # actual cost above it means a billing/tokenizer assumption was violated.
                    # Stop conservatively until operator review.
                    doc["stopped"] = True
                    doc["stop_reason"] = "over_reservation_detected_billing_assumption_broken"
            doc["updated_at"] = _now_iso()
            summary = self._summarize(doc)
            ceiling = _d(doc["max_cumulative_spend_inr"])
            buffer = _d(doc.get("stop_buffer_inr", 0))
            committed = _d(summary["committed_inr"])
            if not doc.get("stopped"):
                if committed > ceiling:
                    doc["stopped"] = True
                    doc["stop_reason"] = "cumulative_ceiling_exceeded"
                elif committed >= ceiling - buffer:
                    doc["stopped"] = True
                    doc["stop_reason"] = "cumulative_ceiling_stop_buffer_reached"
            atomic_write_json(self.path, doc)
            return {"ok": True, "summary": self._summarize(doc), "entry": entry}

    def stop(self, reason: str) -> dict[str, Any]:
        with self._lock():
            doc = self._load_locked()
            doc["stopped"] = True
            doc["stop_reason"] = reason
            doc["updated_at"] = _now_iso()
            atomic_write_json(self.path, doc)
            return self._summarize(doc)


def summarize_ledger_doc(doc: Any) -> dict[str, Any] | None:
    """Return ledger summary from an in-memory ledger document (no file access)."""
    if not isinstance(doc, dict) or doc.get("schema_version") != LEDGER_SCHEMA:
        return None
    return SpendLedger._summarize(doc)


def reconcile_wallet(ledger_entries: list[dict[str, Any]], *, wallet_before_inr: float | None = None,
                     wallet_after_inr: float | None = None, tolerance_inr: float = 0.01) -> dict[str, Any]:
    """Reconcile independent calculated provider-usage cost against explicit wallet snapshots.

    Velona wallet deduction API support is not assumed. If the caller cannot supply observed
    before/after balances, reconciliation status is explicitly unavailable.
    """
    settled = [e for e in ledger_entries if isinstance(e, dict) and e.get("status") == "settled" and e.get("actual_inr") is not None]
    unresolved = [e for e in ledger_entries if isinstance(e, dict) and e.get("status") == "unresolved_conservative"]
    tokens = {"fresh_input_tokens": 0, "cached_input_tokens": 0, "reasoning_tokens": 0, "output_tokens": 0, "output_billed_tokens": 0}
    for e in settled:
        u = (e.get("settlement") or {}).get("usage_summary") if isinstance(e.get("settlement"), dict) else None
        # Fall back to recorded usage fields if compact summary absent.
        if isinstance(u, dict):
            for k in tokens:
                if _is_int(u.get(k)):
                    tokens[k] += int(u[k])
    cost = sum((_d(e.get("actual_inr", 0)) for e in settled), Decimal("0"))
    unresolved_total = sum((_d(e.get("unresolved_charge_inr", 0)) for e in unresolved), Decimal("0"))
    out: dict[str, Any] = {
        "schema_version": RECON_SCHEMA,
        "currency": CURRENCY,
        "settled_requests": len(settled),
        "unresolved_conservative_requests": len(unresolved),
        "provider_usage_calculated_cost_inr": float(_round_micro(cost)),
        "unresolved_conservative_charge_inr": float(_round_micro(unresolved_total)),
        "token_totals": tokens,
        "wallet_before_inr": float(wallet_before_inr) if _is_num(wallet_before_inr) else None,
        "wallet_after_inr": float(wallet_after_inr) if _is_num(wallet_after_inr) else None,
        "tolerance_inr": float(tolerance_inr),
        "note": "Wallet before/after balances are explicit external observations; no undocumented Velona wallet API is assumed.",
    }
    if not _is_num(wallet_before_inr) or not _is_num(wallet_after_inr):
        out.update({
            "status": "unavailable_no_wallet_statement",
            "reason": "wallet_before_inr_and_wallet_after_inr_not_supplied",
            "wallet_deduction_inr": None,
            "variance_inr": None,
            "reconciled": None,
        })
        return out
    deduction = _round_micro(_d(wallet_before_inr) - _d(wallet_after_inr))
    variance = _round_micro(deduction - cost)
    reconciled = abs(variance) <= _d(tolerance_inr)
    out.update({
        "status": "reconciled" if reconciled else "mismatch",
        "reason": None if reconciled else "wallet_deduction_differs_from_calculated_provider_usage_cost",
        "wallet_deduction_inr": float(deduction),
        "variance_inr": float(variance),
        "reconciled": reconciled,
    })
    return out


def accounting_defaults_for_velona() -> dict[str, Any]:
    """Founder-supplied Velona model-card rates; explicitly unverified quote status."""
    return {
        "currency": CURRENCY,
        "pricing_source": "founder_provided_velona_model_card_2026-12-16",
        "price_verified": False,
        "rates_per_million_tokens": {
            "input": 3.3670,
            "output": 43.5670,
            "cached_input": None,
            "cache_write": None,
        },
        "unknown_rate_policy": "conservative_cached_as_input_reasoning_as_output_or_completion_until_provider_evidence",
        "limits": {
            "wallet_balance_inr": 36.0,
            "max_cumulative_spend_inr": 2.0,
            "max_per_request_inr": 0.20,
            "stop_buffer_inr": 0.05,
            "default_max_output_tokens": 512,
            "max_output_tokens_per_request": 2048,
            "input_upper_bound_overhead_fixed_tokens": 512,
            "input_upper_bound_overhead_per_message": 48,
            "input_upper_bound_overhead_per_tool": 64,
            "initial_spending_target_inr": 0.50,
            "require_usage_reporting": True,
            "max_retries": 0,
            "max_concurrent_paid_requests": 1,
        },
    }
