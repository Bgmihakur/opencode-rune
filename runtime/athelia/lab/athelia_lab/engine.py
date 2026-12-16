"""Isolated per-trial OpenCode execution harness for the Athelia laboratory.

Each trial gets its own disposable workspace (prepared by the runner), isolated engine config
directory, runtime directory, loopback scripted mock, loopback `opencode serve`, and logs.
No live provider credentials or traffic are used.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import IEF_PLUGIN, LAB_ROOT, RUNTIME_PLUGIN, SCRIPTED_MOCK, VELONA_PROXY
from .grader import substitute_placeholders
from .util import (
    IS_WINDOWS,
    atomic_write_json,
    free_port,
    kill_marker_processes,
    kill_tree,
    read_json,
    read_jsonl,
    sanitized_process_env,
    wait_for,
)

CREATE_FLAGS = 0x08000000 | 0x00000200 if IS_WINDOWS else 0  # CREATE_NO_WINDOW | NEW_PROCESS_GROUP


class EngineSetupError(RuntimeError):
    """Infrastructure failure while preparing/starting a trial's engine or mock."""


class EngineRunError(RuntimeError):
    """Infrastructure failure while the trial engine was running."""


def resolve_engine_bin() -> str:
    env = os.environ.get("ATHELIA_LAB_ENGINE_BIN") or os.environ.get("OPENCODE_BIN")
    if env and env.strip():
        p = Path(env.strip())
        if p.is_file():
            return str(p)
        raise EngineSetupError(f"ATHELIA_LAB_ENGINE_BIN/OPENCODE_BIN does not exist: {env}")
    if IS_WINDOWS:
        cand = Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
        if cand.is_file():
            return str(cand)
    which = shutil.which("opencode")
    if which:
        return which
    raise EngineSetupError("opencode CLI not found; set ATHELIA_LAB_ENGINE_BIN or install @opencode/cli 2.4.2")


def engine_version(bin_path: str) -> dict[str, Any]:
    out = ""
    try:
        r = subprocess.run([bin_path, "--version"], capture_output=True, text=True, timeout=20, creationflags=0x08000000 if IS_WINDOWS else 0)
        out = (r.stdout or r.stderr or "").strip()
    except Exception as e:
        out = f"unknown ({type(e).__name__}: {e})"
    import re
    m = re.search(r"(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?)", out)
    return {"bin": bin_path, "version": m.group(1) if m else None, "version_raw": out[:200]}


def _auth_header(password: str) -> str:
    return "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()


def build_provider_config(experiment: dict[str, Any], mock_port: int | None = None,
                          proxy_port: int | None = None, proxy_token: str | None = None) -> tuple[str, dict[str, Any]]:
    """Build the isolated engine provider entry for the experiment's provider identity.

    Offline mock uses a loopback baseURL; live openai-compatible providers use the configured
    baseURL and OpenCode {env:VAR} substitution for the API key so credential values are never
    written into config files or results. Velona uses the loopback billing-guard proxy: the engine
    sees only a dummy proxy key, while the real credential stays in the proxy subprocess env.
    """
    provider = experiment["provider"]
    model = experiment["model"]
    ctx = model["context"]
    provider_id = provider["id"]
    is_velona = provider_id == "velona"
    if provider_id == "mock":
        base_url = f"http://127.0.0.1:{mock_port}/v1"
        api_key = "mock"
        display = "Athelia Lab Offline Mock"
    elif is_velona:
        if proxy_port is None or not proxy_token:
            raise EngineSetupError("velona provider requires a loopback proxy port and temporary per-trial local token")
        base_url = f"http://127.0.0.1:{proxy_port}/v1"
        api_key = proxy_token
        display = "Velona AI (Athelia lab loopback billing guard)"
    else:
        base_url = provider["base_url"]
        api_key = "{env:" + provider["api_key_env"] + "}"
        display = f"Athelia Lab Provider ({provider_id})"
    max_ctx = ctx.get("max_context_tokens") or (1049000 if is_velona else 128000)
    max_out = ctx.get("max_output_tokens") or 16000
    if is_velona:
        # No unverified reasoning-effort controls are advertised for Velona. Accounting is handled
        # in INR by the local proxy ledger, so engine-side numeric cost is zero (not mislabeled USD).
        entry = {
            "name": display,
            "package": "aisdk:@ai-sdk/openai-compatible",
            "settings": {"baseURL": base_url, "apiKey": api_key},
            "models": {
                model["id"]: {
                    "name": f"{model['id']} ({model['revision']})",
                    "capabilities": {"tools": True, "input": ["text"], "output": ["text"],
                                     "reasoning": {"supported": False, "effort": []}},
                    "limit": {"context": int(max_ctx), "output": int(max_out)},
                    "settings": ({"temperature": float(model["parameters"]["temperature"])} if "temperature" in model.get("parameters", {}) else {}),
                    "variants": [],
                    "cost": {"input": 0.0, "output": 0.0, "cache": {"read": 0.0, "write": 0.0}},
                }
            },
        }
        return provider_id, entry
    cost = model.get("cost") or {
        "input_usd_per_million": 1.0, "output_usd_per_million": 2.0,
        "cache_read_usd_per_million": 0.1, "cache_write_usd_per_million": 1.25,
    }
    temperature = model.get("parameters", {}).get("temperature", 0.2)
    variants = [{"id": e, "settings": {"reasoningEffort": e}} for e in ["minimal", "low", "medium", "high"]]
    entry = {
        "name": display,
        "package": "aisdk:@ai-sdk/openai-compatible",
        "settings": {"baseURL": base_url, "apiKey": api_key},
        "models": {
            model["id"]: {
                "name": f"{model['id']} ({model['revision']})",
                "capabilities": {"tools": True, "input": ["text"], "output": ["text"],
                                 "reasoning": {"supported": True, "effort": ["minimal", "low", "medium", "high"]}},
                "limit": {"context": int(max_ctx), "output": int(max_out)},
                "settings": {"temperature": temperature},
                "variants": variants,
                "cost": {
                    "input": float(cost["input_usd_per_million"]),
                    "output": float(cost["output_usd_per_million"]),
                    "cache": {"read": float(cost.get("cache_read_usd_per_million", 0.0)), "write": float(cost.get("cache_write_usd_per_million", 0.0))},
                },
            }
        },
    }
    return provider_id, entry


def _read_text_tail(path: Path, limit: int = 4000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-limit:]
    except Exception:
        return ""


def kill_recorded_pids(trial_dir: Path) -> None:
    """Kill mock/engine processes left behind by an abruptly killed runner."""
    pids_path = Path(trial_dir) / "engine" / "pids.json"
    if not pids_path.is_file():
        return
    try:
        doc = read_json(pids_path)
    except Exception:
        return
    for key in ("serve", "mock", "proxy"):
        pid = doc.get(key)
        if isinstance(pid, int) and pid > 0:
            kill_tree(pid)


class EngineTrial:
    def __init__(self, *, trial_id: str, trial_dir: Path, workspace: Path, task: dict[str, Any], experiment: dict[str, Any],
                 fixture_root: Path, run_dir: Path, plugins: dict[str, Any] | None = None):
        self.trial_id = trial_id
        self.trial_dir = Path(trial_dir)
        self.engine_dir = self.trial_dir / "engine"
        self.cfg = self.engine_dir / "config"
        self.runtime = self.engine_dir / "runtime"
        self.workspace = Path(workspace)
        self.task = task
        self.experiment = experiment
        self.fixture_root = Path(fixture_root)
        self.run_dir = Path(run_dir)
        self.plugins = plugins or {}
        self.password = secrets.token_hex(12)
        self.auth = _auth_header(self.password)
        self.mock_port = free_port()
        self.serve_port = free_port()
        self.mock: subprocess.Popen | None = None
        self.serve: subprocess.Popen | None = None
        self.serve_out_f = None
        self.mock_out_f = None
        self.mock_err_f = None
        self.script_file = self.engine_dir / "script.json"
        self.mock_log = self.engine_dir / "mock.jsonl"
        self.ief_log = self.engine_dir / "ief.jsonl"
        self.ief_config = self.engine_dir / "ief-config.json"
        self.provider_routing_file = self.engine_dir / "provider-routing.json"
        self.velona_proxy_port = free_port() if self.experiment.get("provider", {}).get("id") == "velona" else None
        self.velona_local_token = secrets.token_urlsafe(24) if self.experiment.get("provider", {}).get("id") == "velona" else None
        self.proxy: subprocess.Popen | None = None
        self.proxy_out_f = None
        self.proxy_err_f = None
        self.velona_proxy_config_file = self.engine_dir / "velona-proxy-config.json"
        self.velona_proxy_log = self.engine_dir / "velona-proxy.jsonl"
        self.velona_ledger_path: Path | None = None
        self.serve_log = self.engine_dir / "serve.out"
        self.mock_out = self.engine_dir / "mock.out"
        self.mock_err = self.engine_dir / "mock.err"
        self.env: dict[str, str] = {}
        self.session_id: str | None = None
        self.limit_triggered: str | None = None
        self.interrupted_by_lab = False
        self.forced_termination = False
        self.permission_decisions: list[dict[str, Any]] = []
        self.runtime_budget_events: list[dict[str, Any]] = []

    # ---- setup -----------------------------------------------------------------------------
    def _make_dirs(self) -> None:
        for d in [self.engine_dir, self.cfg / "plugin", self.runtime, self.engine_dir / "home",
                  self.engine_dir / "xdgconfig", self.engine_dir / "xdgdata", self.engine_dir / "xdgstate", self.engine_dir / "xdgcache"]:
            d.mkdir(parents=True, exist_ok=True)

    def _write_engine_config(self) -> None:
        exp = self.experiment
        model = exp["model"]
        ctx = model["context"]
        instr_paths = []
        for rel in ctx.get("instructions", []):
            p = self.workspace / rel
            if not p.is_file():
                raise EngineSetupError(f"context instruction file missing in workspace: {rel}")
            instr_paths.append(str(p))
        provider_id, provider_entry = build_provider_config(exp, self.mock_port, self.velona_proxy_port, self.velona_local_token)
        model_ref = f"{provider_id}/{model['id']}" if provider_id == "velona" else f"{provider_id}/{model['id']}#{model['variant']}"
        cfg = {
            "model": model_ref,
            "snapshots": False,
            "share": "disabled",
            "update": "disable",
            "experimental": {"full_codemode": False},
            "instructions": instr_paths,
            "permissions": self._engine_permissions(),
            "providers": {provider_id: provider_entry},
        }
        atomic_write_json(self.cfg / "opencode.json", cfg)

    def _engine_permissions(self) -> list[dict[str, str]]:
        tp = self.experiment["tool_permissions"]
        rules = [{"action": "*", "resource": "*", "effect": "allow"}]
        if not tp.get("allow_network_tools", False):
            for action in ["webfetch", "websearch", "generate_image"]:
                rules.append({"action": action, "resource": "*", "effect": "deny"})
        if not tp.get("trusted", True) or tp.get("read_only", False):
            for action in ["edit", "write", "patch", "multiedit", "shell", "bash"]:
                rules.append({"action": action, "resource": "*", "effect": "deny"})
        for action in tp.get("require_approval", []):
            rules.append({"action": action, "resource": "*", "effect": "ask"})
        return rules

    def _write_runtime_policy(self) -> None:
        exp = self.experiment
        tp = exp["tool_permissions"]
        lim = exp["limits"]
        ws = str(self.workspace.resolve())
        verify_spec = self.task["verify"] if "verify" in self.task else {"command": self.task["acceptance"]["command"], "timeout_s": self.task["acceptance"]["timeout_s"]}
        if verify_spec is None:
            policy_verify = None
        else:
            vcmd = substitute_placeholders(list(verify_spec["command"]), {
                "TRIAL_ID": self.trial_id, "TASK_ID": self.task["id"],
                "WORKSPACE": str(self.workspace), "LAB_ROOT": str(LAB_ROOT),
                "BENCH_ROOT": str(LAB_ROOT / "benchmarks"),
                # Keep runtime-triggered verification outputs out of the candidate
                # workspace and match the lab runner's placeholder contract.
                "CHECK_RESULTS": str(self.trial_dir / "bench-check-results.json"),
                "CONTEXT_FILE": str(self.trial_dir / "eval-context.json"),
                "PYTHON": sys.executable,
            })
            policy_verify = {"command": vcmd, "timeoutMs": int(float(verify_spec.get("timeout_s", self.task["acceptance"]["timeout_s"])) * 1000)}
        budget = {"maxRequests": lim["max_requests"]}
        if lim.get("max_estimated_cost_usd") is not None:
            budget["maxCostUsd"] = lim["max_estimated_cost_usd"]
        if lim.get("max_tokens") is not None:
            budget["maxTokens"] = lim["max_tokens"]
        if self.experiment["provider"]["id"] == "velona":
            budget["currency"] = "INR"
            budget["velonaInrCeiling"] = float(self.experiment["accounting"]["limits"]["max_cumulative_spend_inr"])
        telemetry = {
            "provider": {"id": self.experiment["provider"]["id"], "route": self.experiment["provider"]["route"]},
            "model": {"id": self.experiment["model"]["id"], "revision": self.experiment["model"]["revision"], "variant": self.experiment["model"]["variant"]},
            "reasoning": self.experiment["model"].get("reasoning"),
            "harness": self.experiment["harness"],
            "experimentId": self.experiment["id"],
            "experimentVersion": self.experiment["version"],
        }
        if self.experiment["provider"]["id"] == "velona":
            telemetry["accounting"] = {
                "currency": "INR",
                "pricing_source": self.experiment["accounting"]["pricing_source"],
                "price_verified": self.experiment["accounting"]["price_verified"],
            }
        workspace_policy = {
            "canonical": ws,
            "trusted": tp.get("trusted", True),
            "readOnly": tp.get("read_only", False),
            "requireApproval": list(tp.get("require_approval", [])),
            "grants": [{"id": g["id"], "action": g["action"], "resources": list(g["resources"])} for g in tp.get("grants", [])],
            "allowNetworkTools": tp.get("allow_network_tools", False),
            "shellTimeoutMs": tp.get("shell_timeout_ms", 30000),
            "verify": policy_verify,
            "budget": budget,
            "telemetry": telemetry,
        }
        if self.experiment["provider"]["id"] == "velona":
            # Initial Phase-2 safety: no automatic model retries in Athelia runtime arms.
            workspace_policy["maxModelRetries"] = 0
        policy = {"workspaces": {ws: workspace_policy}}
        atomic_write_json(self.runtime / "policy.json", policy)

    def prepare(self) -> None:
        self._make_dirs()
        exp = self.experiment
        mode = exp["harness"]
        components = exp.get("ief_components", [])
        # Mock script with per-trial placeholders substituted.
        script = substitute_placeholders(self.task["mock_script"], {"TRIAL_ID": self.trial_id})
        atomic_write_json(self.script_file, script)
        self._write_engine_config()
        if mode == "athelia":
            shutil.copy2(RUNTIME_PLUGIN, self.cfg / "plugin" / "athelia-runtime.js")
            self._write_runtime_policy()
            if components:
                shutil.copy2(IEF_PLUGIN, self.cfg / "plugin" / "athelia-ief.js")
                atomic_write_json(self.ief_config, {"version": "1", "components": components})
        base_env = sanitized_process_env()
        env = dict(base_env)
        env.update({
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_FREE_MODELS": "true",
            "OPENCODE_DISABLE_FILEWATCHER": "true",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_TEST_HOME": str(self.engine_dir / "home"),
            "OPENCODE_CONFIG_DIR": str(self.cfg),
            "OPENCODE_DB": str(self.engine_dir / "opencode.db"),
            "XDG_CONFIG_HOME": str(self.engine_dir / "xdgconfig"),
            "XDG_DATA_HOME": str(self.engine_dir / "xdgdata"),
            "XDG_STATE_HOME": str(self.engine_dir / "xdgstate"),
            "XDG_CACHE_HOME": str(self.engine_dir / "xdgcache"),
            "OPENCODE_PASSWORD": self.password,
            "OPENCODE_SERVER_PASSWORD": self.password,
            "ATHELIA_RUNTIME_DIR": str(self.runtime),
            "RUNE_PERF_WARN": "0",
        })
        provider_id = exp["provider"]["id"]
        key_env = None
        key_val = None
        if provider_id != "mock":
            key_env = exp["provider"]["api_key_env"]
            key_val = os.environ.get(key_env)
            if not key_val:
                raise EngineSetupError(f"live provider credentials missing: environment variable {key_env} is not set")
            if provider_id != "velona":
                # Legacy openai-compatible path injects via OpenCode {env:VAR} substitution.
                env[key_env] = key_val
            # Velona: credential is passed only to the loopback proxy subprocess env, never to engine.
        if mode == "athelia" and components:
            env["ATHELIA_LAB_IEF_CONFIG"] = str(self.ief_config)
            env["ATHELIA_LAB_IEF_TELEMETRY"] = str(self.ief_log)
            env["ATHELIA_LAB_IEF_EVIDENCE_DIR"] = str(self.engine_dir / "ief-evidence")
            env["ATHELIA_LAB_IEF_BUDGET_REQUESTS"] = str(exp["limits"]["max_requests"])
        # Remove known live provider env keys defensively (sanitized_process_env already strips most).
        for k in list(env.keys()):
            if k.upper() in ("OPENAI_BASE_URL", "OPENAI_ORG_ID", "ANTHROPIC_BASE_URL", "OPENCODE_MODEL", "OPENCODE_PROVIDER"):
                env.pop(k, None)
        self.env = env

        # Offline scripted mock is started only for provider.id == "mock"; live trials skip it.
        if provider_id == "mock":
            mock_env_values = {
                "MOCK_PORT": str(self.mock_port),
                "MOCK_LOG": str(self.mock_log),
                "SCRIPT_FILE": str(self.script_file),
                "PYTHONUNBUFFERED": "1",
                "MOCK_DELAY_SECONDS": "0",
            }
            if exp.get("provider_routing"):
                # Offline simulated multi-provider routing lives inside the scripted mock; clearly
                # labelled simulated decisions, never real provider traffic or billing.
                atomic_write_json(self.provider_routing_file, exp["provider_routing"])
                mock_env_values["MOCK_PROVIDER_ROUTING_CONFIG"] = str(self.provider_routing_file)
            mock_env = sanitized_process_env(mock_env_values)
            self.mock_out_f = open(self.mock_out, "w", encoding="utf-8")
            self.mock_err_f = open(self.mock_err, "w", encoding="utf-8")
            self.mock = subprocess.Popen([sys.executable, str(SCRIPTED_MOCK)], env=mock_env, stdout=self.mock_out_f, stderr=self.mock_err_f, creationflags=CREATE_FLAGS)
            ok = False
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{self.mock_port}/health", timeout=2) as r:
                        if r.status == 200:
                            ok = True
                            break
                except Exception:
                    if self.mock.poll() is not None:
                        break
                    time.sleep(0.15)
            if not ok:
                raise EngineSetupError(f"offline scripted mock did not start: {_read_text_tail(self.mock_err)}")

        # Velona: loopback billing-guard proxy. Real key only in proxy subprocess env; proxy
        # config on disk contains the rate/limit/ledger policy but no credential.
        if provider_id == "velona":
            if self.velona_proxy_port is None:
                raise EngineSetupError("velona proxy port not allocated")
            ledger_default = self.run_dir.parent / "velona-spend-ledger.json"
            self.velona_ledger_path = Path(os.environ.get("ATHELIA_VELONA_LEDGER_FILE") or str(ledger_default)).expanduser().resolve()
            proxy_cfg = {
                "provider": "velona",
                "route": exp["provider"]["route"],
                "upstream_base_url": exp["provider"]["base_url"],
                "upstream_model_id": exp["model"]["id"],
                "api_key_env": key_env,
                "accounting": exp["accounting"],
                "ledger_file": str(self.velona_ledger_path),
                "event_log": str(self.velona_proxy_log),
                "timeout_seconds": 180,
                "inject_stream_options_include_usage": True,
                "automatic_fallback": False,
                "upstream_retries": 0,
            }
            proxy_cfg["upstream_model_id"] = exp["model"]["id"]
            atomic_write_json(self.velona_proxy_config_file, proxy_cfg)
            proxy_env = sanitized_process_env({
                "VELONA_PROXY_CONFIG": str(self.velona_proxy_config_file),
                "VELONA_PROXY_PORT": str(self.velona_proxy_port),
                "VELONA_PROXY_HOST": "127.0.0.1",
                "VELONA_PROXY_TOKEN": str(self.velona_local_token),
                "PYTHONUNBUFFERED": "1",
                key_env: key_val,
            })
            self.proxy_out_f = open(self.engine_dir / "proxy.out", "w", encoding="utf-8")
            self.proxy_err_f = open(self.engine_dir / "proxy.err", "w", encoding="utf-8")
            self.proxy = subprocess.Popen([sys.executable, str(VELONA_PROXY)], env=proxy_env, stdout=self.proxy_out_f, stderr=self.proxy_err_f, creationflags=CREATE_FLAGS)
            ok = False
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    req_h = urllib.request.Request(f"http://127.0.0.1:{self.velona_proxy_port}/health",
                                                   headers={"Authorization": "Bearer " + str(self.velona_local_token)})
                    with urllib.request.urlopen(req_h, timeout=2) as r:
                        if r.status == 200:
                            ok = True
                            break
                except Exception:
                    if self.proxy.poll() is not None:
                        break
                    time.sleep(0.15)
            if not ok:
                err_tail = ""
                try:
                    err_tail = self.velona_proxy_err_tail = _read_text_tail(self.engine_dir / "proxy.err")
                except Exception:
                    pass
                raise EngineSetupError(f"Velona billing-guard proxy did not start: {err_tail}")

        self.serve_out_f = open(self.serve_log, "a", encoding="utf-8")
        try:
            engine_bin = resolve_engine_bin()
        except EngineSetupError:
            raise
        self.serve = subprocess.Popen(
            [engine_bin, "serve", "--hostname", "127.0.0.1", "--port", str(self.serve_port)],
            cwd=str(self.workspace), env=self.env, stdout=self.serve_out_f, stderr=subprocess.STDOUT, creationflags=CREATE_FLAGS,
        )
        ready = False
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.serve.poll() is not None:
                break
            try:
                st, _ = self.api("GET", "/api/config", timeout=3)
                if st == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if not ready:
            raise EngineSetupError(f"opencode serve did not become ready: {_read_text_tail(self.serve_log, 2000)}")
        try:
            atomic_write_json(self.engine_dir / "pids.json", {
                "mock": self.mock.pid if self.mock else None,
                "serve": self.serve.pid if self.serve else None,
                "proxy": self.proxy.pid if self.proxy else None,
            })
        except Exception:
            pass
        time.sleep(0.4)

    # ---- API -------------------------------------------------------------------------------
    def api(self, method: str, path: str, body: Any = None, timeout: float = 30) -> tuple[Any, dict[str, Any]]:
        url = f"http://127.0.0.1:{self.serve_port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else (b"{}" if method == "POST" else None)
        req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": self.auth, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8")
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"error": raw[:600]}
        except Exception as e:
            return "ERR", {"error": str(e)[:300]}

    def try_active(self, sid: str) -> tuple[bool, bool]:
        st, resp = self.api("GET", "/api/session/active", timeout=2)
        data = (resp or {}).get("data") if isinstance(resp, dict) else None
        if st != 200 or not isinstance(data, dict):
            return False, False
        return True, (sid in data)

    def try_permissions(self, sid: str) -> tuple[bool, list[dict[str, Any]]]:
        st, resp = self.api("GET", f"/api/session/{sid}/permission", timeout=2)
        data = (resp or {}).get("data") if isinstance(resp, dict) else None
        if st != 200 or not isinstance(data, list):
            return False, []
        return True, data

    def get_messages(self, sid: str, timeout: float = 5) -> list[dict[str, Any]] | None:
        st, resp = self.api("GET", f"/api/session/{sid}/message", timeout=timeout)
        data = (resp or {}).get("data") if isinstance(resp, dict) else None
        if st == 200 and isinstance(data, list):
            return data
        return None

    def build_runtime_state(self) -> dict[str, Any]:
        """Extract runtime evidence from the isolated runtime directory (if any)."""
        journal = read_jsonl(self.runtime / "journal.jsonl") if (self.runtime / "journal.jsonl").exists() else []
        recovery = read_json(self.runtime / "recovery.json") if (self.runtime / "recovery.json").exists() else None
        state = read_json(self.runtime / "state.json") if (self.runtime / "state.json").exists() else None
        return {"journal": journal, "recovery": recovery, "state": state}

    def _wait_task_finished(self, sid: str, timeout: float) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            journal = read_jsonl(self.runtime / "journal.jsonl") if (self.runtime / "journal.jsonl").exists() else []
            starts = [e for e in journal if e.get("event") == "task.started" and e.get("sessionID") == sid]
            if starts:
                last_start = starts[-1]
                task_id = last_start.get("taskID")
                fins = [e for e in journal if e.get("event") == "task.finished" and e.get("taskID") == task_id]
                if fins:
                    return {"task_started": last_start, "task_finished": fins[-1], "journal": journal}
            if self.serve and self.serve.poll() is not None:
                break
            time.sleep(0.15)
        journal = read_jsonl(self.runtime / "journal.jsonl") if (self.runtime / "journal.jsonl").exists() else []
        starts = [e for e in journal if e.get("event") == "task.started" and e.get("sessionID") == sid]
        if starts:
            last_start = starts[-1]
            fins = [e for e in journal if e.get("event") == "task.finished" and e.get("taskID") == last_start.get("taskID")]
            return {"task_started": last_start, "task_finished": fins[-1] if fins else None, "journal": journal}
        return {"task_started": None, "task_finished": None, "journal": journal}

    def _handle_permissions(self, sid: str, perms: list[dict[str, Any]], seen: set[str]) -> None:
        tp = self.experiment["tool_permissions"]
        for p in perms:
            rid = p.get("id")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            if tp.get("auto_approve_prompts", True):
                dec = "once"
                msg = "athelia-lab offline scripted auto-approval"
            else:
                dec = "reject"
                msg = "athelia-lab auto_approve_prompts is false"
            st2, _ = self.api("POST", f"/api/session/{sid}/permission/{rid}/reply", {"decision": dec, "message": msg}, timeout=3)
            self.permission_decisions.append({"requestID": rid, "action": p.get("action"), "resources": p.get("resources"), "decision": dec, "status": st2, "automated": True, "automationSource": "athelia-lab-scripted-policy"})

    # ---- run -------------------------------------------------------------------------------
    def run(self) -> dict[str, Any]:
        exp = self.experiment
        lim = exp["limits"]
        is_runtime = exp["harness"] == "athelia"
        self.prepare()
        model = exp["model"]
        provider_id = exp["provider"]["id"]
        started_at = time.time()
        model_spec = {"id": model["id"], "providerID": provider_id}
        if model["variant"] != "default":
            model_spec["variant"] = model["variant"]
        st, resp = self.api("POST", "/api/session", {
            "title": f"athelia-lab:{self.trial_id}",
            "agent": "build",
            "model": model_spec,
        })
        sid = ((resp or {}).get("data") or {}).get("id") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else None
        if not sid:
            raise EngineSetupError(f"session create failed ({st}): {str(resp)[:500]}")
        self.session_id = sid
        prompt_started = time.time()
        prompt_result: dict[str, Any] = {}

        def _do_prompt() -> None:
            try:
                pst, presp = self.api("POST", f"/api/session/{sid}/prompt", {"text": self.task["prompt"]}, timeout=60)
                prompt_result["status"] = pst
                prompt_result["resp"] = presp
            except Exception as e:  # noqa: BLE001
                prompt_result["error"] = str(e)

        prompt_thread = threading.Thread(target=_do_prompt, daemon=True)
        prompt_thread.start()

        max_duration = float(lim["max_execution_duration_s"])
        max_steps = int(lim["max_steps"])
        max_requests = int(lim["max_requests"])
        max_cost = float(lim["max_estimated_cost_usd"]) if lim.get("max_estimated_cost_usd") is not None else None
        deadline = prompt_started + max_duration
        seen_perms: set[str] = set()
        idle_confirm = 0
        messages: list[dict[str, Any]] = []
        last_msg_poll = 0.0
        last_journal_poll = 0.0
        engine_died = False
        session_done = False

        while True:
            if self.serve and self.serve.poll() is not None:
                engine_died = True
                break
            now = time.time()
            if now >= deadline:
                self.limit_triggered = "max_execution_duration"
                break
            act_ok, is_active = self.try_active(sid)
            perm_ok, perms = self.try_permissions(sid)
            if perm_ok and perms:
                self._handle_permissions(sid, perms, seen_perms)
            if act_ok and perm_ok and not is_active and not perms:
                idle_confirm += 1
                if idle_confirm >= 2:
                    session_done = True
                    break
            else:
                idle_confirm = 0
            # Baseline has no runtime budget gate: enforce lab-side step/request/cost limits by polling messages.
            if not is_runtime and now - last_msg_poll >= 0.4:
                last_msg_poll = now
                msgs = self.get_messages(sid, timeout=2.0)
                if msgs is not None:
                    messages = msgs
                    assistants = [m for m in messages if isinstance(m, dict) and m.get("type") == "assistant"]
                    assistants_sorted = sorted(assistants, key=lambda m: (m.get("time") or {}).get("created") if isinstance(m.get("time"), dict) else 0)
                    last_finish = assistants_sorted[-1].get("finish") if assistants_sorted else None
                    if len(assistants) > max_steps or (len(assistants) >= max_steps and last_finish in ("tool-calls", "tool_calls")):
                        self.limit_triggered = "max_steps"
                        break
                    if len(assistants) > max_requests or (len(assistants) >= max_requests and last_finish in ("tool-calls", "tool_calls")):
                        self.limit_triggered = "max_requests"
                        break
                    spent = sum(float(m.get("cost") or 0) for m in assistants)
                    if max_cost is not None and spent > max_cost:
                        self.limit_triggered = "max_estimated_cost_usd"
                        break
            if is_runtime and now - last_journal_poll >= 0.4:
                last_journal_poll = now
                try:
                    journal = read_jsonl(self.runtime / "journal.jsonl")
                except Exception:
                    journal = []
                budget_ev = [e for e in journal if e.get("event") == "budget.exceeded" and e.get("sessionID") == sid]
                if budget_ev:
                    self.runtime_budget_events = budget_ev
            time.sleep(0.10)

        if engine_died and not session_done:
            raise EngineRunError(f"engine exited during trial (rc={self.serve.poll() if self.serve else 'unknown'}): {_read_text_tail(self.serve_log, 1500)}")

        if self.limit_triggered and not session_done:
            self.interrupted_by_lab = True
            self.api("POST", f"/api/session/{sid}/interrupt", {}, timeout=4)
            stop_deadline = time.time() + 6.0
            idle_confirm = 0
            settled = False
            while time.time() < stop_deadline:
                if self.serve and self.serve.poll() is not None:
                    break
                act_ok, is_active = self.try_active(sid)
                perm_ok, perms = self.try_permissions(sid)
                if perm_ok and perms:
                    self._handle_permissions(sid, perms, seen_perms)
                if act_ok and perm_ok and not is_active and not perms:
                    idle_confirm += 1
                    if idle_confirm >= 2:
                        settled = True
                        break
                else:
                    idle_confirm = 0
                time.sleep(0.12)
            if not settled:
                self.forced_termination = True

        # Prompt admission result (thread returns quickly when admitted; ignore client timeout if the session ran).
        prompt_thread.join(timeout=1.0)
        pstatus = prompt_result.get("status")
        if isinstance(pstatus, int) and pstatus not in (200, 201, 204):
            raise EngineSetupError(f"prompt admission failed ({pstatus}): {str(prompt_result.get('resp'))[:500]}")
        if (not session_done and not self.limit_triggered and not engine_died and self.serve and self.serve.poll() is not None):
            raise EngineRunError("engine exited before prompt completed")

        # Final messages snapshot
        if self.serve and self.serve.poll() is None:
            msgs = self.get_messages(sid, timeout=6)
            if msgs is not None:
                messages = msgs
        # Wait for runtime async verification / task.finished evidence.
        runtime_wait = {"task_started": None, "task_finished": None, "journal": []}
        if is_runtime:
            wait_budget = float(self.task["acceptance"]["timeout_s"]) + 12.0
            if self.limit_triggered == "max_execution_duration":
                wait_budget = min(wait_budget, 15.0)
            runtime_wait = self._wait_task_finished(sid, wait_budget)
            if self.serve and self.serve.poll() is None:
                msgs = self.get_messages(sid, timeout=6)
                if msgs is not None:
                    messages = msgs
        ended_at = time.time()
        runtime_state = self.build_runtime_state()
        ief_events = read_jsonl(self.ief_log) if self.ief_log.exists() else []
        mock_requests = read_jsonl(self.mock_log) if self.mock_log.exists() else []
        provider_routing = read_json(self.provider_routing_file) if self.provider_routing_file.exists() else None
        velona_proxy_events = read_jsonl(self.velona_proxy_log) if self.velona_proxy_log.exists() else []
        velona_ledger = None
        if self.velona_ledger_path is not None and Path(self.velona_ledger_path).is_file():
            try:
                velona_ledger = read_json(Path(self.velona_ledger_path))
            except Exception:
                velona_ledger = None
        velona_proxy_err_tail = _read_text_tail(self.engine_dir / "proxy.err", 2000) if self.velona_proxy_port else ""
        serve_log_tail = _read_text_tail(self.serve_log, 4000)
        mock_err_tail = _read_text_tail(self.mock_err, 2000) if self.mock_err.exists() else ""
        idle_msgs = []
        for m in messages:
            if isinstance(m, dict) and m.get("type") == "idle":
                idle_msgs.append(m)
        outcome = idle_msgs[-1].get("outcome") if idle_msgs else None
        return {
            "session_id": sid,
            "messages": messages,
            "idle_outcome": outcome,
            "started_at": started_at,
            "prompt_started_at": prompt_started,
            "ended_at": ended_at,
            "limit_triggered": self.limit_triggered,
            "interrupted_by_lab": self.interrupted_by_lab,
            "forced_termination": self.forced_termination,
            "permission_decisions": self.permission_decisions,
            "runtime_budget_events": self.runtime_budget_events,
            "runtime": runtime_state,
            "runtime_wait": runtime_wait,
            "ief_events": ief_events,
            "mock_requests": mock_requests,
            "provider_routing": provider_routing,
            "velona_proxy_events": velona_proxy_events,
            "velona_ledger": velona_ledger,
            "velona_proxy_err_tail": velona_proxy_err_tail,
            "serve_log_tail": serve_log_tail,
            "mock_err_tail": mock_err_tail,
            "session_done": session_done,
            "engine_died": engine_died,
        }

    def close(self) -> None:
        # Stop engine process tree, mock process, and any trial-marker tool child (incl. interrupted shells).
        try:
            if self.serve is not None:
                kill_tree(self.serve.pid)
                try:
                    self.serve.wait(timeout=5)
                except Exception:
                    pass
                self.serve = None
        except Exception:
            pass
        try:
            if self.mock is not None:
                try:
                    self.mock.terminate()
                    self.mock.wait(timeout=4)
                except Exception:
                    try:
                        self.mock.kill()
                    except Exception:
                        pass
                self.mock = None
        except Exception:
            pass
        try:
            if self.proxy is not None:
                try:
                    self.proxy.terminate()
                    self.proxy.wait(timeout=4)
                except Exception:
                    try:
                        self.proxy.kill()
                    except Exception:
                        pass
                self.proxy = None
        except Exception:
            pass
        kill_marker_processes(f"athelia-lab-{self.trial_id}")
        for f in [self.serve_out_f, self.mock_out_f, self.mock_err_f, self.proxy_out_f, self.proxy_err_f]:
            try:
                if f:
                    f.close()
            except Exception:
                pass
        self.serve_out_f = self.mock_out_f = self.mock_err_f = self.proxy_out_f = self.proxy_err_f = None
