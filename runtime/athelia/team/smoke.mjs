import path from "node:path";
import fs from "node:fs";
import { createRequire } from "node:module";
import { makeFixture, startEngine, DEFAULT_WORK_ROOT } from "./team_harness.mjs";
import { NodeWorkspaceAdapter, makeTransport, fileStore, nodeClock } from "./node_adapters.mjs";

const require = createRequire(import.meta.url);
const core = require("../../../plugins/team/core/index.js");
const { TeamCoordinator } = core.coordinator;
const { RecoveryJournal } = core.journal;
const { VerificationAdapter } = core.verification;
const { presetById } = core.teamConfig;
const { formatBlock } = core.protocol;

const name = "smoke-" + Date.now();
const ws = makeFixture(name, {
    "calc.py": "def add(a, b):\n    return a - b\n",
    "verify.py": "from calc import add\nassert add(2, 3) == 5, 'add is wrong'\nassert add(-1, 1) == 0\nprint('verify-ok')\n"
});
const eng = await startEngine({ name, workspace: ws });
try {
    await eng.mock.setScenario({
        workspace: ws,
        developer_turns: [
            { steps: [{ tool: "edit", args: { path: path.join(ws, "calc.py"), oldString: "    return a - b", newString: "    return a + b" } }, { text: "Fixed add.\n" + formatBlock({ summary: "Fixed add() to add instead of subtract.", status: "done", files_changed: ["calc.py"], tests_run: [], requests: [], messages: [] }) }] }
        ],
        reviewer_turns: [
            { steps: [{ text: "Looks correct.\n" + formatBlock({ verdict: "approve", summary: "calc.py adds correctly and verification passes.", findings: [], resolutions: [], verificationRequests: [] }) }] }
        ]
    });
    const store = fileStore(path.join(DEFAULT_WORK_ROOT, name, "journal.json"));
    const workspace = new NodeWorkspaceAdapter({ baselineRoot: path.join(DEFAULT_WORK_ROOT, name, "baselines") });
    const states = [];
    let coord;
    const journal = new RecoveryJournal(store, { ownershipCheck: true });
    const config = {
        baseUrl: eng.baseUrl, username: "opencode", password: eng.password, pollMs: 150,
        workspace, store, journal, clock: nodeClock(),
        onStateChange: (run) => { eng.writeTeamSessions(run); states.push(run.status); }
    };
    const sessionMod = require("../../../plugins/team/core/session-adapter.js");
    const na = await import("./node_adapters.mjs");
    coord = new TeamCoordinator({
        client: new sessionMod.OpenCodeClient(makeTransport(eng.baseUrl, "opencode", eng.password)),
        workspace: new NodeWorkspaceAdapter({ baselineRoot: path.join(DEFAULT_WORK_ROOT, name, "baselines") }),
        verification: new VerificationAdapter({ runShell: (o) => na.runShellCommand(o) }),
        journal, clock: nodeClock(), owner: "smoke-owner", pollMs: 150, graceMs: 5000,
        onStateChange: (run) => { eng.writeTeamSessions(run); states.push(run.status + ":" + run.workflowStage); }
    });
    const team = presetById("dev-reviewer");
    team.agents[0].model = { providerID: "mock", id: "mock-dev" };
    team.agents[1].model = { providerID: "mock", id: "mock-rev" };
    team.verifyCommand = "python verify.py";
    const run = await coord.start({ mode: "reviewer", team, objective: "Fix add(a,b) in calc.py so it returns the sum.", workspace: ws, verifyCommand: "python verify.py", deadlineSec: 120 });
    console.log("started", run.runId);
    const res = await coord.execute();
    console.log("result", JSON.stringify(res));
    console.log("status", coord.run.status, coord.run.workflowStage, "stop", coord.run.stopReason, "error", coord.run.error);
    console.log("final", JSON.stringify(coord.run.final, null, 2));
    console.log("findings", JSON.stringify(coord.run.findings, null, 2));
    console.log("reviews", coord.run.reviews.map((r) => ({ round: r.round, outcome: r.outcome, gateNotes: r.gateNotes, rev: r.reviewedRevision })));
    console.log("verifications", coord.run.verifications.map((v) => ({ ok: v.ok, skipped: v.skipped, exit: v.exitCode, out: v.outputTail, reason: v.reason })));
    console.log("ledger", JSON.stringify(coord.run.ledger.total), JSON.stringify(coord.run.ledger.agents));
    console.log("sessions", Object.values(coord.run.sessions).map((s) => ({ role: s.role, id: s.sessionId, status: s.status, error: s.error, text: (s.lastAssistantText || "").slice(0, 120) })));
    console.log("log", (await eng.mock.getLog()).map((e) => `${e.role || "?"}:${e.kind}:${e.model}`).join(" | "));
    console.log("calc after:", fs.readFileSync(path.join(ws, "calc.py"), "utf8"));
} catch (e) {
    console.error("SMOKE ERROR", e && e.stack || e);
} finally {
    eng.stop();
}
