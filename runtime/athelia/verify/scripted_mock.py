#!/usr/bin/env python3
"""Scripted OpenAI-compatible loopback mock for Athelia runtime verification.

Deterministic, offline, stdlib only. Reads a JSON script (env SCRIPT_FILE):
  {"steps": [ {"tool": "edit", "args": {...}}, {"text": "final answer"},
              {"tool": "shell", "args": {"command": "..."},
               "usage": {"prompt_tokens": 100, "cache_read": 40, "completion_tokens": 5, "reasoning": 2},
               "delay": 0.0},
              {"http_error": {"status": 429, "message": "rate limited"}} ]}
Each request that carries tools consumes the next step. Requests without tools
(title / summary / auxiliary) are answered without consuming a step.
Env: MOCK_PORT, MOCK_LOG, MOCK_DELAY_SECONDS, SCRIPT_FILE.
Optional additive env: MOCK_PROVIDER_ROUTING_CONFIG (JSON) enables *simulated offline* multi-provider
routing decisions between named synthetic providers (sticky / sticky_failover / round_robin) with
clearly labelled routing log fields. This is deterministic simulation inside the mock, never real
provider routing, health checking or billing.
"""
import hashlib, json, os, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("MOCK_PORT", "8340"))
LOG = os.environ.get("MOCK_LOG", "mock-scripted.jsonl")
SCRIPT_FILE = os.environ.get("SCRIPT_FILE", "")
ROUTING_FILE = os.environ.get("MOCK_PROVIDER_ROUTING_CONFIG", "")
DELAY = float(os.environ.get("MOCK_DELAY_SECONDS", "0"))
state = {"seq": 0, "step": 0, "spent_usd": 0.0}
lock = threading.Lock()
script = {"steps": []}
routing = None
if SCRIPT_FILE and os.path.exists(SCRIPT_FILE):
    with open(SCRIPT_FILE, "r", encoding="utf-8") as f:
        script = json.load(f)
if ROUTING_FILE and os.path.exists(ROUTING_FILE):
    with open(ROUTING_FILE, "r", encoding="utf-8") as f:
        routing = json.load(f)


def _route_selection_fields(route):
    if not route:
        return {}
    return dict(route)


def _select_route(primary):
    """Select a simulated offline provider for a primary model request (caller holds lock)."""
    if not routing or not primary:
        return None
    providers = routing.get("providers") or []
    if len(providers) < 2:
        return None
    policy = routing.get("policy") or "sticky"
    failover = bool(routing.get("failover_on_http_error"))
    count = int(state.get("routing_primary_count", 0))
    cur = int(state.get("routing_provider_idx", 0))
    if cur < 0 or cur >= len(providers):
        cur = 0
    failed = {int(i) for i in (state.get("routing_failed_indices") or []) if isinstance(i, int)}
    last_failed = bool(state.get("routing_last_primary_failed", False))
    n = len(providers)
    if policy == "round_robin":
        idx = count % n
        reason = "round_robin"
    elif policy in ("sticky", "sticky_failover"):
        if count == 0:
            idx = 0
            reason = "initial_sticky"
        elif last_failed and failover:
            order = [(cur + k) % n for k in range(1, n + 1)]
            choices = [i for i in order if i not in failed] or order
            idx = choices[0]
            reason = "failover_after_http_error"
        elif last_failed and not failover:
            idx = cur
            reason = "sticky_after_error_no_failover"
        else:
            idx = cur
            reason = "sticky_continue"
    else:
        idx = cur
        reason = f"unknown_policy_fallback:{policy}"
    prov = providers[idx]
    return {
        "routing_simulated": True,
        "routed_provider_id": prov["id"],
        "routing_policy": policy,
        "routing_reason": reason,
        "routing_request_number": count + 1,
        "routing_provider_index": idx,
        "routing_input_usd_per_million": float(prov.get("input_usd_per_million", 0.0)),
        "routing_output_usd_per_million": float(prov.get("output_usd_per_million", 0.0)),
    }


def _record_route_outcome(route, outcome):
    """Update simulated sticky/failover tracking after a primary request outcome (caller holds lock)."""
    if not route:
        return
    idx = int(route.get("routing_provider_index", 0))
    state["routing_primary_count"] = int(state.get("routing_primary_count", 0)) + 1
    state["routing_provider_idx"] = idx
    if outcome == "http_error":
        failed = list(state.get("routing_failed_indices") or [])
        if idx not in failed:
            failed.append(idx)
        state["routing_failed_indices"] = failed
        state["routing_last_primary_failed"] = True
    else:
        state["routing_failed_indices"] = []
        state["routing_last_primary_failed"] = False


def _finalize_route(route, outcome, prompt_tokens=None, output_tokens=None):
    if not route:
        return {}
    out = dict(route)
    out["routing_outcome"] = outcome
    if outcome == "success" and prompt_tokens is not None and output_tokens is not None:
        out["routing_estimated_cost_usd"] = round(
            float(prompt_tokens) / 1_000_000.0 * out["routing_input_usd_per_million"]
            + float(output_tokens) / 1_000_000.0 * out["routing_output_usd_per_million"], 9)
    else:
        out["routing_estimated_cost_usd"] = None
    return out


def _canon_json(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha_text(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def request_context_metrics(body):
    """Additive wire-level context measurements for offline IEF experiments (content-free hashes/sizes)."""
    try:
        messages = body.get("messages") or []
        system_val = body.get("system") if "system" in body else body.get("instructions")
        tools = body.get("tools") or []
        system_text = _canon_json(system_val if system_val is not None else "")
        tools_text = _canon_json(tools)
        static_text = _canon_json({"system": system_val if system_val is not None else "", "tools": tools})
        msg_texts = [_canon_json(m) for m in messages]
        messages_text = "[" + ",".join(msg_texts) + "]"
        request_text = _canon_json({"system": system_val if system_val is not None else "", "tools": tools, "messages": messages})
        # Deterministic request-prefix serialization: explicit system/instructions (if any), tool
        # definitions, then messages (OpenCode places base system instructions in messages[0], with
        # dynamic tail content appended inside that message). Used only for local byte-prefix LCP
        # measurement against the previous request; never claims provider cache hits.
        # Message-prefix text joins canonical per-message strings without array-closing brackets so an
        # append-only history is an exact byte prefix of the next request (avoiding the final ']' vs
        # ',' serialization artifact while still detecting any earlier message change).
        messages_prefix_text = "\n".join(msg_texts)
        prefix_text = (system_text if system_val not in (None, "") else "") + "\n" + tools_text + "\n" + messages_prefix_text
        metrics = {
            "request_chars": len(request_text), "context_chars": len(system_text) + len(tools_text) + len(messages_text),
            "system_chars": len(system_text), "tools_chars": len(tools_text), "messages_chars": len(messages_text),
            "static_prefix_chars": len(system_text) + len(tools_text), "message_count": len(messages),
            "system_sha256": _sha_text(system_text), "tools_sha256": _sha_text(tools_text),
            "static_prefix_sha256": _sha_text(static_text), "messages_sha256": _sha_text(messages_text),
            "request_sha256": _sha_text(request_text),
            "message_hashes": [_sha_text(t) for t in msg_texts], "message_sizes": [len(t) for t in msg_texts],
        }
        return metrics, prefix_text
    except Exception as e:  # noqa: BLE001
        return {"context_metrics_error": str(e)[:200]}, ""


def flatten(x):
    if isinstance(x, str):
        return x
    if isinstance(x, list):
        return "\n".join(flatten(i) for i in x)
    if isinstance(x, dict):
        return "\n".join(flatten(v) for v in x.values())
    return str(x) if x is not None else ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, status, obj):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/health"):
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json(400, {"error": {"message": "bad json"}})
            return
        if self.path.startswith("/__reset"):
            with lock:
                if "scripts" in body:
                    script["scripts"] = body.get("scripts") or []
                if "steps" in body:
                    script["steps"] = body.get("steps") or []
                if "scripts" not in body and "steps" in body:
                    script.pop("scripts", None)
                state["step"] = 0
                state["indices"] = {}
                state.pop("prev_context_prefix_text", None)
                for k in ("routing_primary_count", "routing_provider_idx", "routing_last_primary_failed", "routing_failed_indices"):
                    state.pop(k, None)
                state["reset_count"] = state.get("reset_count", 0) + 1
            self._json(200, {"ok": True, "steps": len(script.get("steps") or []), "scripts": len(script.get("scripts") or [])})
            return
        tools = body.get("tools") or []
        messages = body.get("messages") or []
        ctx_metrics, ctx_prefix_text = request_context_metrics(body)
        alltext = flatten(messages) + flatten(body.get("system") or body.get("instructions") or "")
        low = alltext.lower()
        with lock:
            prev_ctx_prefix = state.get("prev_context_prefix_text")
            if isinstance(prev_ctx_prefix, str) and ctx_prefix_text:
                n = min(len(prev_ctx_prefix), len(ctx_prefix_text))
                lcp = 0
                while lcp < n and prev_ctx_prefix[lcp] == ctx_prefix_text[lcp]:
                    lcp += 1
                ctx_metrics["context_prefix_lcp_chars"] = lcp
                ctx_metrics["previous_context_prefix_chars"] = len(prev_ctx_prefix)
            state["prev_context_prefix_text"] = ctx_prefix_text
            state["seq"] += 1
            myseq = state["seq"]
            cur_step = None
            script_id = None
            if not tools:
                if "summarize the conversation above" in low or "compact" in low:
                    decision = {"text": "Summary of the task so far."}
                else:
                    decision = {"text": "Scripted task"}
                is_primary = False
            else:
                steps = None
                if isinstance(script.get("scripts"), list):
                    for sc in script["scripts"]:
                        marker = sc.get("marker") or ""
                        if marker and marker in alltext:
                            steps = sc.get("steps") or []
                            script_id = marker
                            break
                if steps is None:
                    steps = script.get("steps") or []
                    script_id = "__default__"
                indices = state.setdefault("indices", {})
                idx = indices.get(script_id, state.get("step", 0) if script_id == "__default__" and not script.get("scripts") else 0)
                indices[script_id] = idx + 1
                if not script.get("scripts"):
                    state["step"] = idx + 1
                cur_step = idx
                if idx < len(steps):
                    decision = dict(steps[idx])
                else:
                    decision = {"text": "Done."}
                is_primary = True
            route_decision = _select_route(is_primary)
        rid = f"chatcmpl-scripted{myseq}"
        if decision.get("http_error"):
            he = decision["http_error"]
            route_fields = _finalize_route(route_decision, "http_error")
            with lock:
                _record_route_outcome(route_decision, "http_error")
                with open(LOG, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": time.time(), "seq": myseq, "id": rid, "primary": is_primary, "http_error": he, "step": cur_step, "script_id": script_id, **route_fields}) + "\n")
            self._json(int(he.get("status", 500)), {"error": {"message": he.get("message", "scripted error"), "type": "scripted_error"}})
            return
        if decision.get("delay"):
            time.sleep(float(decision["delay"]))
        if DELAY > 0 and is_primary:
            time.sleep(DELAY)
        kind = "tool" if decision.get("tool") else "text"
        payload = (decision.get("tool"), decision.get("args") or {}) if kind == "tool" else decision.get("text", "")
        usage_override = decision.get("usage") or {}
        alltext2 = alltext + (json.dumps(payload) if kind == "tool" else str(payload))
        ptok = int(usage_override.get("prompt_tokens", max(1, len(alltext2) // 4)))
        ctext = json.dumps(payload[1]) if kind == "tool" else payload
        ctok = int(usage_override.get("completion_tokens", max(1, len(ctext) // 4)))
        cache_read = int(usage_override.get("cache_read", 0))
        reasoning = int(usage_override.get("reasoning", 0))
        cache_write = int(usage_override.get("cache_write", 0))
        usage = {
            "prompt_tokens": ptok,
            "completion_tokens": ctok + reasoning,
            "total_tokens": ptok + ctok + reasoning,
            "prompt_tokens_details": {"cached_tokens": cache_read},
            "completion_tokens_details": {"reasoning_tokens": reasoning},
        }
        route_fields = _finalize_route(route_decision, "success", ptok, ctok + reasoning)
        with lock:
            _record_route_outcome(route_decision, "success")
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "ts": time.time(), "seq": myseq, "id": rid, "primary": is_primary, "step": cur_step if is_primary else None, "script_id": script_id,
                    "kind": kind, "tool": payload[0] if kind == "tool" else None, "args": payload[1] if kind == "tool" else None,
                    "usage": usage, "accepted": True,
                    "model": body.get("model"), "reasoning_effort": body.get("reasoning_effort"),
                    "max_tokens": body.get("max_tokens") or body.get("max_completion_tokens"),
                    "has_test_secret": "ATHELIA_TEST_SECRET" in alltext,
                    **route_fields,
                    **ctx_metrics,
                }) + "\n")
        pre_hold = float(decision.get("pre_hold", 0) or 0)
        if pre_hold > 0:
            time.sleep(pre_hold)
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            def chunk(delta, finish=None, usage_obj=None, include_usage=False):
                c = {"id": rid, "object": "chat.completion.chunk", "created": int(time.time()), "model": body.get("model") or "mock-1",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                if include_usage:
                    c["usage"] = usage_obj
                return f"data: {json.dumps(c)}\n\n"

            out = [chunk({"role": "assistant", "content": ""})]
            hold = float(decision.get("hold", 0) or 0)
            if kind == "tool":
                tname, targs = payload
                args = json.dumps(targs)
                out.append(chunk({"tool_calls": [{"index": 0, "id": f"call_{rid}_{myseq}", "type": "function", "function": {"name": tname, "arguments": ""}}]}))
                out.append(chunk({"tool_calls": [{"index": 0, "function": {"arguments": args}}]}))
                try:
                    # Stream the tool name (and optional preamble text) first, optionally hold
                    # before the arguments arrive (the engine executes once arguments complete).
                    self.wfile.write(out[0].encode("utf-8"))
                    pre_text = decision.get("preamble")
                    if pre_text:
                        self.wfile.write(chunk({"content": str(pre_text) + " "}).encode("utf-8"))
                    self.wfile.write(out[1].encode("utf-8"))
                    self.wfile.flush()
                    if hold > 0:
                        time.sleep(hold)
                    for line in out[2:]:
                        self.wfile.write(line.encode("utf-8"))
                        self.wfile.flush()
                    self.wfile.write(chunk({}, finish="tool_calls", usage_obj=usage, include_usage=True).encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                first = payload[: max(1, len(payload) // 2)]
                rest = payload[len(first):]
                out.append(chunk({"content": first}))
                out.append(chunk({"content": rest}))
                out.append(chunk({}, finish="stop", usage_obj=usage, include_usage=True))
                out.append("data: [DONE]\n\n")
                try:
                    # Send the beginning of the stream, optionally stall mid-generation, then finish.
                    self.wfile.write(out[0].encode("utf-8"))
                    self.wfile.write(out[1].encode("utf-8"))
                    self.wfile.flush()
                    if hold > 0:
                        time.sleep(hold)
                    for line in out[2:]:
                        self.wfile.write(line.encode("utf-8"))
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
        else:
            if kind == "tool":
                tname, targs = payload
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": f"call_{rid}_{myseq}", "type": "function", "function": {"name": tname, "arguments": json.dumps(targs)}}]}
                fr = "tool_calls"
            else:
                msg = {"role": "assistant", "content": payload}
                fr = "stop"
            self._json(200, {"id": rid, "object": "chat.completion", "created": int(time.time()), "model": body.get("model") or "mock-1",
                             "choices": [{"index": 0, "message": msg, "finish_reason": fr}], "usage": usage})


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"scripted mock listening 127.0.0.1:{PORT} log={LOG} steps={len(script.get('steps') or [])}", flush=True)
    srv.serve_forever()
