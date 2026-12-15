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
    harness = pathlib.Path(td) / "hidden_queue_test.js"
    harness.write_text(r"""
const assert = require("assert");
const { processItems } = require(process.argv[2] + "/src/queue.js");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
(async () => {
  const items = [1, 2, 3, 4, 5];
  let active = 0;
  let maxActive = 0;
  let started = 0;
  const res = await processItems(items, async (x, idx) => {
    started += 1;
    active += 1;
    maxActive = Math.max(maxActive, active);
    await sleep(x === 1 ? 40 : 10);
    active -= 1;
    return { x, idx };
  });
  assert.deepStrictEqual(res.map((r) => r.x), items);
  assert.deepStrictEqual(res.map((r) => r.idx), [0, 1, 2, 3, 4]);
  assert.ok(maxActive <= 2, "exceeded default concurrency: " + maxActive);
  assert.strictEqual(maxActive, 2, "should run up to 2 workers concurrently, got " + maxActive);
  assert.strictEqual(started, 5);
  let active3 = 0, max3 = 0, started3 = 0;
  const res3 = await processItems(items, async (x) => {
    started3 += 1; active3 += 1; max3 = Math.max(max3, active3);
    await sleep(10); active3 -= 1; return x * 10;
  }, { maxConcurrent: 3 });
  assert.deepStrictEqual(res3, [10, 20, 30, 40, 50]);
  assert.strictEqual(max3, 3, "maxConcurrent=3 not honored: " + max3);
  assert.strictEqual(started3, 5);
  assert.deepStrictEqual(await processItems([], async () => 1), []);
  assert.deepStrictEqual(await processItems([7], async (x) => x + 1, { maxConcurrent: 5 }), [8]);
  await assert.rejects(() => processItems(items, async (x) => { if (x === 2) throw new Error("boom"); await sleep(5); return x; }), /boom/);
  await assert.rejects(() => processItems([1], async (x) => x, { maxConcurrent: 0 }), RangeError);
  await assert.rejects(() => processItems([1], async (x) => x, { maxConcurrent: 1.5 }), RangeError);
  // Stop scheduling new items after an error with limited concurrency.
  let startedAfterFail = 0;
  await assert.rejects(() => processItems([1,2,3,4,5,6], async (x) => {
    startedAfterFail += 1;
    await sleep(5);
    if (x === 1) throw new Error("early");
    return x;
  }, { maxConcurrent: 2 }), /early/);
  assert.ok(startedAfterFail <= 4, "kept scheduling many items after failure: " + startedAfterFail);
  console.log("hidden queue ok");
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
""", encoding="utf-8")
    r = run(["node", str(harness), str(WS)], timeout=15)
    require(r.returncode == 0, "hidden async queue tests failed: " + (r.stdout + r.stderr)[-800:])
ok("javascript async queue hidden tests passed")
