"""Offline verification harness for the Athelia runtime plugin (engine-level, loopback only).

Starts a scripted OpenAI-compatible mock + an isolated `opencode serve` with the
runtime plugin installed into its isolated config dir. No live provider traffic.
"""
import base64, json, os, pathlib, shutil, socket, subprocess, sys, tempfile, time, urllib.request, urllib.error

HERE = pathlib.Path(__file__).resolve().parent
PLUGIN = HERE.parent / "plugin" / "athelia-runtime.js"
FIXTURE = HERE / "fixtures" / "pricing_repo"
OC = shutil.which("opencode") or r"C:\Users\thech\AppData\Roaming\npm\node_modules\@opencode\cli\bin\opencode.exe"
PW = "local-spike-pw"
AUTH = "Basic " + base64.b64encode(f"opencode:{PW}".encode()).decode()
RUNS_ROOT = pathlib.Path(tempfile.gettempdir()) / "athelia-runtime-verify"
TEST_SECRET_VALUE = "athelia-secret-token-9f3b1c7d"

OLD = '    # Legacy path kept for backwards compatibility with the old web checkout.\n    rate = Decimal("0") if tax_rate is None else Decimal(str(tax_rate))'
NEW = '    rate = Decimal(str(settings.DEFAULT_TAX_RATE)) if tax_rate is None else Decimal(str(tax_rate))'


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def read_jsonl(p):
    out = []
    p = pathlib.Path(p)
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out


def wait_for(fn, timeout=20.0, interval=0.1):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            v = fn()
            if v:
                return v
            last = v
        except Exception as e:
            last = e
        time.sleep(interval)
    return last


def edit_step(new=NEW, old=OLD, path="pricing.py"):
    return {"tool": "edit", "args": {"path": path, "oldString": old, "newString": new}}


def shell_step(command, **kw):
    d = {"tool": "shell", "args": {"command": command}}
    d.update(kw)
    return d


class Run:
    def __init__(self, name, script=None, policy=None, trust=None, env=None, keep_work=False, git_init=False):
        self.name = name
        self.dir = RUNS_ROOT / name
        self.work = self.dir / "work"
        self.cfg = self.dir / "config"
        self.runtime = self.dir / "runtime"
        self.log_path = self.dir / "mock.jsonl"
        self.plugin_log = self.dir / "plugin-console.log"
        self.script = script if script is not None else {"steps": []}
        self.policy = policy
        self.trust = trust
        self.extra_env = env or {}
        self.keep_work = keep_work
        self.git_init = git_init
        self.mock_port = free_port()
        self.serve_port = free_port()
        self.mock = None
        self.serve = None
        self.serve_log = self.dir / "serve.out"

    # ---- lifecycle -------------------------------------------------------------------------
    def setup(self):
        if self.dir.exists():
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{self.dir}*' -and $_.Name -match 'opencode|python' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"],
                           capture_output=True)
            time.sleep(0.3)
            shutil.rmtree(self.dir, ignore_errors=True)
        (self.work / "tests").mkdir(parents=True)
        for rel in ["settings.py", "pricing.py", "checkout.py", "manual.md", "tests/test_checkout.py"]:
            shutil.copy2(FIXTURE / rel, self.work / rel)
        if self.git_init:
            self.git("init", "-b", "main")
            self.git("config", "user.email", "fixture@athelia.local")
            self.git("config", "user.name", "Fixture")
            self.git("add", "-A")
            self.git("commit", "-m", "fixture baseline")
        (self.cfg / "plugin").mkdir(parents=True, exist_ok=True)
        shutil.copy2(PLUGIN, self.cfg / "plugin" / "athelia-runtime.js")
        cfg = {
            "model": "mock/mock-1#low", "snapshots": False, "share": "disabled", "update": "disable",
            "experimental": {"full_codemode": False},
            "instructions": [str(self.work / "manual.md")],
            "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
            "providers": {"mock": {
                "name": "Mock (offline)", "package": "aisdk:@ai-sdk/openai-compatible",
                "settings": {"baseURL": f"http://127.0.0.1:{self.mock_port}/v1", "apiKey": "mock"},
                "models": {"mock-1": {
                    "name": "Mock 1",
                    "capabilities": {"tools": True, "input": ["text"], "output": ["text"],
                                     "reasoning": {"supported": True, "effort": ["low", "medium", "high", "minimal"]}},
                    "limit": {"context": 128000, "output": 16000},
                    "settings": {"temperature": 0.2},
                    "variants": [{"id": "low", "settings": {"reasoningEffort": "low"}},
                                 {"id": "high", "settings": {"reasoningEffort": "high"}}],
                    "cost": {"input": 1.0, "output": 2.0, "cache": {"read": 0.1, "write": 1.25}},
                }},
            }},
        }
        (self.cfg / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        for d in ["home", "xdgconfig", "xdgdata", "xdgstate", "xdgcache", "runtime"]:
            (self.dir / d).mkdir(exist_ok=True)
        script_file = self.dir / "script.json"
        script_file.write_text(json.dumps(self.script, indent=2), encoding="utf-8")
        self.script_file = script_file
        if self.policy is not None:
            self.write_policy(self.policy)
        if self.trust is not None:
            self.write_trust(self.trust)
        me = dict(os.environ, MOCK_PORT=str(self.mock_port), MOCK_LOG=str(self.log_path), SCRIPT_FILE=str(script_file),
                  PYTHONUNBUFFERED="1", MOCK_DELAY_SECONDS=os.environ.get("RT_MOCK_DELAY", "0"))
        me.pop("OPENAI_API_KEY", None)
        self.mock = subprocess.Popen([sys.executable, str(HERE / "scripted_mock.py")], env=me,
                                     stdout=open(self.dir / "mock.out", "w"), stderr=open(self.dir / "mock.err", "w"),
                                     creationflags=0x8 | 0x200)
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.mock_port}/health", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.2)
        self.env = dict(os.environ)
        self.env.update({
            "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "true", "OPENCODE_DISABLE_FREE_MODELS": "true",
            "OPENCODE_DISABLE_FILEWATCHER": "true", "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_TEST_HOME": str(self.dir / "home"), "OPENCODE_CONFIG_DIR": str(self.cfg), "OPENCODE_DB": str(self.dir / "opencode.db"),
            "XDG_CONFIG_HOME": str(self.dir / "xdgconfig"), "XDG_DATA_HOME": str(self.dir / "xdgdata"),
            "XDG_STATE_HOME": str(self.dir / "xdgstate"), "XDG_CACHE_HOME": str(self.dir / "xdgcache"),
            "OPENCODE_PASSWORD": PW, "ATHELIA_RUNTIME_DIR": str(self.runtime), "ATHELIA_TEST_SECRET": TEST_SECRET_VALUE,
            "RUNE_PERF_WARN": "0",
        })
        self.env.update(self.extra_env)
        for k in ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"]:
            self.env.pop(k, None)
        self.start_serve()
        return self

    def start_serve(self, timeout=60):
        self.serve_out = open(self.dir / "serve.out" if not self.serve_out_exists else self.dir / "serve2.out", "a", encoding="utf-8")
        self.serve_out_exists = True
        self.serve = subprocess.Popen([OC, "serve", "--hostname", "127.0.0.1", "--port", str(self.serve_port)],
                                      cwd=str(self.work), env=self.env, stdout=self.serve_out, stderr=subprocess.STDOUT,
                                      creationflags=0x8 | 0x200)
        ok = False
        for _ in range(int(timeout / 0.5)):
            try:
                st, _ = self.api("GET", "/api/config", timeout=4)
                if st == 200:
                    ok = True
                    break
            except Exception:
                pass
            time.sleep(0.5)
        if not ok:
            raise RuntimeError(f"opencode serve did not start for {self.name}")
        time.sleep(0.8)

    serve_out_exists = False

    def stop_serve(self, hard=True):
        if self.serve:
            subprocess.run(["taskkill", "/PID", str(self.serve.pid), "/T", "/F"], capture_output=True)
            try:
                self.serve.wait(timeout=5)
            except Exception:
                pass
            self.serve = None

    def restart_serve(self):
        self.stop_serve()
        time.sleep(1.0)
        self.start_serve()

    def close(self):
        self.stop_serve()
        if self.mock:
            try:
                self.mock.terminate()
                self.mock.wait(timeout=5)
            except Exception:
                try:
                    self.mock.kill()
                except Exception:
                    pass
            self.mock = None
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        f"Get-CimInstance Win32_Process | Where-Object {{ $_.Name -eq 'opencode-pty.exe' -and $_.CommandLine -like '*{self.dir}*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"],
                       capture_output=True)

    # ---- files -----------------------------------------------------------------------------
    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.work), *args], capture_output=True, text=True)

    def read_work(self, rel):
        return (self.work / rel).read_text(encoding="utf-8")

    def write_work(self, rel, text):
        p = self.work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def reset_script(self, steps):
        # Accepts either a list of steps or a full script document {"steps": [...]} / {"scripts": [...]}.
        doc = dict(steps) if isinstance(steps, dict) else {"steps": steps}
        self.script = doc
        self.script_file.write_text(json.dumps(self.script, indent=2), encoding="utf-8")
        req = urllib.request.Request(f"http://127.0.0.1:{self.mock_port}/__reset", data=json.dumps(doc).encode(), method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode())

    def write_policy(self, doc):
        (self.runtime / "policy.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")

    def write_trust(self, trusted_roots):
        if isinstance(trusted_roots, str):
            trusted_roots = [trusted_roots]
        (self.runtime / "trust.json").write_text(json.dumps({"trusted": trusted_roots}, indent=2), encoding="utf-8")

    def write_grants(self, grants):
        (self.runtime / "runtime-grants.json").write_text(json.dumps({"grants": grants}, indent=2), encoding="utf-8")

    def set_policy(self, policy):
        self.write_policy(policy)
        self.policy = policy

    # ---- API -------------------------------------------------------------------------------
    def api(self, method, path, body=None, timeout=30):
        url = f"http://127.0.0.1:{self.serve_port}{path}"
        data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
        req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": AUTH, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"error": raw[:600]}
        except Exception as e:
            return "ERR", {"error": str(e)[:300]}

    def create_session(self, title="Runtime test", agent="build", variant="low"):
        st, resp = self.api("POST", "/api/session", {"title": title, "agent": agent, "model": {"id": "mock-1", "providerID": "mock", "variant": variant}})
        sid = (resp.get("data") or {}).get("id")
        if not sid:
            raise RuntimeError(f"session create failed: {resp}")
        return sid

    def prompt(self, sid, text):
        return self.api("POST", f"/api/session/{sid}/prompt", {"text": text})

    def active_sessions(self):
        st, resp = self.api("GET", "/api/session/active", timeout=10)
        return (resp.get("data") or {}) if isinstance(resp, dict) else {}

    def wait_idle(self, sid, timeout=60):
        ok = wait_for(lambda: sid not in self.active_sessions(), timeout=timeout, interval=0.15)
        return bool(ok)

    def permissions(self, sid):
        st, resp = self.api("GET", f"/api/session/{sid}/permission", timeout=10)
        return resp.get("data") or [] if isinstance(resp, dict) else []

    def wait_permission(self, sid, timeout=20):
        return wait_for(lambda: (self.permissions(sid) or [None])[0], timeout=timeout, interval=0.2)

    def reply_permission(self, sid, rid, decision, message=None):
        body = {"decision": decision}
        if message:
            body["message"] = message
        return self.api("POST", f"/api/session/{sid}/permission/{rid}/reply", body, timeout=15)

    def interrupt(self, sid):
        return self.api("POST", f"/api/session/{sid}/interrupt", {}, timeout=15)

    def messages(self, sid):
        st, resp = self.api("GET", f"/api/session/{sid}/message", timeout=15)
        return resp.get("data") if isinstance(resp, dict) else resp

    def context(self, sid):
        st, resp = self.api("GET", f"/api/session/{sid}/context", timeout=15)
        return resp

    def mock_requests(self):
        return read_jsonl(self.log_path)

    def journal(self):
        return read_jsonl(self.runtime / "journal.jsonl")

    def events(self, name, **match):
        out = []
        for e in self.journal():
            if e.get("event") != name:
                continue
            if all(e.get(k) == v for k, v in match.items()):
                out.append(e)
        return out

    def recovery(self):
        p = self.runtime / "recovery.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def state(self):
        p = self.runtime / "state.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def plugin_console(self):
        return pathlib.Path(self.serve_log).read_text(encoding="utf-8", errors="replace") if pathlib.Path(self.serve_log).exists() else ""
