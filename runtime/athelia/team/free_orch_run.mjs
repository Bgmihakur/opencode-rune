// Genuine free-model Orchestrator + Developer run and Solo baseline (Milestone 3 economics).
// Configures an isolated engine with ONLY cost-zero free models (no paid provider present).
// Modes (FREE_MODE): "solo" | "orch" (Orchestrator + Developer) | "orch-reviewer".
// The provider credential is read from the environment by the engine child only and never printed.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawn, spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import { freePort, safeEngineEnv, syncRuntimeTeamSessions, RUNTIME_PLUGIN_SRC, REPO_ROOT } from "./team_harness.mjs";
import { NodeWorkspaceAdapter, makeTransport, nodeClock, runShellCommand, fileStore, sanitizedEnv } from "./node_adapters.mjs";

const require = createRequire(import.meta.url);
const core = require("../../../plugins/team/core/index.js");
const { TeamCoordinator } = core.coordinator;
const { RecoveryJournal } = core.journal;
const { VerificationAdapter } = core.verification;
const { OpenCodeClient, AgentSessionAdapter } = core.session;
const { presetById } = core.teamConfig;

const OPENCODE_BIN = process.env.OPENCODE_BIN || "C:\\Users\\thech\\AppData\\Roaming\\npm\\node_modules\\@opencode\\cli\\bin\\opencode.exe";
const OUT_DIR = process.env.FREE_OUT || path.join(os.tmpdir(), "athelia-team-free-m3");
const TAG = process.env.FREE_TAG || ("m3-" + new Date().toISOString().replace(/[:.]/g, "-"));
const MODE = process.env.FREE_MODE || "orch";
const ORCH = { providerID: process.env.FREE_ORCH_PROVIDER || "freeapi", id: process.env.FREE_ORCH_MODEL || "muse-ember-1.1-free" };
const DEV = { providerID: process.env.FREE_DEV_PROVIDER || "gofree", id: process.env.FREE_DEV_MODEL || "subq-savant-1.4-free" };
const REV = { providerID: process.env.FREE_REV_PROVIDER || "freeapi", id: process.env.FREE_REV_MODEL || "muse-ember-1.1-free" };
const TURN_TIMEOUT_MS = Number(process.env.FREE_TURN_TIMEOUT_MS || 240000);
const DEADLINE_SEC = Number(process.env.FREE_DEADLINE_SEC || 900);
const OBJECTIVE = process.env.FREE_OBJECTIVE || "Fix pricing.py so order_total uses settings.DEFAULT_TAX_RATE when tax_rate is None, while an explicit tax_rate overrides it. Existing tests must pass.";
const AC = process.env.FREE_AC || "order_total uses DEFAULT_TAX_RATE when tax_rate is None; explicit tax_rate overrides; unittest suite passes.";
const VERIFY = "python -m unittest discover -s tests -v";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const clipStr = (s, n) => { const t = String(s == null ? "" : s); return t.length > n ? t.slice(0, n) + "…" : t; };
const scrub = (s) => String(s || "").replace(/```athelia-team[\s\S]*?```/g, "[structured block]");

async function main() {
    if (!process.env.OPENCODE_API_KEY) throw new Error("OPENCODE_API_KEY is not present in the environment");
    const root = path.join(os.tmpdir(), "athelia-team-free-m3-runs", TAG);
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
    fs.writeFileSync(path.join(runtimeDir, "policy.json"), JSON.stringify({ workspaces: { [canonical]: { canonical, trusted: true, readOnly: false, requireApproval: [], grants: [], allowNetworkTools: false, verify: null, budget: {}, maxFailureRepeats: 0, maxModelRetries: 0, shellTimeoutMs: 30000 } } }, null, 2), "utf8");
    const freeModel = (name, ctx, out) => ({ name, capabilities: { tools: true, input: ["text"], output: ["text"] }, limit: { context: ctx, output: out }, cost: { input: 0, output: 0, cache: { read: 0, write: 0 } } });
    const config = {
        model: DEV.providerID + "/" + DEV.id, snapshots: false, share: "disabled", update: "disable", permissions: [{ action: "*", resource: "*", effect: "allow" }],
        providers: {
            gofree: { name: "OpenCode Go Free", package: "aisdk:@ai-sdk/openai-compatible", settings: { baseURL: "https://opencode.ai/inference/go/v1", apiKey: "{env:OPENCODE_API_KEY}" }, models: { "subq-savant-1.4-free": freeModel("SubQ Savant 1.4 Free", 4000000, 128000) } },
            freeapi: { name: "OpenCode Free", package: "aisdk:@ai-sdk/openai-compatible", settings: { baseURL: "https://opencode.ai/inference/v1", apiKey: "{env:OPENCODE_API_KEY}" }, models: { "muse-ember-1.1-free": freeModel("Muse Ember 1.1 Free", 200000, 32000) } }
        }
    };
    fs.writeFileSync(path.join(configDir, "opencode.json"), JSON.stringify(config, null, 2), "utf8");
    const port = await freePort();
    const password = "free-m3-pw";
    const env = safeEngineEnv({
        OPENCODE_DISABLE_AUTOUPDATE: "1", OPENCODE_DISABLE_MODELS_FETCH: "true", OPENCODE_DISABLE_FREE_MODELS: "true", OPENCODE_DISABLE_FILEWATCHER: "true", OPENCODE_DISABLE_PROJECT_CONFIG: "1", OPENCODE_DISABLE_CLAUDE_CODE: "1",
        OPENCODE_TEST_HOME: path.join(root, "home"), OPENCODE_CONFIG_DIR: configDir, OPENCODE_DB: path.join(runDir, "opencode.db"),
        XDG_CONFIG_HOME: path.join(root, "xdgconfig"), XDG_DATA_HOME: path.join(root, "xdgdata"), XDG_STATE_HOME: path.join(root, "xdgstate"), XDG_CACHE_HOME: path.join(root, "xdgcache"),
        OPENCODE_PASSWORD: password, ATHELIA_RUNTIME_DIR: runtimeDir, RUNE_PERF_WARN: "0", OPENCODE_API_KEY: process.env.OPENCODE_API_KEY
    });
    const logFd = fs.openSync(path.join(runDir, "serve.log"), "w");
    const child = spawn(OPENCODE_BIN, ["serve", "--hostname", "127.0.0.1", "--port", String(port)], { cwd: workspace, env, stdio: ["ignore", logFd, logFd], windowsHide: true });
    const baseUrl = "http://127.0.0.1:" + port;
    const auth = "Basic " + Buffer.from("opencode:" + password).toString("base64");
    const api = async (method, apiPath, body) => {
        const init = { method, headers: { Authorization: auth, "Content-Type": "application/json" } };
        if (body !== undefined && body !== null) init.body = JSON.stringify(body); else if (method !== "GET") init.body = "{}";
        const r = await fetch(baseUrl + apiPath, init);
        const text = await r.text(); let json = null; try { json = text ? JSON.parse(text) : null; } catch { json = null; }
        return { ok: r.ok, status: r.status, json, text };
    };
    let ready = false;
    for (let i = 0; i < 120; i++) { try { const r = await fetch(baseUrl + "/api/config", { headers: { Authorization: auth } }); if (r.ok) { ready = true; break; } } catch { /* retry */ } await sleep(250); }
    if (!ready) throw new Error("isolated engine did not start: " + fs.readFileSync(path.join(runDir, "serve.log"), "utf8").slice(0, 500));
    const transport = makeTransport(baseUrl, "opencode", password);
    const client = new OpenCodeClient(transport);
    const startedAt = Date.now();
    let summary;
    if (MODE === "solo") {
        const adapter = new AgentSessionAdapter(client);
        const rawBefore = await client.messages("__none__").catch(() => []);
        void rawBefore;
        let created;
        try {
            created = await adapter.createAgentSession({ title: "Solo baseline (free model)", agentConfig: { id: "developer", role: "developer", access: { workspace: "edit", network: false, approval: "inherit" } }, engineAgent: "build", model: DEV, directory: workspace, permissions: [{ action: "*", resource: "*", effect: "allow" }] });
        } catch (err) {
            // __none__ messages call may have failed for some engines; create a session directly if needed.
            throw err;
        }
        const sessionId = created.id;
        const raw0 = await client.messages(sessionId);
        const beforeIds = AgentSessionAdapter.snapshotBeforeIds(raw0);
        const promptText = "You are the only agent working in this workspace.\n\nOBJECTIVE:\n" + OBJECTIVE + "\n\nImplement the objective in the workspace. Inspect the existing code first, make the smallest correct change and run the configured tests (" + VERIFY + ") to verify your work. Finish with a concise summary of what you changed and the observed test result.";
        const promptAt = Date.now();
        await adapter.send(sessionId, promptText);
        let inspect = null;
        const deadline = Date.now() + TURN_TIMEOUT_MS;
        while (Date.now() < deadline) {
            inspect = await adapter.inspectTurn(sessionId, { beforeIds, promptAt });
            if (inspect.idle) break;
            await sleep(800);
        }
        const wallMs = Date.now() - startedAt;
        const raw = await client.messages(sessionId);
        const usage = core.ledger.usageFromMessages(raw);
        const verifyRun = await runShellCommand({ command: VERIFY, cwd: workspace, timeoutMs: 120000 });
        const verified = verifyRun.exitCode === 0 && !verifyRun.timedOut;
        summary = {
            tag: TAG, mode: "solo", objective: OBJECTIVE, root, workspace, model: DEV, startedAt, wallMs,
            status: inspect && inspect.idle ? (verified ? "completed" : "verification_failed") : "timeout",
            verified, verification: { ok: verified, exitCode: verifyRun.exitCode, testSummary: core.verification.parseTestSummary(verifyRun.stdout + "\n" + verifyRun.stderr) },
            usage, finalText: clipStr(scrub(inspect && inspect.text), 3000), toolCalls: (inspect && inspect.toolCalls || []).map((t) => t.name + ":" + t.status),
            pricingTaxLine: fs.readFileSync(path.join(workspace, "pricing.py"), "utf8").split(/\r?\n/).filter((l) => /rate =/.test(l)).join("\n"), independentReview: false, orchestrationHandoffTokens: 0
        };
        console.log("SOLO", JSON.stringify({ status: summary.status, verified, requests: usage.requests, tokens: usage.tokens, cost: usage.costUsd, wallMs }));
    } else {
        const journal = new RecoveryJournal(fileStore(path.join(runDir, "journal.json")), { clock: nodeClock() });
        const workspaceAdapter = new NodeWorkspaceAdapter({ baselineRoot: path.join(runDir, "baselines") });
        const verification = new VerificationAdapter({ runShell: (o) => runShellCommand(o) });
        const presetId = MODE === "orch-reviewer" ? "orch-dev-reviewer" : "orch-dev";
        const team = presetById(presetId);
        for (const a of team.agents) {
            if (a.role === "developer") a.model = DEV; else if (a.role === "orchestrator") a.model = ORCH; else a.model = REV;
        }
        team.verifyCommand = VERIFY;
        team.acceptanceCriteria = AC;
        team.policy.maxReplans = 2;
        team.policy.maxOrchestratorIterations = MODE === "orch-reviewer" ? 8 : 8;
        team.policy.maxReviewRounds = 2;
        const timeline = [];
        let lastLen = 0;
        const coord = new TeamCoordinator({
            client, workspace: workspaceAdapter, verification, journal, clock: nodeClock(), owner: "free-m3-" + Math.random().toString(36).slice(2, 8),
            pollMs: 500, maxPollMs: 1200, graceMs: 8000, turnTimeoutMs: TURN_TIMEOUT_MS,
            logger: (...a) => { try { process.stderr.write("[team] " + a.join(" ") + "\n"); } catch { /* ignore */ } },
            onStateChange: (run) => {
                syncRuntimeTeamSessions(runtimeDir, run);
                const evs = run.events || [];
                if (evs.length !== lastLen) {
                    for (const e of evs.slice(lastLen)) timeline.push({ t: Date.now() - startedAt, type: e.type, outcome: e.outcome || undefined, reason: e.reason || undefined, checkpoint: e.checkpoint, decision: e.decision, taskId: e.taskId || undefined, round: e.round });
                    lastLen = evs.length;
                    const last = evs[evs.length - 1];
                    console.log("[" + ((Date.now() - startedAt) / 1000).toFixed(1) + "s] " + last.type + " " + (last.outcome || last.decision || last.checkpoint || last.reason || last.taskId || ""));
                }
                try { fs.mkdirSync(OUT_DIR, { recursive: true }); fs.writeFileSync(path.join(OUT_DIR, TAG + "-live.json"), JSON.stringify(run, null, 1), "utf8"); } catch { /* ignore */ }
            }
        });
        let res = null, error = null;
        try {
            await coord.start({ mode: "orchestrator", team, objective: OBJECTIVE, workspace, verifyCommand: VERIFY, deadlineSec: DEADLINE_SEC, composerModel: DEV });
            res = await coord.execute();
        } catch (err) { error = String(err && err.stack ? err.stack : err); }
        const run = coord.run;
        const wallMs = Date.now() - startedAt;
        summary = {
            tag: TAG, mode: MODE, preset: presetId, objective: OBJECTIVE, acceptanceCriteria: AC, root, workspace, startedAt, wallMs, ok: res ? res.ok : false, error,
            status: run ? run.status : null, stopReason: run ? run.stopReason : null, runError: run ? run.error : null,
            developer: DEV, orchestrator: ORCH, reviewer: MODE === "orch-reviewer" ? REV : null,
            final: run ? run.final : null, gate: run ? run.gate : null,
            reviews: run ? (run.reviews || []).map((r) => ({ id: r.id, round: r.round, outcome: r.outcome, malformed: r.malformed, summary: r.summary, reviewedRevision: r.reviewedRevision, invalidated: r.invalidated, findingIds: r.findingIds })) : [],
            findings: run ? (run.findings || []).map((f) => ({ id: f.id, severity: f.severity, status: f.status, title: f.title, files: f.files, evidence: clipStr(f.evidence, 600), resolution: f.resolution })) : [],
            verifications: run ? (run.verifications || []).map((v) => ({ id: v.id, reason: v.reason, round: v.round, ok: v.ok, exitCode: v.exitCode, facts: v.facts || null, outputTail: clipStr(v.outputTail, 800) })) : [],
            ledger: run ? run.ledger : null,
            orchestration: run && run.flow && run.flow.orch ? { replans: run.flow.orch.replanCount, orchestratorTurns: run.flow.orch.orchestratorTurns, handoffCount: run.flow.orch.handoffCount, handoffTokens: run.flow.orch.handoffTokens, plan: core.orchestrator.summarizePlan(run.flow.orch.plan), planRejected: run.flow.orch.planRejected, decisions: (run.flow.orch.decisions || []).slice(-25), tasksState: run.flow.orch.tasksState, pendingScopeFindings: run.flow.orch.pendingScopeFindings, userDecision: run.flow.orch.userDecision || null } : null,
            sessions: run ? Object.values(run.sessions || {}).map((s) => ({ role: s.role, sessionId: s.sessionId, model: s.model, status: s.status, usage: s.usage, toolCalls: s.toolCalls, lastAssistantText: clipStr(scrub(s.lastAssistantText), 3500), error: s.error })) : [],
            events: run ? (run.events || []).map((e) => ({ seq: e.seq, type: e.type, round: e.round, outcome: e.outcome, decision: e.decision, checkpoint: e.checkpoint, reason: e.reason, taskId: e.taskId, summary: e.summary ? clipStr(e.summary, 200) : undefined })) : [],
            timeline,
            pricingTaxLine: fs.readFileSync(path.join(workspace, "pricing.py"), "utf8").split(/\r?\n/).filter((l) => /rate =/.test(l)).join("\n")
        };
        console.log("SUMMARY", JSON.stringify({ mode: MODE, status: summary.status, stopReason: summary.stopReason, verified: summary.final && summary.final.verified, verificationStatus: summary.final && summary.final.verificationStatus, reviews: summary.reviews.map((r) => r.outcome), findings: summary.findings.length, ledger: summary.ledger && summary.ledger.total, orchestration: summary.orchestration && { replans: summary.orchestration.replans, turns: summary.orchestration.orchestratorTurns, handoffTokens: summary.orchestration.handoffTokens, tasks: summary.orchestration.plan && summary.orchestration.plan.taskCount, decisions: (summary.orchestration.decisions || []).map((d) => d.decision) }, error: summary.runError }));
    }
    fs.mkdirSync(OUT_DIR, { recursive: true });
    fs.writeFileSync(path.join(OUT_DIR, TAG + "-summary.json"), JSON.stringify(summary, null, 2), "utf8");
    try { spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true }); } catch { /* ignore */ }
    try { child.kill(); } catch { /* ignore */ }
    try { fs.closeSync(logFd); } catch { /* ignore */ }
}

main().catch((err) => { console.error("FREE M3 RUN FAILED", err && err.stack ? err.stack : err); process.exitCode = 1; });
