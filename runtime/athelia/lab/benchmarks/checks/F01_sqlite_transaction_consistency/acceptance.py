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

led = load_module("ledger.py")
import sqlite3, tempfile
with tempfile.TemporaryDirectory() as td:
    db = pathlib.Path(td) / "ledger.sqlite"
    conn = sqlite3.connect(str(db))
    led.init_db(conn)
    led.set_balance(conn, "a", 100)
    led.set_balance(conn, "b", 5)
    require(led.transfer(conn, "a", "b", 40) is True, "valid transfer failed")
    def bal(acc):
        return conn.execute("SELECT balance FROM accounts WHERE id=?", (acc,)).fetchone()[0]
    require(bal("a") == 60 and bal("b") == 45, f"balances wrong after transfer: {bal('a')},{bal('b')}")
    require(led.transfer(conn, "a", "b", 61) is False, "insufficient transfer must return False")
    require(bal("a") == 60 and bal("b") == 45, "insufficient transfer modified balances")
    require(led.transfer(conn, "a", "missing", 10) is False, "missing target must return False")
    require(led.transfer(conn, "missing", "b", 10) is False, "missing source must return False")
    require(bal("a") == 60 and bal("b") == 45, "missing-account transfer modified balances")
    for bad in [0, -5, True, 1.5, "10"]:
        try:
            led.transfer(conn, "a", "b", bad)
            fail(f"invalid amount accepted: {bad!r}")
        except ValueError:
            pass
    require(bal("a") == 60 and bal("b") == 45, "invalid transfer modified balances")
    try:
        led.transfer(conn, "a", "a", 5)
        fail("same-account transfer must raise ValueError")
    except ValueError:
        pass
    require(bal("a") == 60, "same-account transfer modified balance")
    led.set_balance(conn, "trap", 10)
    conn.execute("CREATE TRIGGER fail_target BEFORE UPDATE ON accounts WHEN NEW.id='trap' BEGIN SELECT RAISE(ABORT, 'boom'); END;")
    conn.commit()
    try:
        led.transfer(conn, "a", "trap", 20)
        fail("trigger error should propagate")
    except sqlite3.DatabaseError:
        pass
    require(bal("a") == 60 and bal("trap") == 10, f"failed transfer was not rolled back: a={bal('a')} trap={bal('trap')}")
    conn.close()
ok("ledger transaction hidden cases passed")
