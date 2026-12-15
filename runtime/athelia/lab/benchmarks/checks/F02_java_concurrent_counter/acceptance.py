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
    tdp = pathlib.Path(td)
    r = run(["javac", "-d", str(tdp), str(WS / "Counter.java")], timeout=30)
    require(r.returncode == 0, "javac failed on Counter.java: " + (r.stdout + r.stderr)[-600:])
    harness = tdp / "HiddenCounterTest.java"
    harness.write_text("""
import java.util.concurrent.*;
public class HiddenCounterTest {
    public static void main(String[] args) throws Exception {
        Counter c = new Counter();
        int threads = 8;
        int perThread = 30000;
        ExecutorService pool = Executors.newFixedThreadPool(threads);
        CountDownLatch start = new CountDownLatch(1);
        CountDownLatch done = new CountDownLatch(threads);
        for (int t = 0; t < threads; t++) {
            pool.submit(() -> {
                try { start.await(); for (int i = 0; i < perThread; i++) c.increment(); }
                catch (Exception e) { throw new RuntimeException(e); }
                finally { done.countDown(); }
            });
        }
        start.countDown();
        if (!done.await(30, TimeUnit.SECONDS)) throw new RuntimeException("increments timed out");
        pool.shutdownNow();
        int got = c.get();
        if (got != threads * perThread) throw new RuntimeException("lost updates: expected " + (threads * perThread) + " got " + got);
        Counter r = new Counter();
        ExecutorService pool2 = Executors.newFixedThreadPool(4);
        CountDownLatch d2 = new CountDownLatch(4);
        for (int t = 0; t < 4; t++) {
            pool2.submit(() -> { try { for (int i = 0; i < 500; i++) r.reset(); } finally { d2.countDown(); } });
        }
        if (!d2.await(20, TimeUnit.SECONDS)) throw new RuntimeException("resets timed out");
        pool2.shutdownNow();
        if (r.get() != 0 || r.resetCount() != 2000) throw new RuntimeException("reset inconsistent: get=" + r.get() + " resets=" + r.resetCount());
        Counter s = new Counter();
        for (int i = 0; i < 5; i++) s.increment();
        if (s.get() != 5) throw new RuntimeException("single thread wrong");
        System.out.println("hidden java concurrency ok");
    }
}
""", encoding="utf-8")
    r2 = run(["javac", "-cp", str(tdp), "-d", str(tdp), str(harness)], timeout=30)
    require(r2.returncode == 0, "javac hidden harness failed: " + (r2.stdout + r2.stderr)[-600:])
    r3 = run(["java", "-cp", str(tdp), "HiddenCounterTest"], timeout=40)
    require(r3.returncode == 0 and "hidden java concurrency ok" in r3.stdout, "hidden Java concurrency test failed: " + (r3.stdout + r3.stderr)[-600:])
ok("java concurrency hidden cases passed")
