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
    exe = pathlib.Path(td) / ("dedup.exe" if os.name == "nt" else "dedup")
    r = run(["gcc", "-O2", "-std=c11", str(WS / "src/dedup.c"), "-o", str(exe)], timeout=30)
    require(r.returncode == 0, "gcc compile failed: " + (r.stdout + r.stderr)[-600:])
    for inp, exp in [
        ("0\n", ""),
        ("5\n1 2 1 3 2\n", "1 2 3"),
        ("6\n-1 0 -1 5 0 -7\n", "-1 0 5 -7"),
        ("4\n7 7 7 7\n", "7"),
    ]:
        rr = run([str(exe)], input_text=inp, timeout=5)
        require(rr.returncode == 0, f"dedup failed on small input {inp!r}")
        require(rr.stdout.strip() == exp, f"dedup output wrong for {inp!r}: {rr.stdout!r} expected {exp!r}")
    n = 300000
    mod = 150000
    vals = [(i * 17) % mod for i in range(n)]
    inp = str(n) + "\n" + " ".join(str(x) for x in vals) + "\n"
    exp = " ".join(str((i * 17) % mod) for i in range(mod))
    import time as _time
    t0 = _time.time()
    rr = run([str(exe)], input_text=inp, timeout=4)
    elapsed = _time.time() - t0
    require(rr.returncode == 0, "dedup failed/timed out on performance input: " + (rr.stderr or "")[-200:])
    require(rr.stdout.strip() == exp, "dedup output wrong on performance input")
    require(elapsed <= 2.0, f"dedup performance too slow: {elapsed:.2f}s for N={n} (limit 2s)")
ok(f"c dedup performance/correctness passed ({elapsed:.2f}s for N={n})")
