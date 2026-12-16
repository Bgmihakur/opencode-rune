#!/usr/bin/env python3
"""Scripted OpenAI-compatible loopback provider for ATH-ELIA-ARCH-03 tests.

Deterministic, offline, stdlib only. Behaviour is driven by a scenario set through
POST /__scenario (or SCRIPT_FILE env):
  {
    "workspace": "<abs path>",                  # only used by external_change hooks
    "developer_turns": [ {"steps": [ {"tool": "edit", "args": {...}}, {"text": "..."} ]}, ... ],  # indexed by ROUND-1
    "reviewer_turns":  [ {"steps": [ {"text": "..."} ]}, ... ],                                   # indexed by reviewer turn sequence
    "hold_ms_default": 0
  }
A step may contain: tool+args, text, usage {prompt_tokens,completion_tokens,reasoning,cache_read},
hold_ms, http_error {status,message}. Prompt markers (ROLE, TURN_ID, ROUND, REVIEW_ROUND) are
written by prompts.js. Every request is logged to MOCK_LOG / GET /__log.
"""
import json, os, re, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("MOCK_PORT", "8391"))
LOG = os.environ.get("MOCK_LOG", "mock-team.jsonl")
SCRIPT_FILE = os.environ.get("SCRIPT_FILE", "")
lock = threading.Lock()
state = {"seq": 0, "scenario": {}, "rounds": {}, "reviewer_seq": 0, "requests": []}
if SCRIPT_FILE and os.path.exists(SCRIPT_FILE):
    try:
        with open(SCRIPT_FILE, "r", encoding="utf-8") as f:
            state["scenario"] = json.load(f)
    except Exception:
        state["scenario"] = {}


def flatten(x):
    if isinstance(x, str):
        return x
    if isinstance(x, list):
        return "\n".join(flatten(i) for i in x)
    if isinstance(x, dict):
        return "\n".join(flatten(v) for v in x.values())
    return str(x) if x is not None else ""


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") == "text":
                    parts.append(str(p.get("text", "")))
                elif "text" in p:
                    parts.append(str(p.get("text", "")))
        return "\n".join(parts)
    return flatten(content)


def marker(text, name):
    m = re.search(r"(?m)^" + re.escape(name) + r":[ \t]*([^\r\n]+)", text)
    return m.group(1).strip() if m else None


def last_user_index(messages, turn_id=None):
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m.get("role") != "user":
            continue
        txt = message_text(m.get("content"))
        if turn_id is None or ("TURN_ID: " + turn_id) in txt:
            return i, txt
    return -1, ""


def log_entry(entry):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def external_change_hook(scenario, reviewer_seq):
    hooks = scenario.get("external_changes_after_reviewer_turn") or []
    for h in hooks:
        if int(h.get("turn", -1)) != int(reviewer_seq):
            continue
        ws = scenario.get("workspace")
        if not ws:
            continue
        delay = float(h.get("delay_ms", 300)) / 1000.0
        rel = h.get("file")
        old = h.get("old", "")
        new = h.get("new", "")
        content = h.get("content")
        mode = h.get("mode", "replace")

        def run():
            time.sleep(delay)
            try:
                target = os.path.join(ws, rel)
                if mode == "write" or content is not None:
                    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
                    with open(target, "w", encoding="utf-8", newline="") as f:
                        f.write(content if content is not None else new)
                else:
                    with open(target, "r", encoding="utf-8", newline="") as f:
                        data = f.read()
                    if old and old in data:
                        data = data.replace(old, new, 1)
                        with open(target, "w", encoding="utf-8", newline="") as f:
                            f.write(data)
            except Exception:
                pass

        threading.Thread(target=run, daemon=True).start()


def next_step(body):
    messages = body.get("messages") or []
    # Markers come from the CURRENT turn's user message, never from earlier conversation history.
    idx, user_text = last_user_index(messages, None)
    role = marker(user_text, "ROLE")
    tid = marker(user_text, "TURN_ID")
    if role not in ("DEVELOPER", "REVIEWER", "ORCHESTRATOR") or not tid:
        return {"role": None, "turn_id": tid, "step": None, "decision": {"text": "OK"}}
    # Count assistant messages after the user message that started this turn.
    step_idx = 0
    for m in messages[idx + 1:] if idx >= 0 else []:
        if m.get("role") == "assistant":
            step_idx += 1
    sc = state["scenario"]
    turn_obj = None
    with lock:
        if role == "DEVELOPER":
            # Developer turns are consumed in dispatch order (each new TURN_ID takes the next scripted turn).
            key = "dev:" + str(tid)
            if key not in state["rounds"]:
                state["dev_seq"] = state.get("dev_seq", 0) + 1
                state["rounds"][key] = state["dev_seq"]
            dseq = state["rounds"][key]
            turns = sc.get("developer_turns") or []
            if turns:
                turn_obj = turns[min(max(dseq - 1, 0), len(turns) - 1)]
        elif role == "ORCHESTRATOR":
            key = "orch:" + str(tid)
            if key not in state["rounds"]:
                state["orch_seq"] = state.get("orch_seq", 0) + 1
                state["rounds"][key] = state["orch_seq"]
            oseq = state["rounds"][key]
            turns = sc.get("orchestrator_turns") or []
            if turns:
                turn_obj = turns[min(max(oseq - 1, 0), len(turns) - 1)]
        else:
            key = "rev:" + str(tid)
            if key not in state["rounds"]:
                state["reviewer_seq"] += 1
                state["rounds"][key] = state["reviewer_seq"]
            rseq = state["rounds"][key]
            turns = sc.get("reviewer_turns") or []
            if turns:
                turn_obj = turns[min(max(rseq - 1, 0), len(turns) - 1)]
            if turn_obj is not None and step_idx == 0 and not turn_obj.get("_hooked"):
                # External change hook fires once per reviewer turn (after the request is accepted).
                external_change_hook(sc, rseq)
                turn_obj["_hooked"] = True
    if turn_obj is None:
        return {"role": role, "turn_id": tid, "step": step_idx, "decision": {"text": "Scripted response."}}
    if turn_obj.get("http_error") and step_idx == 0:
        return {"role": role, "turn_id": tid, "step": step_idx, "http_error": turn_obj["http_error"]}
    steps = turn_obj.get("steps") or []
    if step_idx < len(steps):
        decision = dict(steps[step_idx])
    else:
        decision = {"text": turn_obj.get("final_text", "Done.")}
    return {"role": role, "turn_id": tid, "step": step_idx, "decision": decision, "reviewer_seq": state.get("reviewer_seq")}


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
        elif self.path.startswith("/__log"):
            items = []
            try:
                with open(LOG, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try:
                                items.append(json.loads(line))
                            except Exception:
                                pass
            except Exception:
                pass
            self._json(200, {"items": items})
        elif self.path.startswith("/__state"):
            self._json(200, {"seq": state["seq"], "reviewer_seq": state["reviewer_seq"]})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json(400, {"error": {"message": "bad json", "type": "invalid_request_error"}})
            return
        if self.path.startswith("/__scenario"):
            with lock:
                state["scenario"] = body if isinstance(body, dict) else {}
                state["rounds"] = {}
                state["reviewer_seq"] = 0
                state["seq"] = 0
                state["requests"] = []
                try:
                    if os.path.exists(LOG):
                        os.remove(LOG)
                except Exception:
                    pass
            self._json(200, {"ok": True})
            return
        if self.path.startswith("/__reset"):
            with lock:
                state["rounds"] = {}
                state["reviewer_seq"] = 0
                try:
                    if os.path.exists(LOG):
                        os.remove(LOG)
                except Exception:
                    pass
            self._json(200, {"ok": True, "scenario": state["scenario"]})
            return
        if not self.path.startswith("/v1/chat/completions"):
            self._json(404, {"error": {"message": "not found"}})
            return
        info = next_step(body)
        with lock:
            state["seq"] += 1
            myseq = state["seq"]
        rid = "chatcmpl-team%d" % myseq
        decision = info.get("decision") or {"text": "OK"}
        if info.get("http_error"):
            he = info["http_error"]
            entry = {"ts": time.time(), "seq": myseq, "id": rid, "role": info.get("role"), "turn_id": info.get("turn_id"), "step": info.get("step"), "kind": "http_error", "status": int(he.get("status", 503)), "model": body.get("model"), "accepted": True}
            with lock:
                log_entry(entry)
                state["requests"].append(entry)
            self._json(int(he.get("status", 503)), {"error": {"message": he.get("message", "scripted provider error"), "type": "provider_unavailable"}})
            return
        pre_hold = float(decision.get("hold_ms", 0) or 0) / 1000.0
        alltext = flatten(body.get("messages") or []) + flatten(body.get("system") or body.get("instructions") or "")
        if decision.get("tool"):
            kind = "tool"
            tname = decision.get("tool")
            targs = decision.get("args") or {}
            ctext = json.dumps(targs)
        else:
            kind = "text"
            ctext = str(decision.get("text", "OK"))
        usage_override = decision.get("usage") or {}
        ptok = int(usage_override.get("prompt_tokens", max(1, len(alltext) // 4)))
        ctok = int(usage_override.get("completion_tokens", max(1, len(ctext) // 4)))
        reasoning = int(usage_override.get("reasoning", 0))
        cache_read = int(usage_override.get("cache_read", 0))
        usage = {
            "prompt_tokens": ptok,
            "completion_tokens": ctok + reasoning,
            "total_tokens": ptok + ctok + reasoning,
            "prompt_tokens_details": {"cached_tokens": cache_read},
            "completion_tokens_details": {"reasoning_tokens": reasoning},
        }
        entry = {
            "ts": time.time(), "seq": myseq, "id": rid, "role": info.get("role"), "turn_id": info.get("turn_id"),
            "step": info.get("step"), "kind": kind, "tool": decision.get("tool"), "args": decision.get("args") if kind == "tool" else None,
            "text": ctext if kind == "text" else None, "model": body.get("model"), "usage": usage, "accepted": True,
            "reasoning_effort": body.get("reasoning_effort"), "reviewer_seq": info.get("reviewer_seq"),
        }
        with lock:
            log_entry(entry)
            state["requests"].append(entry)
        if pre_hold > 0:
            time.sleep(pre_hold)
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            def chunk(delta, finish=None, usage_obj=None, include_usage=False):
                c = {"id": rid, "object": "chat.completion.chunk", "created": int(time.time()), "model": body.get("model") or "mock",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                if include_usage:
                    c["usage"] = usage_obj
                return "data: " + json.dumps(c) + "\n\n"

            try:
                self.wfile.write(chunk({"role": "assistant", "content": ""}).encode("utf-8"))
                if kind == "tool":
                    self.wfile.write(chunk({"tool_calls": [{"index": 0, "id": "call_%s_%d" % (rid, myseq), "type": "function", "function": {"name": tname, "arguments": ""}}]}).encode("utf-8"))
                    self.wfile.write(chunk({"tool_calls": [{"index": 0, "function": {"arguments": json.dumps(targs)}}]}).encode("utf-8"))
                    self.wfile.write(chunk({}, finish="tool_calls", usage_obj=usage, include_usage=True).encode("utf-8"))
                else:
                    mid = max(1, len(ctext) // 2)
                    self.wfile.write(chunk({"content": ctext[:mid]}).encode("utf-8"))
                    if len(ctext) > mid:
                        self.wfile.write(chunk({"content": ctext[mid:]}).encode("utf-8"))
                    self.wfile.write(chunk({}, finish="stop", usage_obj=usage, include_usage=True).encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            if kind == "tool":
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "call_%s_%d" % (rid, myseq), "type": "function", "function": {"name": tname, "arguments": json.dumps(targs)}}]}
                fr = "tool_calls"
            else:
                msg = {"role": "assistant", "content": ctext}
                fr = "stop"
            self._json(200, {"id": rid, "object": "chat.completion", "created": int(time.time()), "model": body.get("model") or "mock",
                             "choices": [{"index": 0, "message": msg, "finish_reason": fr}], "usage": usage})


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print("mock team provider listening 127.0.0.1:%d log=%s" % (PORT, LOG), flush=True)
    srv.serve_forever()
