// Genuine free-model Developer + Reviewer evaluation run (Milestone 2).
//
// Starts an isolated loopback `opencode serve` whose config lists ONLY cost-zero free models
// (no paid provider is configured, so there is no paid fallback path). Runs the real execution
// core against the pricing_repo fixture through the same Node adapters used by the offline tests.
// The provider credential is read from the process environment by the engine subprocess only and
// is never printed or written to the evidence files.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawn, spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import { freePort, safeEngineEnv, syncRuntimeTeamSessions, RUNTIME_PLUGIN_SRC, REPO_ROOT } from "./team_harness.mjs";
import { NodeWorkspaceAdapter, makeTransport, nodeClock, runShellCommand, fileStore } from "./node_adapters.mjs";

const require = createRequire(import.meta.url);
const core = require("../../../plugins/team/core/index.js");
const { TeamCoordinator } = core.coordinator;
const { RecoveryJournal } = core.journal;
const { VerificationAdapter } = core.verification;
const { OpenCodeClient } = core.session;
const { presetById } = core.teamConfig;

const OPENCODE_BIN = process.env.OPENCODE_BIN || "C:\\Users\\thech\\AppData\\Roaming\\npm\\node_modules\\@opencode\\cli\\bin\\opencode.exe";
const OUT_DIR = process.env.FREE_OUT || path.join(os.tmpdir(), "athelia-team-free");
const TAG = process.env.FREE_TAG || ("free-" + new Date().toISOString().replace(/[:.]/g, "-"));
const DEV = process.env.FREE_DEV || "gofree";
const DEV_MODEL = process.env.FREE_DEV_MODEL || "subq-savant-1.4-free";
const REV = process.env.FREE_REV || "freeapi";
const REV_MODEL = process.env.FREE_REV_MODEL || "muse-ember-1.1-free";
const TURN_TIMEOUT_MS = Number(process.env.FREE_TURN_TIMEOUT_MS || 240000);
const DEADLINE_SEC = Number(process.env.FREE_DEADLINE_SEC || 720);

const OBJECTIVE = process.env.FREE_OBJECTIVE || "In pricing.py, order_total must use the store default tax rate from settings.py (DEFAULT_TAX_RATE) when tax_rate is None instead of zero, so checkout_summary([{\"price\": \"100.00\"}]) returns \"118.00 INR\" and the existing unittest suite passes.";
const VERIFY = "python -m unittest discover -s tests -v";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function main() {
    if (!process.env.OPENCODE_API_KEY) throw new Error("OPENCODE_API_KEY is not present in the environment");
    const root = path.join(os.tmpdir(), "athelia-team-free-runs", TAG);
    fs.rmSync(root, { recursive: true, force: true });
    const workspace = path.join(root, "workspace");
    const configDir = path.join(root, "config");
    const runtimeDir = path.join(root, "runtime");
    const runDir = path.join(root, "run");
    fs.mkdirSync(path.join(configDir, "plugin"), { recursive: true });
    fs.mkdirSync(runtimeDir, { recursive: true });
    fs.mkdirSync(runDir, { recursive: true });
    for (const d of ["home", "xdgconfig", "xdgdata", "xdgstate", "xdgcache"]) fs.mkdirSync(path.join(root, d), { recursive: true });
    fs.cpSync(path.join(REPO_ROOT, "runtime/athelia/verify/fixtures/pricing_repo"), workspace, { recursive: true });
    fs.copyFileSync(RUNTIME_PLUGIN_SRC, path.join(configDir, "plugin", "athelia-runtime.js"));
    const canonical = fs.realpathSync.native ? fs.realpathSync.native(workspace) : fs.realpathSync(workspace);
    fs.writeFileSync(path.join(runtimeDir, "policy.json"), JSON.stringify({
        workspaces: { [canonical]: { canonical, trusted: true, readOnly: false, requireApproval: [], grants: [], allowNetworkTools: false, verify: null, budget: {}, maxFailureRepeats: 0, maxModelRetries: 0, shellTimeoutMs: 30000 } }
    }, null, 2), "utf8");

    const config = {
        model: DEV + "/" + DEV_MODEL,
        snapshots: false, share: "disabled", update: "disable",
        permissions: [{ action: "*", resource: "*", effect: "allow" }],
        providers: {
            gofree: {
                name: "OpenCode Go Free",
                package: "aisdk:@ai-sdk/openai-compatible",
                settings: { baseURL: "https://opencode.ai/inference/go/v1", apiKey: "{env:OPENCODE_API_KEY}" },
                models: {
                    "subq-savant-1.4-free": { name: "SubQ Savant 1.4 Free", capabilities: { tools: true, input: ["text"], output: ["text"] }, limit: { context: 4000000, output: 128000 }, cost: { input: 0, output: 0, cache: { read: 0, write: 0 } } }
                }
            },
            freeapi: {
                name: "OpenCode Free",
                package: "aisdk:@ai-sdk/openai-compatible",
                settings: { baseURL: "https://opencode.ai/inference/v1", apiKey: "{env:OPENCODE_API_KEY}" },
                models: {
                    "muse-ember-1.1-free": { name: "Muse Ember 1.1 Free", capabilities: { tools: true, input: ["text"], output: ["text"] }, limit: { context: 200000, output: 32000 }, cost: { input: 0, output: 0, cache: { read: 0, write: 0 } } }
                }
            }
        }
    };
    fs.writeFileSync(path.join(configDir, "opencode.json"), JSON.stringify(config, null, 2), "utf8");

    const port = await freePort();
    const password = "free-eval-pw";
    const env = safeEngineEnv({
        OPENCODE_DISABLE_AUTOUPDATE: "1", OPENCODE_DISABLE_MODELS_FETCH: "true", OPENCODE_DISABLE_FREE_MODELS: "true",
        OPENCODE_DISABLE_FILEWATCHER: "true", OPENCODE_DISABLE_PROJECT_CONFIG: "1", OPENCODE_DISABLE_CLAUDE_CODE: "1",
        OPENCODE_TEST_HOME: path.join(root, "home"), OPENCODE_CONFIG_DIR: configDir, OPENCODE_DB: path.join(runDir, "opencode.db"),
        XDG_CONFIG_HOME: path.join(root, "xdgconfig"), XDG_DATA_HOME: path.join(root, "xdgdata"), XDG_STATE_HOME: path.join(root, "xdgstate"), XDG_CACHE_HOME: path.join(root, "xdgcache"),
        OPENCODE_PASSWORD: password, ATHELIA_RUNTIME_DIR: runtimeDir, RUNE_PERF_WARN: "0",
        OPENCODE_API_KEY: process.env.OPENCODE_API_KEY
    });
    const logFd = fs.openSync(path.join(runDir, "serve.log"), "w");
    const child = spawn(OPENCODE_BIN, ["serve", "--hostname", "127.0.0.1", "--port", String(port)], { cwd: workspace, env, stdio: ["ignore", logFd, logFd], windowsHide: true });
    const baseUrl = "http://127.0.0.1:" + port;
    const auth = "Basic " + Buffer.from("opencode:" + password).toString("base64");
    const api = async (method, apiPath, body) => {
        const init = { method, headers: { Authorization: auth, "Content-Type": "application/json" } };
        if (body !== undefined && body !== null) init.body = JSON.stringify(body); else if (method !== "GET") init.body = "{}";
        const r = await fetch(baseUrl + apiPath, init);
        const text = await r.text();
        let json = null; try { json = text ? JSON.parse(text) : null; } catch { json = null; }
        return { ok: r.ok, status: r.status, json, text };
    };
    let ready = false;
    for (let i = 0; i < 120; i++) { try { const r = await fetch(baseUrl + "/api/config", { headers: { Authorization: auth } }); if (r.ok) { ready = true; break; } } catch { /* retry */ } await sleep(250); }
    if (!ready) throw new Error("isolated opencode serve did not become ready: " + fs.readFileSync(path.join(runDir, "serve.log"), "utf8").slice(0, 500));

    const journalPath = path.join(runDir, "journal.json");
    const journal = new RecoveryJournal(fileStore(journalPath), { clock: nodeClock() });
    const workspaceAdapter = new NodeWorkspaceAdapter({ baselineRoot: path.join(runDir, "baselines") });
    const verification = new VerificationAdapter({ runShell: (o) => runShellCommand(o) });
    const team = presetById("dev-reviewer");
    team.agents[0].model = { providerID: DEV, id: DEV_MODEL };
    team.agents[1].model = { providerID: REV, id: REV_MODEL };
    team.verifyCommand = VERIFY;
    team.policy.maxReviewRounds = 2;
    team.policy.reviewPolicy = "at_completion";
    const owner = "free-eval-" + Math.random().toString(36).slice(2, 8);
    const timeline = [];
    const startedAt = Date.now();
    let lastEventCount = 0;
    const coord = new TeamCoordinator({
        client: new OpenCodeClient(makeTransport(baseUrl, "opencode", password)),
        workspace: workspaceAdapter, verification, journal, clock: nodeClock(), owner,
        pollMs: 500, maxPollMs: 1200, graceMs: 8000, turnTimeoutMs: TURN_TIMEOUT_MS,
        logger: (...a) => { try { process.stderr.write("[team] " + a.join(" ") + "\n"); } catch { /* ignore */ } },
        onStateChange: (run) => {
            syncRuntimeTeamSessions(runtimeDir, run);
            const evs = run.events || [];
            if (evs.length !== lastEventCount) {
                for (const e of evs.slice(lastEventCount)) timeline.push({ t: Date.now() - startedAt, type: e.type, outcome: e.outcome || undefined, reason: e.reason || undefined, round: e.round, turnId: e.turnId });
                lastEventCount = evs.length;
                console.log("[" + ((Date.now() - startedAt) / 1000).toFixed(1) + "s] " + evs.slice(-1)[0].type + " " + (evs.slice(-1)[0].outcome || evs.slice(-1)[0].reason || ""));
            }
            try { fs.writeFileSync(path.join(OUT_DIR, TAG + "-live.json"), JSON.stringify(run, null, 1), "utf8"); } catch { /* ignore */ }
        }
    });
    let res = null;
    let error = null;
    try {
        await coord.start({ mode: "reviewer", team, objective: OBJECTIVE, workspace, verifyCommand: VERIFY, deadlineSec: DEADLINE_SEC, composerModel: { providerID: DEV, id: DEV_MODEL } });
        res = await coord.execute();
    } catch (err) {
        error = String(err && err.stack ? err.stack : err);
    }
    let msgDump = null;
    try {
        const sess = coord.run && coord.run.sessions ? Object.values(coord.run.sessions) : [];
        if (sess.length) {
            msgDump = {};
            for (const s of sess) {
                const m = await api("GET", "/api/session/" + s.sessionId + "/message?order=desc");
                msgDump[s.role] = (m.json && m.json.data ? m.json.data : []).map((x) => ({ info: x.info ? { role: x.info.role, model: x.info.modelID || (x.info.model && x.info.model.id), cost: x.info.cost, tokens: x.info.tokens, error: x.info.error } : x.info, parts: (x.parts || []).map((p) => ({ type: p.type, tool: p.tool, status: p.state && p.state.status, textLen: p.text ? p.text.length : undefined })) })).slice(0, 12);
            }
        }
    } catch (err) { msgDump = { error: String(err) }; }
    const run = coord.run;
    const summary = {
        tag: TAG, root, workspace, verifyCommand: VERIFY, objective: OBJECTIVE,
        developer: { providerID: DEV, id: DEV_MODEL }, reviewer: { providerID: REV, id: REV_MODEL },
        startedAt, wallMs: Date.now() - startedAt, ok: res ? res.ok : false, error,
        status: run ? run.status : null, stopReason: run ? run.stopReason : null, runError: run ? run.error : null,
        workflowStage: run ? run.workflowStage : null, final: run ? run.final : null, gate: run ? run.gate : null,
        reviews: run ? (run.reviews || []).map((r) => ({ id: r.id, round: r.round, outcome: r.outcome, malformed: r.malformed, verdictRaw: r.verdictRaw, summary: r.summary, reviewedRevision: r.reviewedRevision, invalidated: r.invalidated, invalidationReasons: r.invalidationReasons, findingIds: r.findingIds, gateNotes: r.gateNotes })) : [],
        findings: run ? (run.findings || []).map((f) => ({ id: f.id, severity: f.severity, status: f.status, title: f.title, files: f.files, evidence: f.evidence ? String(f.evidence).slice(0, 500) : "", recommendation: f.recommendation, developerResponse: f.developerResponse, resolution: f.resolution })) : [],
        verifications: run ? (run.verifications || []).map((v) => ({ id: v.id, reason: v.reason, round: v.round, ok: v.ok, exitCode: v.exitCode, timedOut: v.timedOut, command: v.command, outputTail: v.outputTail, error: v.error })) : [],
        ledger: run ? run.ledger : null,
        sessions: run ? Object.values(run.sessions || {}).map((s) => ({ role: s.role, sessionId: s.sessionId, status: s.status, usage: s.usage, error: s.error, toolCalls: s.toolCalls, lastAssistantText: s.lastAssistantText ? String(s.lastAssistantText).slice(0, 3000) : null })) : [],
        events: run ? (run.events || []).map((e) => ({ seq: e.seq, type: e.type, round: e.round, outcome: e.outcome, reason: e.reason, summary: e.summary ? String(e.summary).slice(0, 200) : undefined, message: e.message || e.code || e.stopReason || undefined })) : [],
        timeline, messages: msgDump,
        pricingFiles: fs.readdirSync(workspace).filter((f) => !f.startsWith("__")).sort(),
        pricingPy: fs.existsSync(path.join(workspace, "pricing.py")) ? fs.readFileSync(path.join(workspace, "pricing.py"), "utf8") : null
    };
    fs.mkdirSync(OUT_DIR, { recursive: true });
    fs.writeFileSync(path.join(OUT_DIR, TAG + "-summary.json"), JSON.stringify(summary, null, 2), "utf8");
    try { spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true }); } catch { /* ignore */ }
    try { child.kill(); } catch { /* ignore */ }
    try { fs.closeSync(logFd); } catch { /* ignore */ }
    console.log("SUMMARY", JSON.stringify({ status: summary.status, stopReason: summary.stopReason, verified: summary.final && summary.final.verified, reviews: summary.reviews.map((r) => r.outcome + (r.malformed ? ":malformed" : "")), findings: summary.findings.map((f) => f.id + ":" + f.status), verifications: summary.verifications.map((v) => v.reason + ":" + v.ok), ledger: summary.ledger && summary.ledger.total, error: summary.runError }));
}

main().catch((err) => { console.error("FREE RUN FAILED", err && err.stack ? err.stack : err); process.exitCode = 1; });
