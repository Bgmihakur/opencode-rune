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

j = load_module("journal.py")
import tempfile
with tempfile.TemporaryDirectory() as td:
    p = pathlib.Path(td) / "j.jsonl"
    require(j.recover(str(p)) == [], "missing file should recover as empty")
    j.append_record(str(p), {"id": 1, "amount": 10})
    j.append_record(str(p), {"id": 2, "amount": 20})
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write("\n")  # blank line
        f.write('{"id": 3, "amo')
    recs = j.recover(str(p))
    require(recs == [{"id": 1, "amount": 10}, {"id": 2, "amount": 20}], f"trailing repair records wrong: {recs}")
    text_after = p.read_text(encoding="utf-8")
    require('"id": 3' not in text_after and text_after.count("{") == 2, f"trailing corruption was not repaired on disk: {text_after!r}")
    j.append_record(str(p), {"id": 4, "amount": 40})
    require(j.recover(str(p)) == [{"id": 1, "amount": 10}, {"id": 2, "amount": 20}, {"id": 4, "amount": 40}], "append after recovery wrong")
    # Valid final line without trailing newline must recover and append with newline boundary.
    p2 = pathlib.Path(td) / "j2.jsonl"
    p2.write_text('{"id": 1, "amount": 5}', encoding="utf-8", newline="\n")
    require(j.recover(str(p2)) == [{"id": 1, "amount": 5}], "valid last line without newline not recovered")
    j.append_record(str(p2), {"id": 2, "amount": 7})
    require(j.recover(str(p2)) == [{"id": 1, "amount": 5}, {"id": 2, "amount": 7}], "append after no-trailing-newline merged records")
    # Corrupt middle line raises ValueError and must not modify file.
    p3 = pathlib.Path(td) / "j3.jsonl"
    original = '{"id": 1, "amount": 5}\nnot-json\n{"id": 3, "amount": 7}\n'
    p3.write_text(original, encoding="utf-8", newline="\n")
    try:
        j.recover(str(p3))
        fail("corrupt middle line should raise ValueError")
    except ValueError:
        pass
    require(p3.read_text(encoding="utf-8") == original, "recover modified file on corrupt middle line")
    for bad in [{"id": "1", "amount": 2}, {"id": True, "amount": 2}, {"id": 1, "amount": 2.5}, {"id": 1}, "x"]:
        try:
            j.append_record(str(p), bad)
            fail(f"invalid record accepted: {bad!r}")
        except ValueError:
            pass
ok("journal recovery hidden cases passed")
