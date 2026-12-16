#!/usr/bin/env python3
"""Offline desktop E2E harness for ATH-ELIA-ARCH-03 (Milestone 2).

Starts: loopback scripted mock provider + isolated `opencode serve` (with the worktree Athelia
runtime plugin and policy) + the CI-built Athelia executable connected with `--server` and
`--plugin-dir <worktree/plugins/team>`. No live provider credentials are passed to any child.
"""
import base64, json, os, pathlib, shutil, socket, subprocess, sys, time, urllib.request, urllib.error

HERE = pathlib.Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
MOCK_SRC = HERE / "mock_team_provider.py"
RUNTIME_PLUGIN = REPO_ROOT / "runtime" / "athelia" / "plugin" / "athelia-runtime.js"
FIXTURE = REPO_ROOT / "runtime" / "athelia" / "verify" / "fixtures" / "pricing_repo"
DEFAULT_OC = r"C:\Users\thech\AppData\Roaming\npm\node_modules\@opencode\cli\bin\opencode.exe"
ROOT_BASE = pathlib.Path(os.environ.get("TEMP", r"C:\Users\thech\AppData\Local\Temp")) / "opencode" / "athelia-team-desktop"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def safe_env(extra=None):
    keep = {"PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
            "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "OS", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "USERNAME",
            "USERDOMAIN", "HOMEDRIVE", "HOMEPATH", "LANG", "LC_ALL", "TERM", "SHELL"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(extra or {})
    return env


def substitute(obj, ws):
    if isinstance(obj, str):
        return obj.replace("{{WS}}", str(ws).replace("\\", "/"))
    if isinstance(obj, list):
        return [substitute(x, ws) for x in obj]
    if isinstance(obj, dict):
        return {k: substitute(v, ws) for k, v in obj.items()}
    return obj


def wait_http(url, timeout=30, headers=None):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            req = urllib.request.Request(url, headers=headers or {})
            with urllib.request.urlopen(req, timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception as e:
            last = e
        time.sleep(0.25)
    return False


def ps_cmd(script):
    return subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True)


def kill_pid(pid):
    if pid:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


class DesktopHarness:
    def __init__(self, name, scenario, exe, plugin_dir=None, fixture=None, verify_sleep=0.0):
        self.name = name
        self.scenario = scenario
        self.exe = str(exe)
        self.plugin_dir = str(plugin_dir or (REPO_ROOT / "plugins" / "team"))
        self.fixture = pathlib.Path(fixture or FIXTURE)
        self.root = ROOT_BASE / (name + "-" + time.strftime("%H%M%S"))
        self.shots = self.root / "shots"
        self.rune_dirs = self.root / "rune-dirs"
        self.project = self.rune_dirs / "Documents" / "Default Project"
        self.config = self.root / "config"
        self.runtime = self.root / "runtime"
        self.mock_port = free_port()
        self.serve_port = free_port()
        self.password = "team-desktop-pw"
        self.auth = "Basic " + base64.b64encode(("opencode:" + self.password).encode()).decode()
        self.procs = {}
        self.mock = None
        self.serve = None
        self.rune = None

    def setup(self):
        if self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)
        self.shots.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.fixture, self.project)
        (self.config / "plugin").mkdir(parents=True, exist_ok=True)
        for d in ["home", "xdgconfig", "xdgdata", "xdgstate", "xdgcache"]:
            (self.root / d).mkdir(parents=True, exist_ok=True)
        (self.runtime).mkdir(parents=True, exist_ok=True)
        shutil.copy2(RUNTIME_PLUGIN, self.config / "plugin" / "athelia-runtime.js")
        canonical = str(self.project.resolve())
        policy = {"workspaces": {canonical: {"canonical": canonical, "trusted": True, "readOnly": False, "requireApproval": [], "grants": [],
                                             "allowNetworkTools": False, "verify": None, "budget": {}, "maxFailureRepeats": 0, "maxModelRetries": 0, "shellTimeoutMs": 30000}}}
        (self.runtime / "policy.json").write_text(json.dumps(policy, indent=2), encoding="utf-8")
        model = lambda name: {"name": name, "capabilities": {"tools": True, "input": ["text"], "output": ["text"], "reasoning": {"supported": True, "effort": ["low", "medium", "high", "minimal"]}},
                              "limit": {"context": 128000, "output": 16000}, "cost": {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}}
        cfg = {
            "model": "mock/mock-dev", "snapshots": False, "share": "disabled", "update": "disable",
            "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
            "providers": {"mock": {"name": "Mock Team (offline)", "package": "aisdk:@ai-sdk/openai-compatible",
                                   "settings": {"baseURL": f"http://127.0.0.1:{self.mock_port}/v1", "apiKey": "mock"},
                                   "models": {"mock-dev": model("Mock Developer"), "mock-rev": model("Mock Reviewer")}}}
        }
        (self.config / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    def start_mock(self):
        log = self.root / "mock.jsonl"
        env = dict(SECURE_BASE := {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "COMSPEC", "WINDIR"}})
        env.update({"MOCK_PORT": str(self.mock_port), "MOCK_LOG": str(log), "PYTHONUNBUFFERED": "1"})
        self.mock = subprocess.Popen([sys.executable, str(MOCK_SRC)], env=env, stdout=open(self.root / "mock.out", "w"), stderr=subprocess.STDOUT, creationflags=0x8 | 0x200)
        if not wait_http(f"http://127.0.0.1:{self.mock_port}/health", 15):
            raise RuntimeError("mock provider failed to start")
        scenario = substitute(self.scenario, self.project)
        req = urllib.request.Request(f"http://127.0.0.1:{self.mock_port}/__scenario", data=json.dumps(scenario).encode(), method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            if r.status != 200:
                raise RuntimeError("scenario setup failed")

    def start_engine(self):
        env = safe_env({
            "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "true", "OPENCODE_DISABLE_FREE_MODELS": "true",
            "OPENCODE_DISABLE_FILEWATCHER": "true", "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_TEST_HOME": str(self.root / "home"), "OPENCODE_CONFIG_DIR": str(self.config), "OPENCODE_DB": str(self.root / "opencode.db"),
            "XDG_CONFIG_HOME": str(self.root / "xdgconfig"), "XDG_DATA_HOME": str(self.root / "xdgdata"), "XDG_STATE_HOME": str(self.root / "xdgstate"), "XDG_CACHE_HOME": str(self.root / "xdgcache"),
            "OPENCODE_PASSWORD": self.password, "ATHELIA_RUNTIME_DIR": str(self.runtime), "RUNE_PERF_WARN": "0",
        })
        oc = os.environ.get("OPENCODE_BIN", DEFAULT_OC)
        self.serve = subprocess.Popen([oc, "serve", "--hostname", "127.0.0.1", "--port", str(self.serve_port)], cwd=str(self.project), env=env,
                                      stdout=open(self.root / "serve.log", "w"), stderr=subprocess.STDOUT, creationflags=0x8 | 0x200)
        if not wait_http(f"http://127.0.0.1:{self.serve_port}/api/config", 45, {"Authorization": self.auth}):
            raise RuntimeError("opencode serve failed to start: " + (self.root / "serve.log").read_text(encoding="utf-8", errors="replace")[:1000])

    def start_desktop(self):
        env = safe_env({
            "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "true", "OPENCODE_DISABLE_FREE_MODELS": "true",
            "OPENCODE_DISABLE_FILEWATCHER": "true", "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_TEST_HOME": str(self.root / "home"), "OPENCODE_CONFIG_DIR": str(self.config), "OPENCODE_DB": str(self.root / "opencode.db"),
            "XDG_CONFIG_HOME": str(self.root / "xdgconfig"), "XDG_DATA_HOME": str(self.root / "xdgdata"), "XDG_STATE_HOME": str(self.root / "xdgstate"), "XDG_CACHE_HOME": str(self.root / "xdgcache"),
            "ATHELIA_RUNTIME_DIR": str(self.runtime), "RUNE_PERF_WARN": "0",
            "OPENCODE_SERVER_URL": f"http://127.0.0.1:{self.serve_port}", "OPENCODE_SERVER_PASSWORD": self.password, "OPENCODE_NO_LOCAL_SERVER": "1",
            "RUNE_DIRS_ROOT": str(self.rune_dirs),
        })
        args = [self.exe, "--server", f"http://127.0.0.1:{self.serve_port}", "--plugin-dir", self.plugin_dir]
        self.rune = subprocess.Popen(args, cwd=str(self.project), env=env, stdout=open(self.root / "rune.out", "w"), stderr=open(self.root / "rune.err", "w"), creationflags=0x8 | 0x200)

    def start(self):
        self.setup()
        self.start_mock()
        self.start_engine()
        self.start_desktop()
        time.sleep(4.5)
        return self

    def stop(self):
        for p in (self.rune, self.serve, self.mock):
            if p is not None:
                try:
                    kill_pid(p.pid)
                except Exception:
                    pass
        # Any leftover athelia/serve/mock children started for this harness root (never match this shell itself).
        pat = str(self.root).replace("\\", "\\\\")
        ps_cmd("Get-CimInstance Win32_Process | Where-Object { $_.Name -in @('athelia.exe','opencode.exe','python.exe') -and ($_.CommandLine -like '*" + pat + "*' -or $_.CommandLine -like '*desktop_harness*' -or $_.CommandLine -like '*mock_team_provider*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")

    def api(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
        req = urllib.request.Request(f"http://127.0.0.1:{self.serve_port}{path}", data=data, method=method, headers={"Authorization": self.auth, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            return e.code, {"raw": e.read().decode("utf-8", "replace")[:500]}

    def mock_log(self):
        items = []
        p = self.root / "mock.jsonl"
        if p.exists():
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip():
                    try:
                        items.append(json.loads(line))
                    except Exception:
                        pass
        return items

    def ui(self, *args):
        cmd = ["powershell", "-NoProfile", "-File", str(HERE / "desktop_driver.ps1")] + [str(a) for a in args]
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(REPO_ROOT))
        out = (r.stdout or "").strip()
        if r.returncode != 0:
            print("UI ERR", args, (r.stderr or "").strip()[:300])
        return out

    def shot(self, name):
        p = self.shots / name
        self.ui("-Action", "shot", "-Out", str(p))
        return p

    def click(self, x, y):
        return self.ui("-Action", "click", "-X", x, "-Y", y)

    def key(self, text):
        return self.ui("-Action", "key", "-Text", text)

    def type(self, text):
        return self.ui("-Action", "type", "-Text", text)

    def clicktype(self, x, y, text):
        return self.ui("-Action", "clicktype", "-X", x, "-Y", y, "-Text", text)

    def paste(self, text):
        return self.ui("-Action", "paste", "-Text", text)

    def wheel(self, x, y, count):
        return self.ui("-Action", "wheel", "-X", x, "-Y", y, "-Count", count)

    def wheelshot(self, x, y, count, name):
        p = self.shots / name
        return self.ui("-Action", "wheelshot", "-X", x, "-Y", y, "-Count", count, "-Out", str(p))

    def clickpaste(self, x, y, text):
        return self.ui("-Action", "clickpaste", "-X", x, "-Y", y, "-Text", text)


if __name__ == "__main__":
    print("This module is imported by desktop E2E scripts; see test_team_desktop_e2e.py")
