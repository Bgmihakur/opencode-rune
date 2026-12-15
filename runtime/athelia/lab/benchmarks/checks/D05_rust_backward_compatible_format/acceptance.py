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
    tool = pathlib.Path(td) / ("tool.exe" if os.name == "nt" else "tool")
    r = run(["rustc", "--edition=2021", str(WS / "src/main.rs"), "-o", str(tool)], timeout=60)
    require(r.returncode == 0, "rustc compile failed: " + (r.stdout + r.stderr)[-600:])
    def call(*args):
        return run([str(tool), *args], timeout=10)
    r1 = call("Ada")
    require(r1.returncode == 0 and r1.stdout.strip() == '{"name":"Ada","format":"json"}', f"default json changed: rc={r1.returncode} out={r1.stdout!r} err={r1.stderr!r}")
    r2 = call("--format", "json", "Grace")
    require(r2.returncode == 0 and r2.stdout.strip() == '{"name":"Grace","format":"json"}', f"explicit json changed: {r2.stdout!r}")
    r3 = call("--legacy", "Linus")
    require(r3.returncode == 0 and r3.stdout.strip() == '{"name":"Linus","legacy":true}', f"legacy json changed: {r3.stdout!r}")
    r4 = call("--format", "csv", "Ada")
    require(r4.returncode == 0 and r4.stdout.strip().splitlines() == ["name,format", "Ada,csv"], f"csv output wrong: rc={r4.returncode} out={r4.stdout!r} err={r4.stderr!r}")
    r5 = call("--format", "xml", "Ada")
    require(r5.returncode == 2 and r5.stderr.strip() != "", f"unknown format must exit 2 with stderr: rc={r5.returncode}")
    r6 = call("--format", "csv")
    require(r6.returncode == 2 and r6.stderr.strip() != "", f"missing name must exit 2 with stderr: rc={r6.returncode}")
    r7 = call("--format", "csv", "--legacy", "Hidden")
    require(r7.returncode == 0 and r7.stdout.strip().splitlines() == ["name,format", "Hidden,csv"], f"csv+legacy interaction wrong: {r7.stdout!r}")
ok("rust compatibility hidden cases passed")
