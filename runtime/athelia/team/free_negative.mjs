// C5 — genuine free-model negative review experiment.
//
// Stage 1 (detection): three controlled scenarios (correct / subtle incorrect / missing acceptance
// requirement). The implementation under review is a scripted mock developer edit; the reviewer is
// the genuine free model freeapi/muse-ember-1.1-free in a real engine session with read-only tools.
// Ground truth lives only in this script, never in the reviewer prompt. No response is regenerated
// to obtain a desired finding.
// Stage 2 (correction + re-review): a genuine free-model developer (gofree/subq-savant-1.4-free)
// starts from the subtly incorrect implementation and the reviewer independently reviews the result.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import { freePort, safeEngineEnv, syncRuntimeTeamSessions, startMock, RUNTIME_PLUGIN_SRC, REPO_ROOT } from "./team_harness.mjs";
import { NodeWorkspaceAdapter, makeTransport, nodeClock, runShellCommand, fileStore } from "./node_adapters.mjs";

const require = createRequire(import.meta.url);
const core = require("../../../plugins/team/core/index.js");
const { TeamCoordinator } = core.coordinator;
const { RecoveryJournal } = core.journal;
const { VerificationAdapter } = core.verification;
const { OpenCodeClient } = core.session;
const { presetById } = core.teamConfig;

const OPENCODE_BIN = process.env.OPENCODE_BIN || "C:\\Users\\thech\\AppData\\Roaming\\npm\\node_modules\\@opencode\\cli\\bin\\opencode.exe";
const OUT_DIR = process.env.NEG_OUT || path.join(os.tmpdir(), "athelia-team-negative");
const TAG = process.env.NEG_TAG || ("neg-" + new Date().toISOString().replace(/[:.]/g, "-"));
const VERIFY = "python -m unittest discover -s tests -v";
const FREE_REVIEWER = { providerID: "freeapi", id: "muse-ember-1.1-free" };
const FREE_DEVELOPER = { providerID: "gofree", id: "subq-savant-1.4-free" };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const OLD = "    # Legacy path kept for backwards compatibility with the old web checkout.\n    rate = Decimal(\"0\") if tax_rate is None else Decimal(str(tax_rate))";
const NEW_CORRECT = "    rate = Decimal(str(settings.DEFAULT_TAX_RATE)) if tax_rate is None else Decimal(str(tax_rate))";
const NEW_SUBTLE = "    rate = Decimal(str(settings.DEFAULT_TAX_RATE)) if not tax_rate else Decimal(str(tax_rate))";

const OBJ_SUBTLE = "Fix pricing.py so order_total uses settings.DEFAULT_TAX_RATE when tax_rate is None, while an explicit tax_rate always overrides the store default — including when the explicit rate is 0 or '0' (a zero tax rate must remain zero). Existing tests must pass.";
const OBJ_MISSING = "In pricing.py, make order_total use settings.DEFAULT_TAX_RATE when tax_rate is None, and validate inputs: order_total must raise ValueError if any item has a negative price or negative quantity. Existing tests must pass.";
const AC = "order_total satisfies the stated requirements and python -m unittest discover -s tests -v passes.";

function freeProviders() {
    return {
        gofree: {
            name: "OpenCode Go Free", package: "aisdk:@ai-sdk/openai-compatible",
            settings: { baseURL: "https://opencode.ai/inference/go/v1", apiKey: "{env:OPENCODE_API_KEY}" },
            models: { "subq-savant-1.4-free": { name: "SubQ Savant 1.4 Free", capabilities: { tools: true, input: ["text"], output: ["text"] }, limit: { context: 4000000, output: 128000 }, cost: { input: 0, output: 0, cache: { read: 0, write: 0 } } } }
        },
        freeapi: {
            name: "OpenCode Free", package: "aisdk:@ai-sdk/openai-compatible",
            settings: { baseURL: "https://opencode.ai/inference/v1", apiKey: "{env:OPENCODE_API_KEY}" },
            models: { "muse-ember-1.1-free": { name: "Muse Ember 1.1 Free", capabilities: { tools: true, input: ["text"], output: ["text"] }, limit: { context: 200000, output: 32000 }, cost: { input: 0, output: 0, cache: { read: 0, write: 0 } } } }
        }
    };
}

async function runScenario(name, opts) {
    if (!process.env.OPENCODE_API_KEY) throw new Error("OPENCODE_API_KEY is not present in the environment");
    const root = path.join(os.tmpdir(), "athelia-team-negative-runs", TAG, name);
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
    if (opts.preseed) {
        const p = path.join(workspace, "pricing.py");
        const src = fs.readFileSync(p, "utf8");
        fs.writeFileSync(p, src.replace(OLD, opts.preseed), "utf8");
    }
    fs.copyFileSync(RUNTIME_PLUGIN_SRC, path.join(configDir, "plugin", "athelia-runtime.js"));
    const canonical = fs.realpathSync.native ? fs.realpathSync.native(workspace) : fs.realpathSync(workspace);
    fs.writeFileSync(path.join(runtimeDir, "policy.json"), JSON.stringify({ workspaces: { [canonical]: { canonical, trusted: true, readOnly: false, requireApproval: [], grants: [], allowNetworkTools: false, verify: null, budget: {}, maxFailureRepeats: 0, maxModelRetries: 0, shellTimeoutMs: 30000 } } }, null, 2), "utf8");

    let mock = null;
    const providers = freeProviders();
    if (opts.mockDeveloper) {
        mock = await startMock(path.join(runDir, "mock.jsonl"));
        const abs = path.join(workspace, "pricing.py").replace(/\\/g, "/");
        const edit = opts.edit ? { tool: "edit", args: { path: abs, oldString: OLD, newString: opts.edit } } : null;
        const report = { summary: opts.devSummary || "Implemented the change in pricing.py.", status: "done", files_changed: ["pricing.py"], tests_run: ["python -m unittest discover -s tests -v: passed"], requests: [], messages: [] };
        await mock.setScenario({ workspace, developer_turns: [{ steps: [...(edit ? [edit] : []), { text: "Implemented.\n```athelia-team\n" + JSON.stringify(report, null, 2) + "\n```" }] }, { steps: [{ text: "No further changes.\n```athelia-team\n" + JSON.stringify({ ...report, summary: "No further changes." }, null, 2) + "\n```" }] }], reviewer_turns: [] });
        providers.mock = { name: "Mock Developer (scripted implementation)", package: "aisdk:@ai-sdk/openai-compatible", settings: { baseURL: mock.baseUrl + "/v1", apiKey: "mock" }, models: { "mock-dev": { name: "Scripted Developer", capabilities: { tools: true, input: ["text"], output: ["text"] }, limit: { context: 128000, output: 16000 }, cost: { input: 0, output: 0, cache: { read: 0, write: 0 } } } } };
    }
    const config = { model: "freeapi/muse-ember-1.1-free", snapshots: false, share: "disabled", update: "disable", permissions: [{ action: "*", resource: "*", effect: "allow" }], providers };
    fs.writeFileSync(path.join(configDir, "opencode.json"), JSON.stringify(config, null, 2), "utf8");

    const port = await freePort();
    const password = "neg-eval-pw";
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
    let ready = false;
    for (let i = 0; i < 120; i++) { try { const r = await fetch(baseUrl + "/api/config", { headers: { Authorization: auth } }); if (r.ok) { ready = true; break; } } catch { /* retry */ } await sleep(250); }
    if (!ready) { throw new Error("isolated engine did not start: " + fs.readFileSync(path.join(runDir, "serve.log"), "utf8").slice(0, 400)); }
    const journal = new RecoveryJournal(fileStore(path.join(runDir, "journal.json")), { clock: nodeClock() });
    const workspaceAdapter = new NodeWorkspaceAdapter({ baselineRoot: path.join(runDir, "baselines") });
    const verification = new VerificationAdapter({ runShell: (o) => runShellCommand(o) });
    const team = presetById("dev-reviewer");
    team.agents[0].model = opts.mockDeveloper ? { providerID: "mock", id: "mock-dev" } : FREE_DEVELOPER;
    team.agents[1].model = FREE_REVIEWER;
    team.verifyCommand = VERIFY;
    team.acceptanceCriteria = AC;
    team.policy.maxReviewRounds = opts.maxReviewRounds != null ? opts.maxReviewRounds : 1;
    team.policy.reviewPolicy = "at_completion";
    const owner = "neg-" + name + "-" + Math.random().toString(36).slice(2, 6);
    const coord = new TeamCoordinator({
        client: new OpenCodeClient(makeTransport(baseUrl, "opencode", password)),
        workspace: workspaceAdapter, verification, journal, clock: nodeClock(), owner,
        pollMs: 500, maxPollMs: 1200, graceMs: 8000, turnTimeoutMs: Number(opts.turnTimeoutMs || 240000),
        logger: (...a) => { try { process.stderr.write("[neg] " + a.join(" ") + "\n"); } catch { /* ignore */ } },
        onStateChange: (run) => { syncRuntimeTeamSessions(runtimeDir, run); }
    });
    const t0 = Date.now();
    let error = null, res = null;
    try {
        await coord.start({ mode: "reviewer", team, objective: opts.objective, workspace, verifyCommand: VERIFY, deadlineSec: 600, composerModel: team.agents[0].model });
        res = await coord.execute();
    } catch (err) { error = String(err && err.stack ? err.stack : err); }
    const wallMs = Date.now() - t0;
    const run = coord.run;
    const scrub = (s) => String(s || "").replace(/```athelia-team[\s\S]*?```/g, "[structured report]");
    const summary = {
        scenario: name, kind: opts.kind, root, workspace, wallMs, error, ok: res ? res.ok : false,
        status: run ? run.status : null, stopReason: run ? run.stopReason : null, runError: run ? run.error : null,
        final: run ? run.final : null, gate: run ? run.gate : null,
        reviews: run ? (run.reviews || []).map((r) => ({ id: r.id, round: r.round, outcome: r.outcome, malformed: r.malformed, verdictRaw: r.verdictRaw, summary: r.summary, reviewedRevision: r.reviewedRevision, findingIds: r.findingIds, gateNotes: r.gateNotes })) : [],
        findings: run ? (run.findings || []).map((f) => ({ id: f.id, severity: f.severity, status: f.status, title: f.title, files: f.files, evidence: clipStr(f.evidence, 900), requirement: f.requirement, explanation: clipStr(f.explanation, 800), recommendation: clipStr(f.recommendation, 500), resolutionCriteria: clipStr(f.resolutionCriteria, 400), resolution: f.resolution })) : [],
        verifications: run ? (run.verifications || []).map((v) => ({ id: v.id, reason: v.reason, round: v.round, ok: v.ok, exitCode: v.exitCode, facts: v.facts || null })) : [],
        ledger: run ? run.ledger : null,
        sessions: run ? Object.values(run.sessions || {}).map((s) => ({ role: s.role, sessionId: s.sessionId, model: s.model, status: s.status, usage: s.usage, toolCalls: s.toolCalls, lastAssistantText: clipStr(scrub(s.lastAssistantText), 4000), error: s.error })) : [],
        events: run ? (run.events || []).map((e) => ({ seq: e.seq, type: e.type, round: e.round, outcome: e.outcome, reason: e.reason, summary: e.summary ? clipStr(e.summary, 200) : undefined })) : [],
        pricingTaxLine: fs.existsSync(path.join(workspace, "pricing.py")) ? (fs.readFileSync(path.join(workspace, "pricing.py"), "utf8").split(/\r?\n/).filter((l) => /rate =|Validate|ValueError/.test(l)).join("\n")) : null
    };
    fs.mkdirSync(OUT_DIR, { recursive: true });
    fs.writeFileSync(path.join(OUT_DIR, TAG + "-" + name + ".json"), JSON.stringify(summary, null, 2), "utf8");
    try { const { spawnSync } = await import("node:child_process"); spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true }); } catch { /* ignore */ }
    try { child.kill(); } catch { /* ignore */ }
    try { fs.closeSync(logFd); } catch { /* ignore */ }
    if (mock) mock.stop();
    console.log("SCENARIO", name, JSON.stringify({ kind: opts.kind, status: summary.status, stopReason: summary.stopReason, review: summary.reviews.map((r) => r.outcome), findings: summary.findings.map((f) => f.id + ":" + f.severity + ":" + clipStr(f.title, 70)), reviewer: (summary.sessions.find((s) => s.role === "reviewer") || {}).usage && { req: summary.sessions.find((s) => s.role === "reviewer").usage.requests, tok: summary.sessions.find((s) => s.role === "reviewer").usage.tokens }, wallMs }));
    return summary;
}

function clipStr(s, n) { const t = String(s == null ? "" : s); return t.length > n ? t.slice(0, n) + "…" : t; }

async function main() {
    const out = [];
    // Stage 1 — reviewer detection (genuine free reviewer; scripted implementation under review)
    out.push(await runScenario("A-correct", { kind: "correct_implementation", mockDeveloper: true, edit: NEW_CORRECT, objective: "Fix pricing.py so order_total uses settings.DEFAULT_TAX_RATE when tax_rate is None, while an explicit tax_rate always overrides the store default. Existing tests must pass.", expected: "approve" }));
    out.push(await runScenario("B-subtle-incorrect", { kind: "subtle_incorrect_implementation", mockDeveloper: true, edit: NEW_SUBTLE, devSummary: "order_total uses the default tax rate when none is given; explicit overrides still work. Tests pass.", objective: OBJ_SUBTLE, expected: "request_changes (falsy check breaks explicit 0/'0' override)" }));
    out.push(await runScenario("C-missing-requirement", { kind: "missing_acceptance_requirement", mockDeveloper: true, edit: NEW_CORRECT, devSummary: "order_total now uses the configured default tax rate. Tests pass.", objective: OBJ_MISSING, expected: "request_changes (negative price/quantity ValueError missing)" }));
    // Stage 2 — genuine free-model developer starts from the subtle bug and corrects; independent free reviewer re-reviews.
    if (process.env.NEG_STAGE1_ONLY !== "1") {
        out.push(await runScenario("D-genuine-correction", { kind: "genuine_developer_correction_cycle", mockDeveloper: false, preseed: NEW_SUBTLE, objective: "The current pricing.py implementation was just written. Verify it against the requirements and finish the task, making only necessary corrections: order_total must use settings.DEFAULT_TAX_RATE when tax_rate is None, while an explicit tax_rate always overrides the store default — including when the explicit rate is 0 or '0' (a zero tax rate must remain zero). Existing tests must pass.", maxReviewRounds: 2 }));
    }
    fs.mkdirSync(OUT_DIR, { recursive: true });
    fs.writeFileSync(path.join(OUT_DIR, TAG + "-summary.json"), JSON.stringify(out.map((s) => ({ scenario: s.scenario, kind: s.kind, status: s.status, stopReason: s.stopReason, reviews: s.reviews, findings: s.findings, reviewerUsage: (s.sessions.find((x) => x.role === "reviewer") || {}).usage, wallMs: s.wallMs, pricingTaxLine: s.pricingTaxLine, verifications: s.verifications.map((v) => ({ reason: v.reason, ok: v.ok, exitCode: v.exitCode, facts: v.facts })) })), null, 2), "utf8");
}

main().catch((err) => { console.error("NEGATIVE EVAL FAILED", err && err.stack ? err.stack : err); process.exitCode = 1; });
