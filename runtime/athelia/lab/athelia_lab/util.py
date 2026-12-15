"""Shared utilities for the Athelia Intelligence Experimentation Laboratory.

Stdlib only. No network calls, no live provider access.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

IS_WINDOWS = os.name == "nt"

# ------------------------------------------------------------------------------------------------
# Hashing / canonical JSON
# ------------------------------------------------------------------------------------------------
def stable_json(value: Any) -> str:
    """Deterministic compact JSON used for fingerprints (matches runtime plugin stableStringify)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_json(value: Any) -> str:
    return sha256_text(stable_json(value))


EXCLUDED_TREE_PARTS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".opencode"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo"}


def iter_workspace_files(root: Path) -> list[Path]:
    root = Path(root)
    out = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if any(part in EXCLUDED_TREE_PARTS for part in rel.parts):
            continue
        if p.suffix in EXCLUDED_SUFFIXES:
            continue
        out.append(p)
    return out


def tree_digest(root: Path) -> str:
    """Digest matching the suite fixture digest format: sha256 of sorted [rel, sha256, size] list."""
    root = Path(root)
    entries = []
    for p in iter_workspace_files(root):
        rel = p.relative_to(root).as_posix()
        entries.append([rel, sha256_file(p), p.stat().st_size])
    entries.sort(key=lambda e: e[0])
    return sha256_text(json.dumps(entries, separators=(",", ":"), ensure_ascii=True))


def snapshot_workspace(root: Path) -> dict[str, Any]:
    root = Path(root)
    files: dict[str, dict[str, Any]] = {}
    for p in iter_workspace_files(root):
        rel = p.relative_to(root).as_posix()
        files[rel] = {"sha256": sha256_file(p), "bytes": p.stat().st_size}
    entries = [[rel, info["sha256"], info["bytes"]] for rel, info in sorted(files.items())]
    digest = sha256_text(json.dumps(entries, separators=(",", ":"), ensure_ascii=True))
    return {
        "tree_digest": digest,
        "file_count": len(files),
        "total_bytes": sum(i["bytes"] for i in files.values()),
        "files": files,
    }


# ------------------------------------------------------------------------------------------------
# Time / ports / processes
# ------------------------------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def now_ms() -> int:
    return int(time.time() * 1000)


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def wait_for(fn: Callable[[], Any], timeout: float = 20.0, interval: float = 0.15) -> Any:
    deadline = time.time() + timeout
    last: Any = None
    while time.time() < deadline:
        try:
            v = fn()
            if v:
                return v
            last = v
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(interval)
    return last


def kill_tree(pid: int | None) -> None:
    if not pid:
        return
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
        else:
            try:
                os.killpg(os.getpgid(pid), 15)
            except Exception:
                pass
            time.sleep(0.3)
            try:
                os.kill(pid, 9)
            except Exception:
                pass
    except Exception:
        pass


def kill_marker_processes(marker: str) -> None:
    """Kill test/tool processes whose command line contains a unique trial marker.

    Used after an interrupted trial to guarantee an orphaned shell child (for example an engine
    shell moved to the background) cannot outlive the disposable workspace.
    """
    if not marker or not re.fullmatch(r"[A-Za-z0-9._:-]+", marker):
        return
    try:
        if IS_WINDOWS:
            script = (
                "$m = '" + marker + "'; "
                "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like ('*' + $m + '*') -and "
                "$_.ProcessId -ne $PID -and $_.Name -match 'python|opencode|node' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, timeout=20)
        else:
            subprocess.run(["pkill", "-f", marker], capture_output=True, timeout=10)
    except Exception:
        pass


def sanitized_process_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    # Never pass live provider credentials into isolated experiment engine processes.
    key_re = re.compile(r"(API_?KEY|ACCESS_?TOKEN|AUTH_?TOKEN|SECRET|PASSWORD|PASSWD)", re.IGNORECASE)
    for k in list(env.keys()):
        if key_re.search(k):
            env.pop(k, None)
    if extra:
        env.update(extra)
    return env


# ------------------------------------------------------------------------------------------------
# Atomic file writes
# ------------------------------------------------------------------------------------------------
def _fsync_dir(path: Path) -> None:
    try:
        if not IS_WINDOWS:
            fd = os.open(str(path), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except Exception:
        pass


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_text(path, json.dumps(value, indent=2, ensure_ascii=False, sort_keys=False) + "\n")


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_jsonl(path: Path, max_lines: int | None = None) -> list[dict[str, Any]]:
    path = Path(path)
    out: list[dict[str, Any]] = []
    if not path.exists():
        return out
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return out
    if max_lines is not None:
        lines = lines[:max_lines]
    for line in lines:
        if not line.strip():
            continue
        try:
            v = json.loads(line)
            if isinstance(v, dict):
                out.append(v)
        except Exception:
            continue
    return out


def clip(text: Any, max_chars: int) -> str:
    s = text if isinstance(text, str) else str(text)
    if len(s) <= max_chars:
        return s
    return s[: max(0, max_chars - 28)] + f"...[truncated {len(s) - max_chars} chars]"


def remove_tree(path: Path) -> bool:
    path = Path(path)
    if not path.exists():
        return True
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return True
        except Exception:
            time.sleep(0.25 * (attempt + 1))
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass
    return not path.exists()


# ------------------------------------------------------------------------------------------------
# Redaction
# ------------------------------------------------------------------------------------------------
_TOKEN_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\boc_sk_[A-Za-z0-9_]+"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]+"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{12,}", re.IGNORECASE),
]
_SENSITIVE_ENV_RE = re.compile(r"(API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|COOKIE|AUTH)", re.IGNORECASE)
_SAFE_ENV_KEYS = {"PYTHONIOENCODING", "PYTHONUNBUFFERED", "ATHELIA_LAB_RUNS_DIR", "ATHELIA_RUNTIME_DIR"}
_SENSITIVE_FIELD_RE = re.compile(
    r"^(api[_-]?key|apikey|password|passwd|secret|client[_-]?secret|authorization|cookie|credential|"
    r"access[_-]?token|refresh[_-]?token|id[_-]?token|private[_-]?key|session[_-]?key)$",
    re.IGNORECASE,
)
_SAFE_FIELDS = {"tokens", "max_tokens", "output_tokens", "input_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens"}


class Redactor:
    def __init__(self, max_chars: int = 8192):
        self.max_chars = max_chars
        vals = []
        for k, v in os.environ.items():
            if not isinstance(v, str) or len(v) < 6:
                continue
            if k in _SAFE_ENV_KEYS:
                continue
            if _SENSITIVE_ENV_RE.search(k):
                vals.append(v)
        # Longest first so a longer secret containing a shorter one is fully replaced.
        self._secret_values = sorted(set(vals), key=len, reverse=True)

    def string(self, value: Any, cap: bool = True) -> str:
        out = value if isinstance(value, str) else str(value)
        for secret in self._secret_values:
            if secret and secret in out:
                out = out.replace(secret, "[REDACTED]")
        for rx in _TOKEN_PATTERNS:
            out = rx.sub("[REDACTED]", out)
        if cap and self.max_chars > 0 and len(out) > self.max_chars:
            out = out[: max(0, self.max_chars - 30)] + f"...[truncated {len(out) - self.max_chars} chars]"
        return out

    def value(self, value: Any, depth: int = 0) -> Any:
        if depth > 12:
            return "[DEPTH_LIMIT]"
        if isinstance(value, str):
            return self.string(value)
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        if isinstance(value, list):
            return [self.value(v, depth + 1) for v in value]
        if isinstance(value, tuple):
            return [self.value(v, depth + 1) for v in value]
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                ks = str(k)
                if ks not in _SAFE_FIELDS and (_SENSITIVE_FIELD_RE.match(ks) or ks.lower().endswith(("_secret", "_password", "_api_key", "_token"))):
                    out[ks] = "[REDACTED]" if isinstance(v, str) else self.value(v, depth + 1)
                    if isinstance(v, str):
                        out[ks] = "[REDACTED]"
                    else:
                        out[ks] = "[REDACTED]"
                else:
                    out[ks] = self.value(v, depth + 1)
            return out
        return self.string(repr(value))

    def redact_lines(self, lines: Iterable[str], max_bytes: int = 1_000_000) -> list[str]:
        out: list[str] = []
        used = 0
        for line in lines:
            clean = self.string(line, cap=False)
            b = len(clean.encode("utf-8")) + 1
            if used + b > max_bytes:
                out.append(f"...[artifact truncated at {max_bytes} bytes]")
                break
            out.append(clean)
            used += b
        return out


def platform_info() -> dict[str, Any]:
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "system": platform.system(),
        "machine": platform.machine(),
    }
