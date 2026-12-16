// Isolated offline harness for ATH-ELIA-ARCH-03 tests: loopback scripted mock provider +
// isolated `opencode serve` (loopback) with the Athelia runtime plugin installed. No live provider
// environment variables are passed to the engine or verification commands.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import net from "node:net";
import { spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(HERE, "../../..");
export const RUNTIME_PLUGIN_SRC = path.join(REPO_ROOT, "runtime/athelia/plugin/athelia-runtime.js");
export const MOCK_SRC = path.join(HERE, "mock_team_provider.py");
export const DEFAULT_WORK_ROOT = path.join(os.tmpdir(), "athelia-team-tests");
function addBinCandidate(candidates, p) {
    if (!p) return;
    candidates.push(p);
    // npm global layouts: <prefix>/node_modules on Windows, <prefix>/lib/node_modules on POSIX.
    candidates.push(path.join(p, "node_modules", "@opencode", "cli", "bin", "opencode.exe"));
    candidates.push(path.join(p, "lib", "node_modules", "@opencode", "cli", "bin", "opencode.exe"));
}
function resolveOpenCodeBin() {
    if (process.env.OPENCODE_BIN && fs.existsSync(process.env.OPENCODE_BIN)) return process.env.OPENCODE_BIN;
    const candidates = [];
    if (process.env.OPENCODE_BIN) candidates.push(process.env.OPENCODE_BIN);
    candidates.push("C:\\Users\\thech\\AppData\\Roaming\\npm\\node_modules\\@opencode\\cli\\bin\\opencode.exe");
    // Ask npm for its global prefix. On Windows npm is a .cmd shim, which Node >= 20 can only spawn with a shell.
    try {
        const runNpm = (args) => process.platform === "win32"
            ? spawnSync("npm.cmd " + args, { encoding: "utf8", windowsHide: true, shell: true })
            : spawnSync("npm", args.split(" "), { encoding: "utf8", windowsHide: true });
        let r = runNpm("prefix -g");
        if (r.status !== 0 || !String(r.stdout || "").trim()) r = runNpm("config get prefix");
        if (r.status === 0) addBinCandidate(candidates, String(r.stdout || "").trim());
    } catch { /* ignore */ }
    // Directories on PATH: an `opencode.exe`, or the npm shim directory (contains its own node_modules).
    for (const dir of String(process.env.PATH || process.env.Path || "").split(path.delimiter)) {
        if (!dir) continue;
        if (process.platform === "win32") {
            candidates.push(path.join(dir, "opencode.exe"));
            addBinCandidate(candidates, dir);
        } else {
            candidates.push(path.join(dir, "opencode"));
        }
    }
    addBinCandidate(candidates, path.join(process.env.APPDATA || "", "npm"));
    if (process.platform !== "win32") { candidates.push("/usr/local/bin/opencode", "/usr/bin/opencode"); }
    for (const c of candidates) {
        try { if (c && fs.existsSync(c) && fs.statSync(c).isFile()) return c; } catch { /* ignore */ }
    }
    return process.env.OPENCODE_BIN || "opencode";
}
const OPENCODE_BIN = resolveOpenCodeBin();
export { OPENCODE_BIN, resolveOpenCodeBin };

export function freePort() {
    return new Promise((resolve, reject) => {
        const srv = net.createServer();
        srv.unref();
        srv.on("error", reject);
        srv.listen(0, "127.0.0.1", () => {
            const port = srv.address().port;
            srv.close(() => resolve(port));
        });
    });
}

export function safeEngineEnv(extra = {}) {
    const env = {};
    const keep = new Set(["PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "OS", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "USERNAME", "USERDOMAIN", "HOMEDRIVE", "HOMEPATH", "LANG", "LC_ALL", "TERM", "SHELL"]);
    for (const [k, v] of Object.entries(process.env)) {
        if (v === undefined) continue;
        if (keep.has(k.toUpperCase())) env[k] = v;
    }
    // Never let any provider credential reach the isolated engine or its children.
    for (const k of Object.keys(env)) if (/(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH|COOKIE)/i.test(k)) delete env[k];
    return { ...env, ...extra };
}

export function makeFixture(name, files) {
    const root = path.join(DEFAULT_WORK_ROOT, "fixtures", name);
    fs.rmSync(root, { recursive: true, force: true });
    fs.mkdirSync(root, { recursive: true });
    for (const [rel, content] of Object.entries(files)) {
        const abs = path.join(root, rel);
        fs.mkdirSync(path.dirname(abs), { recursive: true });
        fs.writeFileSync(abs, content, "utf8");
    }
    return root;
}

export async function startMock(logPath) {
    const port = await freePort();
    const out = fs.openSync(logPath + ".out", "w");
    const child = spawn("python", [MOCK_SRC], {
        env: { ...process.env, MOCK_PORT: String(port), MOCK_LOG: logPath, PYTHONUNBUFFERED: "1" },
        stdio: ["ignore", out, out],
        windowsHide: true
    });
    const baseUrl = "http://127.0.0.1:" + port;
    let healthy = false;
    for (let i = 0; i < 80; i++) {
        try {
            const r = await fetch(baseUrl + "/health");
            if (r.ok) { healthy = true; break; }
        } catch { /* retry */ }
        await new Promise((r) => setTimeout(r, 150));
    }
    if (!healthy) throw new Error("mock team provider did not start");
    return {
        port, baseUrl, child, logPath,
        async setScenario(scenario) {
            const r = await fetch(baseUrl + "/__scenario", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(scenario) });
            if (!r.ok) throw new Error("scenario setup failed: " + r.status);
            return r.json();
        },
        async getLog() {
            const r = await fetch(baseUrl + "/__log");
            const j = await r.json();
            return j.items || [];
        },
        stop() {
            try { spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true }); } catch { /* ignore */ }
            try { child.kill(); } catch { /* ignore */ }
            try { fs.closeSync(out); } catch { /* ignore */ }
        }
    };
}

function writePolicy(runtimeDir, workspace) {
    fs.mkdirSync(runtimeDir, { recursive: true });
    const canonical = fs.realpathSync.native ? fs.realpathSync.native(workspace) : fs.realpathSync(workspace);
    const doc = {
        workspaces: {
            [canonical]: {
                canonical, trusted: true, readOnly: false, requireApproval: [], grants: [], allowNetworkTools: false,
                verify: null, budget: {}, maxFailureRepeats: 0, maxModelRetries: 0, shellTimeoutMs: 30000
            }
        }
    };
    fs.writeFileSync(path.join(runtimeDir, "policy.json"), JSON.stringify(doc, null, 2), "utf8");
}

export function syncRuntimeTeamSessions(runtimeDir, run, ttlMs = 3600000) {
    if (!runtimeDir || !run) return;
    fs.mkdirSync(runtimeDir, { recursive: true });
    const target = path.join(runtimeDir, "team-sessions.json");
    const sessions = {};
    // Merge semantics (C2): preserve entries owned by other concurrent runs; replace/remove only
    // the entries belonging to this run. A missing or malformed registry starts clean.
    try {
        const prev = JSON.parse(fs.readFileSync(target, "utf8"));
        if (prev && prev.sessions && typeof prev.sessions === "object" && !Array.isArray(prev.sessions)) {
            for (const [sid, e] of Object.entries(prev.sessions)) {
                if (e && typeof e === "object" && e.runId !== run.runId) sessions[sid] = e;
            }
        }
    } catch { /* no existing registry yet */ }
    const terminal = ["completed", "cancelled", "failed", "needs_intervention", "needs_attention", "discarded"].includes(run.status);
    const expiresAt = Date.now() + ttlMs;
    if (!terminal) {
        for (const key of Object.keys(run.sessions || {})) {
            const s = run.sessions[key];
            if (!s || !s.sessionId) continue;
            if (s.readOnly || s.role === "reviewer" || s.role === "orchestrator") {
                sessions[s.sessionId] = {
                    runId: run.runId, role: s.role || "reviewer", readOnly: true, allowNetworkTools: false,
                    allowedTools: ["read", "glob", "grep", "list"], expiresAt
                };
            }
        }
    }
    const tmp = target + "." + process.pid + "." + Math.random().toString(36).slice(2) + ".tmp";
    fs.writeFileSync(tmp, JSON.stringify({ sessions }, null, 2), "utf8");
    try { fs.renameSync(tmp, target); } catch (err) { try { fs.unlinkSync(target); } catch { /* ignore */ } fs.renameSync(tmp, target); }
}

export async function startEngine(opts) {
    const workspace = opts.workspace;
    const runDir = opts.runDir || path.join(DEFAULT_WORK_ROOT, "runs", opts.name || "run");
    const configDir = path.join(runDir, "config");
    const runtimeDir = opts.runtimeDir || path.join(runDir, "runtime");
    fs.rmSync(runDir, { recursive: true, force: true });
    fs.mkdirSync(path.join(configDir, "plugin"), { recursive: true });
    for (const d of ["home", "xdgconfig", "xdgdata", "xdgstate", "xdgcache"]) fs.mkdirSync(path.join(runDir, d), { recursive: true });
    fs.copyFileSync(RUNTIME_PLUGIN_SRC, path.join(configDir, "plugin", "athelia-runtime.js"));
    writePolicy(runtimeDir, workspace);
    const mock = await startMock(path.join(runDir, "mock.jsonl"));
    const model = (name, input, output) => ({
        name,
        capabilities: { tools: true, input: ["text"], output: ["text"], reasoning: { supported: true, effort: ["low", "medium", "high", "minimal"] } },
        limit: { context: 128000, output: 16000 },
        cost: { input, output, cache: { read: 0.1, write: 0.0 } }
    });
    const config = {
        model: "mock/mock-dev",
        snapshots: false, share: "disabled", update: "disable",
        permissions: [{ action: "*", resource: "*", effect: "allow" }],
        providers: {
            mock: {
                name: "Mock Team (offline)",
                package: "aisdk:@ai-sdk/openai-compatible",
                settings: { baseURL: mock.baseUrl + "/v1", apiKey: "mock" },
                models: {
                    "mock-dev": model("Mock Developer", 1.0, 2.0),
                    "mock-rev": model("Mock Reviewer", 3.0, 6.0),
                    "mock-rev2": model("Mock Reviewer 2", 5.0, 10.0),
                    "mock-free": model("Mock Free", 0, 0)
                }
            }
        }
    };
    fs.writeFileSync(path.join(configDir, "opencode.json"), JSON.stringify(config, null, 2), "utf8");
    const port = await freePort();
    const password = "team-test-pw";
    const env = safeEngineEnv({
        OPENCODE_DISABLE_AUTOUPDATE: "1", OPENCODE_DISABLE_MODELS_FETCH: "true", OPENCODE_DISABLE_FREE_MODELS: "true",
        OPENCODE_DISABLE_FILEWATCHER: "true", OPENCODE_DISABLE_PROJECT_CONFIG: "1", OPENCODE_DISABLE_CLAUDE_CODE: "1",
        OPENCODE_TEST_HOME: path.join(runDir, "home"), OPENCODE_CONFIG_DIR: configDir, OPENCODE_DB: path.join(runDir, "opencode.db"),
        XDG_CONFIG_HOME: path.join(runDir, "xdgconfig"), XDG_DATA_HOME: path.join(runDir, "xdgdata"), XDG_STATE_HOME: path.join(runDir, "xdgstate"), XDG_CACHE_HOME: path.join(runDir, "xdgcache"),
        OPENCODE_PASSWORD: password, ATHELIA_RUNTIME_DIR: runtimeDir, RUNE_PERF_WARN: "0"
    });
    const logFd = fs.openSync(path.join(runDir, "serve.log"), "w");
    const child = spawn(OPENCODE_BIN, ["serve", "--hostname", "127.0.0.1", "--port", String(port)], {
        cwd: workspace, env, stdio: ["ignore", logFd, logFd], windowsHide: true
    });
    const baseUrl = "http://127.0.0.1:" + port;
    const auth = "Basic " + Buffer.from("opencode:" + password).toString("base64");
    let ready = false;
    for (let i = 0; i < 120; i++) {
        try {
            const r = await fetch(baseUrl + "/api/config", { headers: { Authorization: auth } });
            if (r.ok) { ready = true; break; }
        } catch { /* retry */ }
        await new Promise((r) => setTimeout(r, 250));
    }
    if (!ready) {
        try { spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true }); } catch { /* ignore */ }
        mock.stop();
        throw new Error("opencode serve did not become ready; see " + path.join(runDir, "serve.log"));
    }
    return {
        baseUrl, port, password, auth, child, mock, runDir, configDir, runtimeDir, workspace, env,
        async api(method, apiPath, body) {
            const init = { method, headers: { Authorization: auth, "Content-Type": "application/json" } };
            if (body !== undefined && body !== null) init.body = JSON.stringify(body);
            else if (method !== "GET") init.body = "{}";
            const r = await fetch(baseUrl + apiPath, init);
            const text = await r.text();
            let json = null;
            try { json = text ? JSON.parse(text) : null; } catch { json = null; }
            return { ok: r.ok, status: r.status, json, text };
        },
        writeTeamSessions(run) { syncRuntimeTeamSessions(runtimeDir, run); },
        stop() {
            try { spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true }); } catch { /* ignore */ }
            try { child.kill(); } catch { /* ignore */ }
            try { fs.closeSync(logFd); } catch { /* ignore */ }
            mock.stop();
        }
    };
}
