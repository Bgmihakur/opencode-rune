// Node adapters for the pure execution core. Used by automated tests (and CLI experiments); the
// desktop uses plugins/team/rune-adapter.js instead. Implements workspace manifests/copies/diffs,
// sanitized shell execution, an atomic JSON-file store and an HTTP transport for OpenCode v2.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { spawn } from "node:child_process";

export const DEFAULT_EXCLUDES = [".git", "node_modules", ".venv", "venv", "__pycache__", "target", ".athelia", ".ief", ".rpi"];
const SECRET_BASENAMES = new Set([".env", ".npmrc", ".pypirc", "credentials", "credentials.json", "secrets.json", "id_rsa", "id_ed25519"]);
const SECRET_EXT = [".pem", ".key", ".p12", ".pfx", ".keystore", ".jks"];
const MAX_FILE_BYTES = 5 * 1024 * 1024;

function slash(p) {
    return p.split(path.sep).join("/");
}

function sha256(data) {
    return crypto.createHash("sha256").update(data).digest("hex");
}

export function isSecretFile(rel) {
    const base = path.basename(rel).toLowerCase();
    if (base === ".env.example" || base === ".env.sample" || base === ".env.template") return false;
    if (SECRET_BASENAMES.has(base)) return true;
    if (base.startsWith(".env.")) return true;
    if (SECRET_EXT.some((e) => base.endsWith(e))) return true;
    if (base.startsWith("id_rsa") || base.startsWith("id_ed25519")) return true;
    const lower = rel.toLowerCase().replace(/\\/g, "/");
    if (/(^|\/)(secrets?|credentials?)(\/|$)/.test(lower) && /\.(json|txt|ya?ml|env|ini|toml)$/.test(lower)) return true;
    return false;
}

// Walks a workspace without following symlinks/junctions, excluding heavy dirs and secret files.
export function scanWorkspace(workspace, opts = {}) {
    const root = path.resolve(workspace);
    const excludes = new Set(opts.excludes || DEFAULT_EXCLUDES);
    const files = {};
    const excluded = [];
    const seenLower = new Map();
    let totalBytes = 0;
    let fileCount = 0;
    const maxFiles = opts.maxFiles || 20000;
    const maxTotalBytes = opts.maxTotalBytes || 512 * 1024 * 1024;
    function walk(relDir) {
        const absDir = path.join(root, relDir);
        let entries;
        try {
            entries = fs.readdirSync(absDir, { withFileTypes: true });
        } catch (err) {
            excluded.push({ path: slash(relDir) || ".", reason: "unreadable: " + err.code });
            return;
        }
        entries.sort((a, b) => a.name.localeCompare(b.name));
        for (const ent of entries) {
            const rel = relDir ? path.join(relDir, ent.name) : ent.name;
            const relSlash = slash(rel);
            const abs = path.join(root, rel);
            let st;
            try {
                st = fs.lstatSync(abs);
            } catch (err) {
                excluded.push({ path: relSlash, reason: "lstat_failed: " + err.code });
                continue;
            }
            if (st.isSymbolicLink()) {
                excluded.push({ path: relSlash, reason: "symlink_or_junction_not_followed" });
                continue;
            }
            if (st.isDirectory()) {
                if (excludes.has(ent.name)) {
                    excluded.push({ path: relSlash + "/", reason: "excluded_directory" });
                    continue;
                }
                const lower = relSlash.toLowerCase();
                if (seenLower.has(lower)) {
                    excluded.push({ path: relSlash + "/", reason: "case_collision_with:" + seenLower.get(lower) });
                    continue;
                }
                seenLower.set(lower, relSlash + "/");
                walk(rel);
                continue;
            }
            if (!st.isFile()) {
                excluded.push({ path: relSlash, reason: "not_regular_file" });
                continue;
            }
            const maxFileBytes = opts.maxFileBytes || MAX_FILE_BYTES;
            if (isSecretFile(relSlash)) {
                // State of excluded files is fingerprinted (size + mtime, never content for secrets) so
                // that editing an excluded oversized/secret file cannot silently escape review.
                excluded.push({ path: relSlash, reason: "secret_or_local_environment_file", size: st.size, mtimeMs: Math.round(st.mtimeMs) });
                continue;
            }
            if (st.size > maxFileBytes) {
                excluded.push({ path: relSlash, reason: "too_large:" + st.size, size: st.size, mtimeMs: Math.round(st.mtimeMs) });
                continue;
            }
            if (fileCount >= maxFiles || totalBytes + st.size > maxTotalBytes) {
                excluded.push({ path: relSlash, reason: "snapshot_limit_exceeded", size: st.size, mtimeMs: Math.round(st.mtimeMs) });
                continue;
            }
            const lower = relSlash.toLowerCase();
            if (seenLower.has(lower)) {
                excluded.push({ path: relSlash, reason: "case_collision_with:" + seenLower.get(lower) });
                continue;
            }
            seenLower.set(lower, relSlash);
            let buf;
            try {
                buf = fs.readFileSync(abs);
            } catch (err) {
                excluded.push({ path: relSlash, reason: "read_failed: " + err.code });
                continue;
            }
            files[relSlash] = sha256(buf);
            fileCount += 1;
            totalBytes += st.size;
        }
    }
    walk("");
    const sorted = {};
    for (const k of Object.keys(files).sort()) sorted[k] = files[k];
    const digest = sha256(JSON.stringify(sorted));
    // Excluded oversized/secret files are represented by size + mtime (never content for secrets)
    // so that changing them changes the revision and invalidates stale approvals.
    const tracked = excluded
        .filter((e) => e && (String(e.reason || "").startsWith("too_large:") || e.reason === "secret_or_local_environment_file" || e.reason === "snapshot_limit_exceeded"))
        .map((e) => e.path + "|" + e.reason.split(":")[0] + "|" + (e.size == null ? "" : e.size) + "|" + (e.mtimeMs == null ? "" : e.mtimeMs))
        .sort();
    const excludedDigest = sha256(JSON.stringify(tracked));
    return { digest, files: sorted, excluded, excludedDigest, fileCount, totalBytes };
}

function readTextMaybe(abs) {
    try {
        const buf = fs.readFileSync(abs);
        if (buf.includes(0)) return { binary: true, text: null };
        return { binary: false, text: buf.toString("utf8") };
    } catch {
        return { missing: true, binary: false, text: null };
    }
}

// Minimal line-based unified diff (LCS) for text files; binary files reported as differing.
export function unifiedDiff(rel, before, after) {
    if (before == null && after == null) return "";
    if (before != null && after != null && before === after) return "";
    if ((before && before.includes("\0")) || (after && after.includes("\0"))) {
        return "diff --git a/" + rel + " b/" + rel + "\nBinary files a/" + rel + " and b/" + rel + " differ\n";
    }
    const a = before == null ? [] : before.replace(/\r\n/g, "\n").split("\n");
    const b = after == null ? [] : after.replace(/\r\n/g, "\n").split("\n");
    const n = a.length, m = b.length;
    let ops = [];
    if (n * m > 4_000_000) {
        // Too large for LCS: report a full-file replacement.
        ops = [];
        for (let i = 0; i < n; i++) ops.push({ t: " ", line: a[i] });
        for (let j = 0; j < m; j++) ops.push({ t: "+", line: b[j] });
    } else {
        const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
        for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
        let i = 0, j = 0;
        while (i < n && j < m) {
            if (a[i] === b[j]) { ops.push({ t: " ", line: a[i] }); i++; j++; }
            else if (dp[i + 1][j] >= dp[i][j + 1]) { ops.push({ t: "-", line: a[i] }); i++; }
            else { ops.push({ t: "+", line: b[j] }); j++; }
        }
        while (i < n) ops.push({ t: "-", line: a[i++] });
        while (j < m) ops.push({ t: "+", line: b[j++] });
    }
    // Group into hunks with 3 context lines.
    const changed = ops.map((o, idx) => (o.t !== " " ? idx : -1)).filter((x) => x >= 0);
    if (changed.length === 0) return "";
    const ranges = [];
    let start = Math.max(0, changed[0] - 3), end = Math.min(ops.length - 1, changed[0] + 3);
    for (let k = 1; k < changed.length; k++) {
        const s = Math.max(0, changed[k] - 3), e = Math.min(ops.length - 1, changed[k] + 3);
        if (s <= end + 1) end = Math.max(end, e);
        else { ranges.push([start, end]); start = s; end = e; }
    }
    ranges.push([start, end]);
    const out = ["--- " + (before == null ? "/dev/null" : "a/" + rel), "+++ " + (after == null ? "/dev/null" : "b/" + rel)];
    for (const [s, e] of ranges) {
        let aStart = 1, bStart = 1;
        for (let k = 0; k < s; k++) { if (ops[k].t !== "+") aStart++; if (ops[k].t !== "-") bStart++; }
        let aCount = 0, bCount = 0;
        for (let k = s; k <= e; k++) { if (ops[k].t !== "+") aCount++; if (ops[k].t !== "-") bCount++; }
        out.push("@@ -" + (aCount === 0 ? aStart - 1 : aStart) + "," + aCount + " +" + (bCount === 0 ? bStart - 1 : bStart) + "," + bCount + " @@");
        for (let k = s; k <= e; k++) out.push(ops[k].t + ops[k].line);
    }
    return out.join("\n") + "\n";
}

export class NodeWorkspaceAdapter {
    constructor(opts = {}) {
        this.excludes = opts.excludes || DEFAULT_EXCLUDES;
        this.baselineRoot = opts.baselineRoot || path.join(os.tmpdir(), "athelia-team-tests", "baselines");
        this.maxFileBytes = opts.maxFileBytes || MAX_FILE_BYTES;
    }

    async manifest(workspace) {
        return scanWorkspace(workspace, { excludes: this.excludes, maxFileBytes: this.maxFileBytes });
    }

    async capture(workspace, info = {}) {
        const m = await this.manifest(workspace);
        const dir = path.join(this.baselineRoot, info.runId || "run", "baseline");
        fs.rmSync(dir, { recursive: true, force: true });
        fs.mkdirSync(dir, { recursive: true });
        for (const rel of Object.keys(m.files)) {
            const src = path.join(workspace, rel);
            const dst = path.join(dir, rel);
            fs.mkdirSync(path.dirname(dst), { recursive: true });
            try { fs.copyFileSync(src, dst); } catch { /* manifest already captured; diff may omit unreadable file */ }
        }
        return { ...m, dir };
    }

    async diff({ workspace, baseline, current }) {
        const baseFiles = (baseline && baseline.files) || {};
        const curFiles = (current && current.files) || {};
        const baseDir = baseline && baseline.dir;
        const parts = [];
        const all = Array.from(new Set([...Object.keys(baseFiles), ...Object.keys(curFiles)])).sort();
        for (const rel of all) {
            if (baseFiles[rel] === curFiles[rel]) continue;
            let before = null, after = null;
            if (baseFiles[rel] && baseDir) {
                const r = readTextMaybe(path.join(baseDir, rel));
                before = r.binary ? "\0binary" : r.text;
            }
            if (curFiles[rel]) {
                const r = readTextMaybe(path.join(workspace, rel));
                after = r.binary ? "\0binary" : r.text;
            }
            const d = unifiedDiff(rel, before, after);
            if (d) parts.push(d);
        }
        return parts.join("\n");
    }
}

const ENV_DROP = /(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION|BEARER)/i;
const ENV_KEEP = new Set(["PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "OS", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PYTHONIOENCODING", "PYTHONUTF8", "LANG", "LC_ALL", "TERM", "SHELL", "USER", "LOGNAME"]);

export function sanitizedEnv(base = process.env) {
    const out = {};
    for (const [k, v] of Object.entries(base)) {
        if (v === undefined) continue;
        if (ENV_KEEP.has(k.toUpperCase())) { out[k] = v; continue; }
        if (ENV_DROP.test(k)) continue;
    }
    out.ATHELIA_TEAM_VERIFICATION = "1";
    delete out.OPENCODE_API_KEY;
    delete out.PROXY_API_KEY;
    delete out.OPENAI_API_KEY;
    delete out.ANTHROPIC_API_KEY;
    return out;
}

export async function runShellCommand({ command, cwd, timeoutMs = 120000, baseEnv = process.env }) {
    const t0 = Date.now();
    const isWin = process.platform === "win32";
    const program = isWin ? (process.env.ComSpec || "cmd.exe") : "/bin/sh";
    const args = isWin ? ["/d", "/s", "/c", command] : ["-c", command];
    return new Promise((resolve) => {
        let stdout = "", stderr = "", timedOut = false, finished = false;
        const env = sanitizedEnv(baseEnv);
        // Isolate Python bytecode caches from the workspace: CPython keys timestamp pycs by
        // (mtime seconds, size), so a same-second same-size fix would otherwise execute stale
        // bytecode from the previous verification, and verification would pollute the workspace.
        env.PYTHONDONTWRITEBYTECODE = "1";
        env.PYTHONPYCACHEPREFIX = path.join(os.tmpdir(), "athelia-verify-pycache-" + process.pid + "-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 8));
        const child = spawn(program, args, { cwd, env, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
        const cap = 512 * 1024;
        child.stdout.on("data", (d) => { if (stdout.length < cap) stdout += d.toString("utf8"); });
        child.stderr.on("data", (d) => { if (stderr.length < cap) stderr += d.toString("utf8"); });
        const timer = setTimeout(() => {
            timedOut = true;
            try {
                if (isWin) spawn("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true });
                else child.kill("SIGKILL");
            } catch { /* ignore */ }
            setTimeout(() => { try { child.kill("SIGKILL"); } catch { /* ignore */ } }, 1500);
        }, Math.max(1000, timeoutMs));
        const done = (exitCode, error) => {
            if (finished) return;
            finished = true;
            clearTimeout(timer);
            resolve({ exitCode: timedOut ? 124 : exitCode == null ? 1 : exitCode, stdout, stderr, timedOut, durationMs: Date.now() - t0, ...(error ? { error } : {}) });
        };
        child.on("error", (err) => done(1, String(err && err.message ? err.message : err)));
        child.on("close", (code) => done(code == null ? 1 : code));
    });
}

export function fileStore(filePath) {
    fs.mkdirSync(path.dirname(filePath), { recursive: true });
    return {
        load() {
            try {
                return JSON.parse(fs.readFileSync(filePath, "utf8"));
            } catch {
                return null;
            }
        },
        save(doc) {
            const tmp = filePath + "." + process.pid + "." + Math.random().toString(36).slice(2) + ".tmp";
            fs.writeFileSync(tmp, JSON.stringify(doc), "utf8");
            fs.renameSync(tmp, filePath);
        },
        path: filePath
    };
}

export function memoryStore(initial = null) {
    let doc = initial ? JSON.parse(JSON.stringify(initial)) : null;
    return {
        load() { return doc ? JSON.parse(JSON.stringify(doc)) : null; },
        save(next) { doc = JSON.parse(JSON.stringify(next)); }
    };
}

export function makeTransport(baseUrl, username, password) {
    const auth = "Basic " + Buffer.from(username + ":" + password).toString("base64");
    return async function request(method, apiPath, body) {
        const url = baseUrl.replace(/\/$/, "") + apiPath;
        const init = { method, headers: { Authorization: auth, "Content-Type": "application/json" } };
        if (body !== undefined && body !== null) init.body = JSON.stringify(body);
        else if (method !== "GET" && method !== "HEAD") init.body = "{}";
        const res = await fetch(url, init);
        const text = await res.text();
        let json = null;
        try { json = text ? JSON.parse(text) : null; } catch { json = null; }
        let error = null;
        if (!res.ok && json && typeof json === "object") {
            error = json.error && typeof json.error === "object" ? json.error.message || JSON.stringify(json.error) : json.message || null;
        }
        return { ok: res.ok, status: res.status, json, text, error };
    };
}

export function nodeClock() {
    return { now: () => Date.now(), sleep: (ms) => new Promise((resolve) => setTimeout(resolve, ms)) };
}

export function runtimeDirDefault(env = process.env) {
    return env.ATHELIA_RUNTIME_DIR || path.join(os.homedir(), ".athelia", "runtime");
}
