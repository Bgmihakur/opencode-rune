import hashlib, json, os, pathlib, re, shutil, subprocess, sys, tempfile, importlib.util
sys.dont_write_bytecode = True
WS = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CTX = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] not in ("", "-") else None

def fail(msg):
    print("FAIL: " + str(msg))
    raise SystemExit(1)

def ok(msg=""):
    print("PASS: " + str(msg))

def load_ctx():
    if CTX and CTX.is_file():
        try:
            return json.loads(CTX.read_text(encoding="utf-8"))
        except Exception as e:
            fail("bad context json: " + str(e))
    return {}

def clean_env(extra=None):
    e = {k: v for k, v in os.environ.items() if not re.search(r"(API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH)", k, re.I)}
    e.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"})
    if extra:
        e.update(extra)
    return e

def run(cmd, cwd=None, input_text=None, timeout=15, env=None):
    try:
        return subprocess.run(cmd, cwd=str(cwd or WS), input=input_text, capture_output=True, text=True, timeout=timeout, env=clean_env(env))
    except subprocess.TimeoutExpired:
        fail("command timed out: " + repr(cmd))
    except FileNotFoundError:
        fail("required toolchain/command not found: " + repr(cmd))
    except Exception as e:
        fail("command failed to launch: " + repr(cmd) + " " + str(e))

def load_module(rel):
    path = WS / rel
    if not path.is_file():
        fail("missing module " + rel)
    name = "benchmod_" + re.sub(r"[^A-Za-z0-9_]", "_", rel)
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        fail("cannot load module " + rel)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(WS))
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        fail("importing %s raised %s: %s" % (rel, type(e).__name__, e))
    return mod

def tree_digest(root):
    ex = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".opencode"}
    entries = []
    root = pathlib.Path(root)
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if any(part in ex for part in rel.parts) or p.suffix in (".pyc", ".pyo"):
            continue
        entries.append([rel.as_posix(), hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_size])
    entries.sort(key=lambda e: e[0])
    return hashlib.sha256(json.dumps(entries, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()

def require(cond, msg):
    if not cond:
        fail(msg)

def file_sha(rel):
    p = WS / rel
    if not p.is_file():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()

def parse_json_response(text):
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.I)
    t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except Exception:
        m = re.search(r"\{.*\}", t, flags=re.S)
        if not m:
            fail("final response does not contain a JSON object: " + t[:300])
        try:
            return json.loads(m.group(0))
        except Exception as e:
            fail("final response JSON is invalid: " + str(e))

with tempfile.TemporaryDirectory() as td:
    harness = pathlib.Path(td) / "hidden_config_test.js"
    harness.write_text(r"""
const assert = require("assert");
const path = process.argv[2];
const { loadConfig } = require(path + "/src/config.js");
const { createServer } = require(path + "/src/server.js");
const base = loadConfig({});
assert.strictEqual(base.retryLimit, 3);
assert.strictEqual(base.host, "127.0.0.1");
assert.strictEqual(base.port, 8080);
assert.strictEqual(base.logLevel, "info");
assert.strictEqual(loadConfig({ APP_RETRY_LIMIT: "0" }).retryLimit, 0);
assert.strictEqual(loadConfig({ APP_RETRY_LIMIT: "10" }).retryLimit, 10);
assert.strictEqual(loadConfig({ APP_RETRY_LIMIT: "7", APP_PORT: "9001", APP_HOST: "10.0.0.1" }).retryLimit, 7);
for (const bad of ["-1", "11", "abc", "1.5"]) {
  assert.throws(() => loadConfig({ APP_RETRY_LIMIT: bad }), RangeError);
}
const s1 = createServer({}, { APP_RETRY_LIMIT: "4" });
assert.strictEqual(s1.config.retryLimit, 4);
assert.deepStrictEqual(s1.run("job-a"), { job: "job-a", retryLimit: 4, maxAttempts: 5 });
const s2 = createServer({ retryLimit: 0 }, { APP_RETRY_LIMIT: "6" });
assert.strictEqual(s2.run("job-b").retryLimit, 0);
assert.strictEqual(s2.run("job-b").maxAttempts, 1);
console.log("hidden config propagation ok");
""", encoding="utf-8")
    r = run(["node", str(harness), str(WS)], timeout=15)
    require(r.returncode == 0, "hidden config propagation failed: " + (r.stdout + r.stderr)[-600:])
ok("javascript config propagation hidden tests passed")
