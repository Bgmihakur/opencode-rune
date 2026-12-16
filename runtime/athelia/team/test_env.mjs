// Shared integration test environment builder for ATH-ELIA-ARCH-03 tests.

import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { makeFixture, startEngine, DEFAULT_WORK_ROOT } from "./team_harness.mjs";
import { NodeWorkspaceAdapter, makeTransport, fileStore, nodeClock, runShellCommand } from "./node_adapters.mjs";

const require = createRequire(import.meta.url);
export const core = require("../../../plugins/team/core/index.js");
export const { TeamCoordinator } = core.coordinator;
export const { RecoveryJournal } = core.journal;
export const { VerificationAdapter } = core.verification;
export const { OpenCodeClient } = core.session;
export const { presetById, normalizeTeam, resolveRunTeam } = core.teamConfig;
export const { formatBlock } = core.protocol;

export function report(obj) {
    return "Report follows.\n" + formatBlock(obj);
}

export function reviewText(obj) {
    return "Review follows.\n" + formatBlock(obj);
}

export function devReport(over) {
    return { summary: "Work done.", status: "done", files_changed: [], tests_run: [], requests: [], messages: [], ...(over || {}) };
}

export function baseTeam(over = {}) {
    const team = presetById("dev-reviewer");
    team.agents[0].model = { providerID: "mock", id: "mock-dev" };
    team.agents[1].model = { providerID: "mock", id: "mock-rev" };
    team.verifyCommand = "python verify.py";
    if (over.maxRounds != null) team.policy.maxReviewRounds = over.maxRounds;
    if (over.reviewPolicy) team.policy.reviewPolicy = over.reviewPolicy;
    if (over.verificationRequired === false) team.policy.requireVerification = false;
    if (over.mutate) over.mutate(team);
    return team;
}

export const CALC_BUGGY = "def add(a, b):\n    return a - b\n";
export const CALC_FIXED = "def add(a, b):\n    return a + b\n";
export const VERIFY_PY = "from calc import add\nassert add(2, 3) == 5, 'add is wrong'\nassert add(-1, 1) == 0\nprint('verify-ok')\n";
export const VERIFY_MUL = "from calc import add, mul\nassert add(2, 3) == 5, 'add is wrong'\nassert mul(3, 4) == 12, 'mul is wrong'\nprint('verify-ok')\n";

export function calcEdit(oldString, newString, file = "calc.py") {
    return { tool: "edit", args: { path: file, oldString, newString } };
}

export async function createScenario(opts) {
    const name = opts.name + "-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 6);
    const files = opts.files || { "calc.py": CALC_BUGGY, "verify.py": VERIFY_PY };
    const ws = makeFixture(name, files);
    const eng = await startEngine({ name, workspace: ws });
    const scenario = { workspace: ws, ...(opts.scenario || {}) };
    await eng.mock.setScenario(scenario);
    const storePath = path.join(DEFAULT_WORK_ROOT, "runs", name, "journal.json");
    const store = fileStore(storePath);
    const baselineRoot = path.join(DEFAULT_WORK_ROOT, "runs", name, "baselines");
    const journal = new RecoveryJournal(store, { clock: nodeClock() });
    const workspace = new NodeWorkspaceAdapter({ baselineRoot });
    const platform = { runShell: (o) => runShellCommand(o) };
    const verification = new VerificationAdapter(platform);
    const stateSink = { snapshots: [], listener: null };
    const makeCoordinator = (extra = {}) => {
        const owner = extra.owner || ("owner-" + Math.random().toString(36).slice(2, 10));
        const coord = new TeamCoordinator({
            client: new OpenCodeClient(makeTransport(eng.baseUrl, "opencode", eng.password)),
            workspace, verification, journal, clock: nodeClock(), owner,
            pollMs: extra.pollMs || 120, maxPollMs: extra.maxPollMs || 250, graceMs: extra.graceMs || 6000, turnTimeoutMs: extra.turnTimeoutMs || 120000,
            onStateChange: (run) => {
                eng.writeTeamSessions(run);
                stateSink.snapshots.push({ runId: run.runId, status: run.status, stage: run.workflowStage, flowStage: run.flow && run.flow.stage, turn: run.flow && run.flow.turn && { purpose: run.flow.turn.purpose, status: run.flow.turn.status } });
                if (stateSink.listener) { try { stateSink.listener(run); } catch { /* ignore */ } }
            },
            ...extra
        });
        return coord;
    };
    return {
        name, ws, eng, store, storePath, journal, workspace, platform, verification, stateSink, makeCoordinator, scenario,
        async setScenario(next) { await eng.mock.setScenario({ workspace: ws, ...next }); },
        stop() { try { eng.stop(); } catch { /* ignore */ } },
        read(rel) { return fs.readFileSync(path.join(ws, rel), "utf8"); },
        write(rel, text) { fs.writeFileSync(path.join(ws, rel), text, "utf8"); }
    };
}
