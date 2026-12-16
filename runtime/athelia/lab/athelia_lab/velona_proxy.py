#!/usr/bin/env python3
"""Loopback Velona AI billing-guard proxy (ATH-ELIA-IEF-Phase-02).

The OpenCode engine is configured to talk to this loopback proxy with a dummy API key. The real
Velona credential is read only from the host environment by this process and is sent only in the
upstream Authorization header. It is never written to config, logs, ledger or results.

The proxy:
  - enforces conservative pre-dispatch INR cost reservations and cumulative ceilings;
  - never retries an upstream request and never performs automatic provider fallback;
  - forces the configured upstream Velona model id;
  - records actual provider usage, latency, request counts and independently calculated INR cost;
  - conservatively charges the full reservation and stops the ledger when usage is missing or an
    upstream error leaves billing uncertain.

It is NOT a general-purpose gateway and not a production router.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import uuid
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from athelia_lab.economics import inr  # noqa: E402


def _safe_model_fields(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "model_requested": body.get("model"),
        "stream_requested": bool(body.get("stream")),
        "max_tokens_requested": body.get("max_tokens") if body.get("max_tokens") is not None else body.get("max_completion_tokens"),
        "tool_count": len(body.get("tools") or []) if isinstance(body.get("tools"), list) else 0,
    }


def _extract_response_meta(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"model": None, "usage": None, "tool_calls_count": 0, "tool_names": [], "finish_reason": None}
    if not isinstance(obj, dict):
        return out
    out["model"] = obj.get("model")
    if isinstance(obj.get("usage"), dict):
        out["usage"] = obj["usage"]
    choices = obj.get("choices")
    if isinstance(choices, list):
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            if out["finish_reason"] is None and ch.get("finish_reason") is not None:
                out["finish_reason"] = ch.get("finish_reason")
            msg = ch.get("message") if isinstance(ch.get("message"), dict) else None
            delta = ch.get("delta") if isinstance(ch.get("delta"), dict) else None
            for holder in (msg, delta):
                if not isinstance(holder, dict):
                    continue
                tc = holder.get("tool_calls")
                if isinstance(tc, list):
                    for call in tc:
                        if not isinstance(call, dict):
                            continue
                        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                        name = fn.get("name")
                        if name and name not in out["tool_names"]:
                            out["tool_names"].append(name)
                    out["tool_calls_count"] = max(out["tool_calls_count"], len(tc))
    return out


class ProxyState:
    def __init__(self, config: dict[str, Any], api_key: str, local_token: str):
        if not local_token or len(local_token) < 16:
            raise ValueError("VELONA_PROXY_TOKEN must be a temporary per-trial token (>=16 chars)")
        self.config = config
        self.api_key = api_key
        self.local_token = local_token
        self.accounting = config["accounting"]
        lim = self.accounting["limits"]
        self.ledger = inr.SpendLedger(
            config["ledger_file"],
            ceiling_inr=float(lim["max_cumulative_spend_inr"]),
            wallet_balance_inr=float(lim["wallet_balance_inr"]),
            stop_buffer_inr=float(lim["stop_buffer_inr"]),
            max_per_request_inr=float(lim["max_per_request_inr"]),
        )
        self.event_log = Path(config["event_log"])
        self.event_log.parent.mkdir(parents=True, exist_ok=True)
        self._log_lock = threading.Lock()
        self.upstream_base_url = str(config["upstream_base_url"]).rstrip("/")
        self.upstream_model_id = str(config["upstream_model_id"])
        self.timeout_seconds = float(config.get("timeout_seconds", 180))
        self.inject_stream_usage = bool(config.get("inject_stream_options_include_usage", True))
        self._check_upstream()

    def _check_upstream(self) -> None:
        u = urlparse(self.upstream_base_url)
        if u.scheme not in ("https", "http") or not u.hostname:
            raise ValueError("upstream_base_url must be http(s) with host")
        loopback = u.hostname.lower() in ("127.0.0.1", "localhost", "::1")
        if u.scheme == "http" and not loopback:
            raise ValueError("http upstream_base_url is allowed only for loopback offline validation")
        if not loopback:
            if not (u.scheme == "https" and u.hostname.lower() == "velona.in" and u.path.rstrip("/") == "/v1"):
                raise ValueError("upstream_base_url must be the approved Velona OpenAI-compatible surface https://velona.in/v1 (native surface https://velona.in/gateway/v1 is not the OpenAI chat-completions adapter; loopback permitted only for offline tests)")
        self._u = u

    def log_event(self, event: dict[str, Any]) -> None:
        rec = {"ts": time.time(), "provider": "velona", "currency": inr.CURRENCY, **event}
        line = json.dumps(rec, ensure_ascii=False)
        with self._log_lock:
            with open(self.event_log, "a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()

    def upstream_target(self, suffix: str) -> tuple[str, int, str]:
        u = self._u
        host = u.hostname or ""
        port = u.port or (443 if u.scheme == "https" else 80)
        base_path = u.path.rstrip("/")
        return host, port, base_path + suffix

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "provider": "velona",
            "proxy": "loopback-billing-guard",
            "upstream_base_url": self.upstream_base_url,
            "upstream_model_id": self.upstream_model_id,
            "currency": inr.CURRENCY,
            "automatic_fallback": False,
            "upstream_retries": 0,
            "upstream_redirects_followed": False,
            "local_request_auth": "temporary_per_trial_bearer_token_required",
            "max_concurrent_paid_requests": 1,
            "ledger": self.ledger.summary(),
        }


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AtheliaVelonaGuard/1.0"

    @property
    def state(self) -> ProxyState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # never print request lines/headers
        return

    def _send_json(self, status: int, obj: Any) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(raw)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _openai_error(self, status: int, message: str, code: str, **extra: Any) -> None:
        self._send_json(status, {"error": {"message": message, "type": "velona_lab_guard", "code": code, **extra}})

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization") or ""
        expected = "Bearer " + self.state.local_token
        return hmac.compare_digest(auth, expected)

    def _sanitize_error_payload(self, raw: bytes) -> bytes:
        try:
            s = raw.decode("utf-8", errors="replace")
            if self.state.api_key:
                s = s.replace(self.state.api_key, "[REDACTED]")
            s = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", s)
            s = re.sub(r"(?i)(?:sk|key|token)[-_][A-Za-z0-9_-]{8,}", "[REDACTED]", s)
            return s.encode("utf-8")
        except Exception:
            return json.dumps({"error": {"message": "upstream error payload omitted", "type": "sanitized"}}).encode("utf-8")

    def do_GET(self) -> None:
        if not self._authorized():
            self._openai_error(401, "missing or invalid local proxy token", "local_auth_required")
            return
        if self.path.split("?", 1)[0] in ("/health", "/v1/health"):
            self._send_json(200, self.state.health())
        else:
            self._openai_error(404, "not found", "not_found")

    def do_POST(self) -> None:
        if not self._authorized():
            self._openai_error(401, "missing or invalid local proxy token", "local_auth_required")
            return
        clean_path = self.path.split("?", 1)[0]
        if clean_path not in ("/v1/chat/completions", "/chat/completions"):
            self._openai_error(404, "only /v1/chat/completions is supported by the lab Velona adapter", "unsupported_endpoint")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw_in = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw_in.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("request body must be a JSON object")
        except Exception as e:
            self._openai_error(400, f"invalid JSON request body: {type(e).__name__}", "invalid_request")
            return

        cfg = self.state.config
        lim = self.state.accounting["limits"]
        started = time.monotonic()
        request_id = "vlreq-" + uuid.uuid4().hex[:16]
        incoming = _safe_model_fields(body)
        modified: list[str] = []
        # Force configured upstream Velona model identifier (exact model identity).
        if body.get("model") != self.state.upstream_model_id:
            body["model"] = self.state.upstream_model_id
            modified.append("model_forced_to_upstream_model_id")
        # Bound output tokens for cost safety.
        req_out = body.get("max_tokens")
        if req_out is None:
            req_out = body.get("max_completion_tokens")
        cap = int(lim.get("max_output_tokens_per_request", 2048))
        default_out = int(lim.get("default_max_output_tokens", 512))
        if req_out is None:
            body["max_tokens"] = default_out
            modified.append("max_tokens_defaulted_for_cost_bound")
        elif isinstance(req_out, bool) or not isinstance(req_out, int) or req_out <= 0:
            self._openai_error(400, "max_tokens/max_completion_tokens must be a positive integer", "invalid_max_tokens")
            return
        elif req_out > cap:
            self._openai_error(400, f"requested output tokens {req_out} exceed lab per-request cap {cap}", "output_token_cap_exceeded")
            return
        is_stream = bool(body.get("stream"))
        if is_stream and self.state.inject_stream_usage:
            so = body.get("stream_options") if isinstance(body.get("stream_options"), dict) else {}
            if so.get("include_usage") is not True:
                so = dict(so)
                so["include_usage"] = True
                body["stream_options"] = so
                modified.append("stream_options_include_usage_injected")

        try:
            est = inr.estimate_request_cost_inr(body, self.state.accounting)
        except Exception as e:
            self._openai_error(400, f"cost estimation rejected request: {type(e).__name__}: {e}", "estimate_rejected")
            return
        reservation = float(est["reservation_inr"])
        req_meta = {
            **incoming, "upstream_model_id": self.state.upstream_model_id,
            "request_modified": modified, "estimate": est,
        }
        try:
            resv = self.state.ledger.reserve(request_id, reservation, metadata={k: req_meta[k] for k in ("model_requested", "upstream_model_id", "stream_requested", "max_tokens_requested", "tool_count", "request_modified")})
        except Exception as e:
            # Fail closed before dispatch if reservation ledger is unavailable/locked/corrupt.
            self.state.log_event({"event": "budget_ledger_unavailable", "request_id": request_id, "reason": type(e).__name__, "latency_ms": round((time.monotonic() - started) * 1000, 3)})
            self._openai_error(503, "Velona lab billing ledger unavailable; request refused before dispatch", "ledger_unavailable", request_id=request_id)
            return
        if not resv["allowed"]:
            self.state.log_event({"event": "budget_rejected", "request_id": request_id, **req_meta, "reservation_inr": reservation,
                                  "reason": resv["reason"], "ledger": resv["summary"], "latency_ms": round((time.monotonic() - started) * 1000, 3)})
            status = 402 if ("ceiling" in resv["reason"] or "max_per_request" in resv["reason"]) else (429 if "concurrent" in resv["reason"] else 503)
            self._openai_error(status,
                               f"Velona lab billing guard rejected request before dispatch: {resv['reason']}",
                               resv["reason"], request_id=request_id, reservation_inr=reservation, ledger=resv["summary"])
            return
        self.state.log_event({"event": "request_reserved", "request_id": request_id, **req_meta, "reservation_inr": reservation, "ledger": resv["summary"]})

        upstream_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        host, port, target = self.state.upstream_target("/chat/completions")
        url = ("https" if self.state._u.scheme == "https" else "http") + "://" + host + ":" + str(port) + target
        headers = {
            "Authorization": "Bearer " + self.state.api_key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if is_stream else "application/json",
            "User-Agent": "AtheliaLab-VelonaGuard/1.0",
        }
        conn = None
        resp = None
        try:
            if self.state._u.scheme == "https":
                conn = HTTPSConnection(host, port, timeout=self.state.timeout_seconds)
            else:
                conn = HTTPConnection(host, port, timeout=self.state.timeout_seconds)
            conn.request("POST", target, body=upstream_body, headers=headers)
            resp = conn.getresponse()
            upstream_status = int(resp.status)
            ctype = (resp.getheader("Content-Type") or "").lower()
            if upstream_status >= 300:
                err_body = self._sanitize_error_payload(resp.read(65536))
                self._finish_uncertain(request_id, req_meta, upstream_status, "upstream_http_error", f"http_{upstream_status}", started,
                                       extra={"upstream_status": upstream_status, "response_bytes": len(err_body),
                                              "redirects_followed": False})
                self.send_response(upstream_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(err_body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self.close_connection = True
                return

            # Stream if client requested stream AND upstream gave SSE; otherwise buffer JSON.
            if is_stream and "text/event-stream" in ctype:
                self._relay_stream(resp, request_id, req_meta, started, incoming, modified)
            else:
                raw_resp = resp.read()
                try:
                    obj = json.loads(raw_resp.decode("utf-8"))
                except Exception:
                    obj = None
                meta = _extract_response_meta(obj)
                # Settle/stop ledger before delivering the buffered response so subsequent requests
                # see the conservative outcome immediately (including invalid model identity/usage).
                self._finish_success(request_id, req_meta, started, incoming, modified, upstream_status, meta,
                                     response_bytes=len(raw_resp), response_streamed=False)
                self.send_response(upstream_status)
                self.send_header("Content-Type", resp.getheader("Content-Type") or "application/json")
                self.send_header("Content-Length", str(len(raw_resp)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(raw_resp)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self.close_connection = True
        except Exception as e:
            # No retries: any transport/protocol failure is settled conservatively and stops the ledger.
            self._finish_uncertain(request_id, req_meta, None, "upstream_exception", type(e).__name__, started,
                                   extra={"error_type": type(e).__name__})
            try:
                self._openai_error(502, f"Velona upstream request failed: {type(e).__name__}", "upstream_error", request_id=request_id)
            except Exception:
                pass
        finally:
            try:
                if resp is not None:
                    resp.close()
            except Exception:
                pass
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass

    def _relay_stream(self, resp: Any, request_id: str, req_meta: dict[str, Any], started: float,
                      incoming: dict[str, Any], modified: list[str]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        merged: dict[str, Any] = {"model": None, "usage": None, "tool_calls_count": 0, "tool_names": [], "finish_reason": None}
        chunks = 0
        stream_bytes = 0
        try:
            while True:
                line = resp.readline()
                if not line:
                    break
                stream_bytes += len(line)
                try:
                    self.wfile.write(line)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                s = line.decode("utf-8", errors="replace").strip()
                if not s.startswith("data:"):
                    continue
                data = s[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    chunks += 1
                    m = _extract_response_meta(obj)
                    if m["model"]:
                        merged["model"] = m["model"]
                    if isinstance(m["usage"], dict):
                        merged["usage"] = m["usage"]
                    if m["finish_reason"]:
                        merged["finish_reason"] = m["finish_reason"]
                    if m["tool_calls_count"]:
                        merged["tool_calls_count"] = max(merged["tool_calls_count"], m["tool_calls_count"])
                    for n in m["tool_names"]:
                        if n not in merged["tool_names"]:
                            merged["tool_names"].append(n)
        finally:
            self._finish_success(request_id, req_meta, started, incoming, modified, 200, merged,
                                  response_bytes=stream_bytes, response_streamed=True, stream_chunks=chunks)

    @staticmethod
    def _meta_safe(meta: dict[str, Any], usage_cost: dict[str, Any] | None) -> dict[str, Any]:
        out = {
            "model_returned": meta.get("model"),
            "finish_reason": meta.get("finish_reason"),
            "tool_calls_count": meta.get("tool_calls_count", 0),
            "tool_names": meta.get("tool_names", []),
        }
        if usage_cost is not None:
            out["usage_summary"] = {
                "fresh_input_tokens": usage_cost.get("fresh_input_tokens"),
                "cached_input_tokens": usage_cost.get("cached_input_tokens"),
                "reasoning_tokens": usage_cost.get("reasoning_tokens"),
                "output_tokens": usage_cost.get("output_tokens"),
                "output_billed_tokens": usage_cost.get("output_billed_tokens"),
                "raw_fields": usage_cost.get("usage_fields"),
            }
        return out

    def _model_identity_ok(self, model_returned: Any) -> bool:
        if not isinstance(model_returned, str) or not model_returned.strip():
            return False
        me = model_returned.strip().lower()
        expected = self.state.upstream_model_id.strip().lower()
        return me == expected or me.endswith("/" + expected) or expected.endswith("/" + me)

    def _finish_success(self, request_id: str, req_meta: dict[str, Any], started: float, incoming: dict[str, Any],
                        modified: list[str], upstream_status: int, meta: dict[str, Any], *, response_bytes: int,
                        response_streamed: bool, stream_chunks: int = 0) -> None:
        usage_obj = meta.get("usage")
        cost = inr.calculate_usage_cost_inr(usage_obj, self.state.accounting)
        latency_ms = round((time.monotonic() - started) * 1000, 3)
        if not self._model_identity_ok(meta.get("model")):
            self.state.ledger.settle(request_id, actual_inr=None, outcome="model_identity_missing_or_unexpected_conservative_charge",
                                     reason="model_identity_missing_or_unexpected",
                                     metadata={"model_returned": meta.get("model"), "latency_ms": latency_ms})
            self.state.log_event({
                "event": "request_model_identity_invalid_conservative_charge", "request_id": request_id,
                **req_meta, "request_modified": modified, "upstream_status": upstream_status,
                "latency_ms": latency_ms, "response_bytes": response_bytes, "response_streamed": response_streamed,
                "model_returned": meta.get("model"), "expected_model_id": self.state.upstream_model_id,
                "ledger": self.state.ledger.summary(),
            })
            return
        if response_streamed and (stream_chunks <= 0 or not meta.get("finish_reason")):
            self.state.ledger.settle(request_id, actual_inr=None, outcome="streaming_ambiguous_conservative_charge",
                                     reason="streaming_terminal_chunk_or_finish_reason_missing",
                                     metadata={"stream_chunks": stream_chunks, "finish_reason": meta.get("finish_reason"), "latency_ms": latency_ms})
            self.state.log_event({
                "event": "request_streaming_ambiguous_conservative_charge", "request_id": request_id,
                **req_meta, "request_modified": modified, "upstream_status": upstream_status,
                "latency_ms": latency_ms, "response_bytes": response_bytes, "response_streamed": True,
                "stream_chunks": stream_chunks, "finish_reason": meta.get("finish_reason"),
                "model_returned": meta.get("model"), "ledger": self.state.ledger.summary(),
            })
            return
        if cost.get("status") != "ok":
            # Usage missing/incomplete: charge full conservative reservation and stop campaign.
            self.state.ledger.settle(request_id, actual_inr=None, outcome="usage_unavailable_conservative_charge",
                                     reason="usage_missing_or_incomplete", metadata={"usage_status": cost.get("reason"), "latency_ms": latency_ms})
            self.state.log_event({
                "event": "request_usage_unavailable_conservative_charge", "request_id": request_id,
                **req_meta, "request_modified": modified, "upstream_status": upstream_status,
                "latency_ms": latency_ms, "response_bytes": response_bytes, "response_streamed": response_streamed,
                "stream_chunks": stream_chunks, "model_returned": meta.get("model"),
                "usage_status": "unavailable_or_incomplete", "usage_calculation": cost,
                "ledger": self.state.ledger.summary(),
            })
            return
        settle = self.state.ledger.settle(
            request_id, actual_inr=cost["cost_inr"], outcome="success", metadata={
                "usage_summary": self._meta_safe(meta, cost).get("usage_summary"),
                "usage_assumptions": cost.get("assumptions"), "latency_ms": latency_ms,
                "upstream_status": upstream_status, "model_returned": meta.get("model"),
                "response_streamed": response_streamed, "tool_calls_count": meta.get("tool_calls_count", 0),
            })
        self.state.log_event({
            "event": "request_completed", "request_id": request_id, **req_meta, "request_modified": modified,
            "upstream_status": upstream_status, "latency_ms": latency_ms,
            "response_bytes": response_bytes, "response_streamed": response_streamed, "stream_chunks": stream_chunks,
            "model_returned": meta.get("model"), "finish_reason": meta.get("finish_reason"),
            "tool_calls_count": meta.get("tool_calls_count", 0), "tool_names": meta.get("tool_names", []),
            "usage_status": "complete", "usage": self._meta_safe(meta, cost).get("usage_summary"),
            "cost": {k: cost.get(k) for k in ("status", "currency", "fresh_input_tokens", "cached_input_tokens", "reasoning_tokens",
                                              "output_tokens", "output_billed_tokens", "input_cost_inr", "cached_input_cost_inr",
                                              "output_cost_inr", "cost_inr", "cost_decimal", "rates_used", "assumptions", "price_verified", "pricing_source")},
            "ledger": settle.get("summary") if settle.get("ok") else self.state.ledger.summary(),
            "over_reservation": bool(settle.get("entry", {}).get("over_reservation")),
        })

    def _finish_uncertain(self, request_id: str, req_meta: dict[str, Any], upstream_status: int | None,
                          outcome: str, reason: str, started: float, *, extra: dict[str, Any] | None = None) -> None:
        latency_ms = round((time.monotonic() - started) * 1000, 3)
        settle = self.state.ledger.settle(request_id, actual_inr=None, outcome=outcome, reason=reason,
                                          metadata={"upstream_status": upstream_status, "latency_ms": latency_ms})
        self.state.log_event({
            "event": "request_failed_conservative_charge", "request_id": request_id, **req_meta,
            "upstream_status": upstream_status, "outcome": outcome, "reason": reason, "latency_ms": latency_ms,
            **(extra or {}), "ledger": settle.get("summary") if settle.get("ok") else self.state.ledger.summary(),
        })


class VelonaProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], config: dict[str, Any], api_key: str, local_token: str):
        self.state = ProxyState(config, api_key, local_token)
        super().__init__(addr, ProxyHandler)


def create_server(config: dict[str, Any], *, host: str = "127.0.0.1", port: int = 0,
                  local_token: str | None = None) -> VelonaProxyServer:
    if host not in ("127.0.0.1", "::1"):
        raise ValueError("Velona proxy must bind exclusively to loopback (127.0.0.1 or ::1)")
    api_key_env = config.get("api_key_env") or "VELONA_API_KEY"
    api_key = os.environ.get(api_key_env)
    if not api_key or not api_key.strip():
        raise RuntimeError(f"Velona credential environment variable {api_key_env!r} is not set")
    token = local_token or os.environ.get("VELONA_PROXY_TOKEN") or ""
    if not token or len(token) < 16:
        raise RuntimeError("temporary per-trial VELONA_PROXY_TOKEN (>=16 chars) is required for local proxy auth")
    return VelonaProxyServer((host, int(port)), config, api_key, token)


def main() -> int:
    cfg_path = os.environ.get("VELONA_PROXY_CONFIG")
    if not cfg_path or not Path(cfg_path).is_file():
        print("velona_proxy: VELONA_PROXY_CONFIG missing", file=sys.stderr)
        return 2
    try:
        cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
        host = os.environ.get("VELONA_PROXY_HOST", "127.0.0.1")
        port = int(os.environ.get("VELONA_PROXY_PORT", "0"))
        srv = create_server(cfg, host=host, port=port)
    except Exception as e:
        # Do not print config contents or any credential/token value.
        print(f"velona_proxy: failed to start: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(f"velona_proxy listening {srv.server_address[0]}:{srv.server_address[1]} model={cfg.get('upstream_model_id')} currency=INR local_auth=required upstream_redirects_followed=false", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
