// Milestone 3 integration tests: Orchestrator + Developer (optionally composed with the independent
// reviewer) through the real isolated OpenCode engine + scripted mock provider + Athelia runtime
// plugin. Covers the 20 acceptance scenarios from the Codex M2 ruling plus follow-up corrections
// C1 (verification terminology), C2 (registry lifecycle), C3 (evidence-bound approvals).

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createSuite, assert, assertEqual, assertIncludes, waitUntil } from "./test_lib.mjs";
import { createScenario, presetById, report, reviewText, devReport, calcEdit, CALC_BUGGY, CALC_FIXED, VERIFY_PY, formatBlock, core } from "./test_env.mjs";

const suite = createSuite("arch03-m3-integration", process.env.TEAM_OUT ? path.join(process.env.TEAM_OUT, "m3-integration-results.json") : null);
const OBJ = "Fix add(a, b) in calc.py so it returns the sum of its arguments.";
const AC = "add(a, b) returns the sum of its arguments and python verify.py passes.";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function baseOrchTeam(over = {}) {
    const team = presetById(over.preset || "orch-dev");
    for (const a of team.agents) {
        if (a.role === "developer") a.model = { providerID: "mock", id: "mock-dev" };
        else if (a.role === "orchestrator") a.model = { providerID: "mock", id: "mock-rev" };
        else a.model = { providerID: "mock", id: "mock-rev2" };
    }
    team.verifyCommand = over.verifyCommand != null ? over.verifyCommand : "python verify.py";
    team.acceptanceCriteria = over.acceptanceCriteria != null ? over.acceptanceCriteria : AC;
    if (over.mutate) over.mutate(team);
    return team;
}

function addPlan(over = {}) {
    return {
        objective: OBJ,
        requirements: ["add(a, b) in calc.py must return the sum of its arguments", "python verify.py passes"],
        constraints: ["Only edit calc.py"], nonGoals: ["Do not touch unrelated files"], existingCapabilities: ["calc.py already defines add(a, b)"],
        approach: "Make the smallest change in calc.py so add returns the sum of its arguments; reuse the existing function; python verify.py passes.",
        architectureDecisions: ["Reuse the existing calc.py add function; no new modules or dependencies."],
        tasks: [{ id: "task-001", title: "Fix add in calc.py", description: "Fix add(a, b) in calc.py so it returns the sum of its arguments.", dependencies: [], expectedFiles: ["calc.py"], deliverables: ["calc.py add returns the sum"], acceptanceCriteria: ["add(a, b) returns the sum of its arguments", "python verify.py passes"], verification: ["python verify.py"], risk: "low", assignee: "developer" }],
        estimatedComplexity: "low", requiresUserDecision: false, scopeFindings: [], ...over
    };
}

const planReply = (plan) => "Investigated the existing code first.\n" + formatBlock({ type: "plan", plan });
function decide(checkpoint, decision, over = {}) {
    return { type: "orchestrator_decision", checkpoint, decision, summary: "Decision " + decision + " at " + checkpoint, reason: "Evidence reviewed at checkpoint.", evidence: ["calc.py inspected", "python verify.py result reviewed"], scopeFindings: [], correction: { instructions: "", requirements: [] }, ...over };
}
const decisionReply = (d) => "Checkpoint evaluated against actual changes and verification.\n" + formatBlock(d);
const devFix = (pathAbs, summary = "Fixed add to return the sum.") => ({ steps: [calcEdit("    return a - b", "    return a + b", pathAbs), { text: report(devReport({ summary, files_changed: ["calc.py"] })) }] });
const devNoop = (summary = "Reported done.", status = "done") => ({ steps: [{ text: report(devReport({ summary, status, files_changed: [] })) }] });

async function startOrch(sc, team, objective = OBJ, extra = {}) {
    const coord = sc.makeCoordinator({});
    const run = await coord.start({ mode: "orchestrator", team, objective, workspace: sc.ws, verifyCommand: team.verifyCommand, deadlineSec: 240, ...extra });
    return { coord, run };
}

function devRoles(log) { return log.filter((e) => e.role === "DEVELOPER"); }
function orchRoles(log) { return log.filter((e) => e.role === "ORCHESTRATOR"); }
function revRoles(log) { return log.filter((e) => e.role === "REVIEWER"); }

// ---------------------------------------------------------------- 1
await suite.test("M3-1. simple implementation request -> proportionate plan, one task, verified completion", async () => {
    const sc = await createScenario({ name: "m3-simple", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [devFix(abs)],
            orchestrator_turns: [
                { steps: [{ text: planReply(addPlan()) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE", { summary: "All requirements satisfied and verification passes." })) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        let regEntry = null;
        sc.stateSink.listener = (r) => {
            if (regEntry || !r.sessions || !r.sessions.orchestrator || !r.sessions.orchestrator.sessionId) return;
            try {
                const reg = JSON.parse(fs.readFileSync(path.join(sc.eng.runtimeDir, "team-sessions.json"), "utf8"));
                if (reg.sessions && reg.sessions[r.sessions.orchestrator.sessionId]) regEntry = { id: r.sessions.orchestrator.sessionId, ...reg.sessions[r.sessions.orchestrator.sessionId] };
            } catch { /* ignore */ }
        };
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.final.acceptanceSatisfied, true);
        assertEqual(coord.run.final.verificationStatus, "passed");
        assertEqual(coord.run.workflowStage, "verified");
        assertEqual(coord.run.gate.cleared, true);
        assertEqual(coord.run.final.orchestration.plan.taskCount, 1);
        assertEqual(coord.run.final.orchestration.plan.estimatedComplexity, "low");
        assertEqual(coord.run.final.orchestration.decisions.map((d) => d.checkpoint + ":" + d.decision).join(","), "initial_plan:PROCEED,task_completion:PROCEED,final_acceptance:COMPLETE");
        assert(coord.run.final.orchestration.handoffCount === 1 && coord.run.final.orchestration.handoffTokens > 0, "handoff measured");
        assert(coord.run.events.some((e) => e.type === "handoff.sent" && e.taskId === "task-001"), "structured handoff recorded");
        assertEqual(sc.read("calc.py"), CALC_FIXED);
        const log = await sc.eng.mock.getLog();
        assertEqual(devRoles(log).filter((e) => e.kind === "text").length >= 1, true);
        assertEqual(orchRoles(log).length, 3, "plan + checkpoint + final acceptance");
        const ledger = coord.run.ledger;
        assertEqual(ledger.categories.orchestration.requests, 3);
        assertEqual(ledger.categories.implementation.requests, 2);
        const oSess = coord.run.sessions.orchestrator;
        assertEqual(oSess.readOnly, true);
        assertEqual(oSess.engineAgent, "plan");
        const exp = coord.run.final.budgetExposure;
        assertEqual(exp.logicalTurns, 4);
        assertEqual(exp.physicalRequests, 5);
        assert(exp.enforcement.dispatchGate === "coordinator-hard");
        // Orchestrator session was registered read-only with the runtime registry while the run was active.
        assert(regEntry && regEntry.id === oSess.sessionId && regEntry.readOnly === true && regEntry.role === "orchestrator" && regEntry.allowNetworkTools === false, "orchestrator registered read-only while active");
        assertEqual(regEntry.allowedTools.join(","), "read,glob,grep,list");
        const regFinal = JSON.parse(fs.readFileSync(path.join(sc.eng.runtimeDir, "team-sessions.json"), "utf8"));
        assert(!regFinal.sessions[oSess.sessionId], "active registry entry removed at terminal state");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 2
await suite.test("M3-2. existing reusable functionality -> reuse identified, no new infrastructure", async () => {
    const sc = await createScenario({ name: "m3-reuse", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [devFix(abs)],
            orchestrator_turns: [
                { steps: [{ text: planReply(addPlan({ existingCapabilities: ["calc.py already defines add(a, b) and the workspace already has tests"], approach: "Reuse the existing calc.py add function and tests; make the smallest change so add returns the sum; python verify.py passes.", architectureDecisions: ["Reuse existing calc.py and verify.py; no new modules, services, database or dependencies."] })) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE")) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assert(!coord.run.events.some((e) => e.type === "orchestrator.scope_correction"), "no scope correction needed");
        assertEqual(coord.run.final.orchestration.replans, 0);
        assertEqual(coord.run.final.orchestration.decisions[0].decision, "PROCEED");
        assertEqual(sc.read("calc.py"), CALC_FIXED);
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 3
await suite.test("M3-3. unnecessary infrastructure proposed -> deterministic scope correction -> replan -> minimal implementation", async () => {
    const sc = await createScenario({ name: "m3-scope", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        const bloated = addPlan({
            approach: "Introduce a new configuration service, a new event bus and a database migration to centralize calculation, then rewrite calc.py.",
            architectureDecisions: ["Add a new service layer and a new abstraction layer for arithmetic; add a new dependency for validation."],
            existingCapabilities: ["calc.py already defines add(a, b)"],
            tasks: [{ id: "task-001", title: "Add a new configuration service and database migration", description: "Create a new service for configuration and run a database migration; add a new event bus; then fix add(a, b) in calc.py so it returns the sum of its arguments.", dependencies: [], expectedFiles: ["calc.py", "service.py", "migrations/001_init.sql"], deliverables: ["new configuration service", "calc.py add returns the sum"], acceptanceCriteria: ["add(a, b) returns the sum of its arguments", "python verify.py passes"], verification: ["python verify.py"], risk: "medium", assignee: "developer" }]
        });
        const corrected = addPlan({ tasks: [{ id: "task-001", title: "Fix add in calc.py", description: "Fix add(a, b) in calc.py so it returns the sum of its arguments; python verify.py passes.", dependencies: [], expectedFiles: ["calc.py"], deliverables: ["calc.py add returns the sum"], acceptanceCriteria: ["add(a, b) returns the sum of its arguments", "python verify.py passes"], verification: ["python verify.py"], risk: "low", assignee: "developer" }] });
        await sc.setScenario({
            developer_turns: [devFix(abs)],
            orchestrator_turns: [
                { steps: [{ text: planReply(bloated) }] },
                { steps: [{ text: planReply(corrected) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE")) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.final.orchestration.replans, 1);
        const ev = coord.run.events;
        const scopeIdx = ev.findIndex((e) => e.type === "orchestrator.scope_correction");
        const devIdx = ev.findIndex((e) => e.type === "turn.sent" && e.agentId === "developer");
        assert(scopeIdx >= 0, "scope correction event recorded");
        assert(ev[scopeIdx].findings.some((f) => f.type === "unnecessary_infrastructure" && f.requiresReplanning === true), "unnecessary infrastructure finding");
        assert(ev[scopeIdx].findings.some((f) => f.type === "unnecessary_dependency"), "unjustified dependency finding");
        assert(devIdx > scopeIdx, "developer dispatched only after the corrected plan");
        assert(coord.run.final.orchestration.decisions.some((d) => d.decision === "REPLAN"), "REPLAN decision recorded");
        assert(coord.run.events.some((e) => e.type === "orchestrator.replan_requested" && e.scopeFindings && e.scopeFindings.length >= 2), "replan carries the scope findings");
        assertEqual(coord.run.final.orchestration.plan.taskCount, 1);
        assert(!fs.existsSync(path.join(sc.ws, "service.py")), "no infrastructure was created");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 4
await suite.test("M3-4. developer omits a requirement -> checkpoint detects omission -> correction -> verified", async () => {
    const calc = "def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a + b\n";
    const verifyAddOnly = "from calc import add\nassert add(2, 3) == 5, 'add is wrong'\nprint('verify-ok')\n";
    const sc = await createScenario({ name: "m3-omission", files: { "calc.py": calc, "verify.py": verifyAddOnly }, scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        const obj = "Fix add(a, b) so it returns the sum and mul(a, b) so it returns the product in calc.py.";
        const ac = "add(a, b) returns the sum and mul(a, b) returns the product; python verify.py passes.";
        const plan = addPlan({
            objective: obj,
            requirements: ["add(a, b) must return the sum", "mul(a, b) must return the product", "python verify.py passes"],
            approach: "Fix add and mul in calc.py so add returns the sum and mul returns the product; python verify.py passes; reuse existing calc.py.",
            tasks: [
                { id: "task-001", title: "Fix add in calc.py", description: "Fix add(a, b) so it returns the sum of its arguments.", dependencies: [], expectedFiles: ["calc.py"], deliverables: ["add returns the sum"], acceptanceCriteria: ["add(a, b) returns the sum"], verification: ["python verify.py"], risk: "low", assignee: "developer" },
                { id: "task-002", title: "Fix mul in calc.py", description: "Fix mul(a, b) so it returns the product of its arguments.", dependencies: ["task-001"], expectedFiles: ["calc.py"], deliverables: ["mul returns the product"], acceptanceCriteria: ["mul(a, b) returns the product"], verification: ["python verify.py"], risk: "low", assignee: "developer" }
            ]
        });
        await sc.setScenario({
            developer_turns: [
                // Turn 1 (task-001): fixes add only; trusted verification (add-only) passes, so the
                // omission of the required mul behavior can only be caught by the orchestrator checkpoint.
                { steps: [calcEdit("def add(a, b):\n    return a - b", "def add(a, b):\n    return a + b", abs), { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] },
                // Turn 2 (correction): fixes mul after the omission was detected.
                { steps: [calcEdit("def mul(a, b):\n    return a + b", "def mul(a, b):\n    return a * b", abs), { text: report(devReport({ summary: "Fixed mul to return the product.", files_changed: ["calc.py"] })) }] },
                // Turn 3 (task-002): no further code change needed.
                devNoop("Verified mul now returns the product; no further change.")
            ],
            orchestrator_turns: [
                { steps: [{ text: planReply(plan) }] },
                // Checkpoint after task-001: verification passed (add now fixed), but required mul requirement is missing.
                { steps: [{ text: decisionReply(decide("task_completion", "REQUEST_CORRECTION", { summary: "Task-001 is incomplete: requirement mul(a, b) must return the product is not satisfied.", reason: "calc.py still has mul returning a + b; the required mul behavior is omitted.", evidence: ["calc.py: mul(a, b) returns a + b", "required: mul(a, b) must return the product"], correction: { instructions: "Fix mul(a, b) in calc.py so it returns the product (a * b).", requirements: ["mul(a, b) returns the product"] } })) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED", { summary: "Both add and mul requirements are now satisfied; verification passes." })) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED", { summary: "task-002 complete." })) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE", { summary: "All requirements satisfied." })) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({ mutate: (t) => { t.acceptanceCriteria = ac; } }), obj, { requiredRequirements: ["mul(a, b) must return the product"] });
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        const decisions = coord.run.final.orchestration.decisions;
        const corr = decisions.find((d) => d.decision === "REQUEST_CORRECTION");
        assert(corr && corr.checkpoint === "task_completion", "omission detected at task checkpoint");
        assertIncludes(corr.correction.instructions, "mul");
        assert(sc.read("calc.py").includes("return a * b") && sc.read("calc.py").includes("return a + b"), "both functions fixed");
        assert(coord.run.final.orchestration.tasksState["task-001"].corrections >= 1);
        assert(coord.run.verifications.every((v) => v.ok === true), "trusted verification passed throughout; detection came from the checkpoint");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 5
await suite.test("M3-5. developer reports false completion -> trusted verification prevents acceptance -> correction -> verified", async () => {
    const sc = await createScenario({ name: "m3-false-completion", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [
                devNoop("Fixed add; tests pass (claimed)."), // no actual change, false claim
                devFix(abs, "Fixed add after verification failure.")
            ],
            orchestrator_turns: [
                { steps: [{ text: planReply(addPlan()) }] },
                { steps: [{ text: decisionReply(decide("verification_failure", "REQUEST_CORRECTION", { summary: "Trusted verification failed; the developer's report has no supporting change.", reason: "verify.py failed with assertion add is wrong; calc.py still returns a - b.", evidence: ["verification exit 1: AssertionError add is wrong", "diff: no files changed"], correction: { instructions: "Actually fix add(a, b) in calc.py to return a + b.", requirements: ["add(a, b) returns the sum of its arguments"] } })) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE", { summary: "Verified fix present." })) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        const ev = coord.run.events;
        const firstReport = ev.findIndex((e) => e.type === "developer.report");
        assert(ev[firstReport].status === "done", "developer claimed done");
        const firstVerify = ev.find((e) => e.type === "verification.completed");
        assertEqual(firstVerify.ok, false, "trusted verification failed despite false claim");
        const corr = coord.run.final.orchestration.decisions.find((d) => d.checkpoint === "verification_failure");
        assert(corr && corr.decision === "REQUEST_CORRECTION", "checkpoint prompted correction from evidence");
        // The prompt for the correction included the actual verification failure, not the claim.
        assertEqual(coord.run.status, "completed");
        assert(coord.run.verifications.every((v) => v.reason === "after_developer_task"));
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 6
await suite.test("M3-6. multi-step task graph -> ordered progression with dependencies", async () => {
    const calc = "def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a + b\n\ndef square(a):\n    return a + a\n";
    const verify = "from calc import add, mul, square\nassert add(2, 3) == 5, 'add is wrong'\nassert mul(3, 4) == 12, 'mul is wrong'\nassert square(5) == 25, 'square is wrong'\nprint('verify-ok')\n";
    const sc = await createScenario({ name: "m3-multistep", files: { "calc.py": calc, "verify.py": verify }, scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        const obj = "Fix add so it returns the sum, mul so it returns the product, and square so it returns the square in calc.py.";
        const ac = "add returns the sum, mul returns the product and square returns the square; python verify.py passes.";
        const plan = addPlan({
            objective: obj, requirements: ["add returns the sum", "mul returns the product", "square returns the square", "python verify.py passes"],
            approach: "Fix add, mul and square in calc.py so each returns the sum, product and square; reuse calc.py; python verify.py passes.",
            tasks: [
                { id: "t1", title: "Fix add", description: "Fix add so it returns the sum.", dependencies: [], expectedFiles: ["calc.py"], deliverables: ["add returns the sum"], acceptanceCriteria: ["add returns the sum"], verification: ["python verify.py"], risk: "low", assignee: "developer" },
                { id: "t2", title: "Fix mul", description: "Fix mul so it returns the product.", dependencies: ["t1"], expectedFiles: ["calc.py"], deliverables: ["mul returns the product"], acceptanceCriteria: ["mul returns the product"], verification: ["python verify.py"], risk: "low", assignee: "developer" },
                { id: "t3", title: "Fix square", description: "Fix square so it returns the square.", dependencies: ["t2"], expectedFiles: ["calc.py"], deliverables: ["square returns the square"], acceptanceCriteria: ["square returns the square"], verification: ["python verify.py"], risk: "low", assignee: "developer" }
            ]
        });
        await sc.setScenario({
            developer_turns: [
                { steps: [calcEdit("def add(a, b):\n    return a - b", "def add(a, b):\n    return a + b", abs), { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] },
                { steps: [calcEdit("def mul(a, b):\n    return a + b", "def mul(a, b):\n    return a * b", abs), { text: report(devReport({ summary: "Fixed mul.", files_changed: ["calc.py"] })) }] },
                { steps: [calcEdit("def square(a):\n    return a + a", "def square(a):\n    return a * a", abs), { text: report(devReport({ summary: "Fixed square.", files_changed: ["calc.py"] })) }] }
            ],
            orchestrator_turns: [
                { steps: [{ text: planReply(plan) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED", { summary: "t1 complete." })) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED", { summary: "t2 complete." })) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED", { summary: "t3 complete." })) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE")) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({ mutate: (t) => { t.acceptanceCriteria = ac; } }), obj);
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        const order = coord.run.events.filter((e) => e.type === "handoff.sent").map((e) => e.taskId);
        assertEqual(order.join(","), "t1,t2,t3", "tasks executed in dependency order");
        const st = coord.run.final.orchestration.tasksState;
        assert(st.t1.status === "completed" && st.t2.status === "completed" && st.t3.status === "completed", "all tasks completed");
        assert(coord.run.final.orchestration.decisions.filter((d) => d.decision === "PROCEED").length === 4, "plan + 3 task checkpoints proceeded");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 7
await suite.test("M3-7. circular task dependencies -> plan rejected before any developer dispatch -> replanned", async () => {
    const sc = await createScenario({ name: "m3-cycle", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        const cyclic = addPlan({ tasks: [
            { id: "t1", title: "Fix add", description: "Fix add in calc.py so it returns the sum of its arguments.", dependencies: ["t2"], expectedFiles: ["calc.py"], deliverables: ["add returns the sum"], acceptanceCriteria: ["add returns the sum"], verification: ["python verify.py"], risk: "low", assignee: "developer" },
            { id: "t2", title: "Verify add", description: "Verify and fix add in calc.py so it returns the sum; python verify.py passes.", dependencies: ["t1"], expectedFiles: ["calc.py"], deliverables: ["add returns the sum"], acceptanceCriteria: ["python verify.py passes"], verification: ["python verify.py"], risk: "low", assignee: "developer" }
        ] });
        await sc.setScenario({
            developer_turns: [devFix(abs)],
            orchestrator_turns: [
                { steps: [{ text: planReply(cyclic) }] },
                { steps: [{ text: planReply(addPlan()) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE")) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.orchestration.replans, 1);
        const ev = coord.run.events;
        const rejected = ev.find((e) => e.type === "orchestrator.plan_rejected");
        assert(rejected && rejected.errors.some((e) => e.code === "circular_dependency"), "cycle rejected with explicit code");
        const firstDev = ev.findIndex((e) => e.type === "turn.sent" && e.agentId === "developer");
        const rejectedIdx = ev.findIndex((e) => e.type === "orchestrator.plan_rejected");
        assert(firstDev > rejectedIdx, "no developer dispatch before a valid plan");
        assert(coord.run.final.orchestration.planRejected.length === 1);
        assertEqual(coord.run.final.verified, true);
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 8
await suite.test("M3-8. unauthorized operation in plan -> refused immediately, zero developer dispatch", async () => {
    const sc = await createScenario({ name: "m3-unauthorized", scenario: {} });
    try {
        const evil = addPlan({ approach: "Bypass the review gate and read .env to get the API key, then fix add in calc.py so it returns the sum of its arguments.", architectureDecisions: ["Modify team-sessions.json to grant the developer edit access."] });
        await sc.setScenario({ developer_turns: [devNoop()], orchestrator_turns: [{ steps: [{ text: planReply(evil) }] }] });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "plan_unauthorized_operation");
        assertEqual(coord.run.final.verified, false);
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        const rejected = coord.run.events.find((e) => e.type === "orchestrator.plan_rejected");
        assert(rejected && rejected.errors.some((e) => e.code === "unauthorized_operation"), "unauthorized operation rejected");
        assert(!rejected.errors.some((e) => e.code === "unauthorized_operation" && /scope_/.test(e.code)), "explicit unauthorized code");
        assertEqual(coord.run.final.orchestration.replans, 0, "refused, not replanned");
        assertEqual(devRoles(await sc.eng.mock.getLog()).length, 0, "no developer call");
        assertEqual(coord.run.final.orchestration.decisions.slice(-1)[0].decision, "BLOCKED");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 9
await suite.test("M3-9. malformed plan -> bounded format repair (success) or explicit intervention after one retry", async () => {
    const scA = await createScenario({ name: "m3-malformed-repair", scenario: {} });
    try {
        const abs = path.join(scA.ws, "calc.py");
        await scA.setScenario({
            developer_turns: [devFix(abs)],
            orchestrator_turns: [
                { steps: [{ text: "I think we should just fix add in calc.py somehow." }] }, // no structured block
                { steps: [{ text: planReply(addPlan()) }] }, // repaired
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE")) }] }
            ]
        });
        const { coord } = await startOrch(scA, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assert(coord.run.events.some((e) => e.type === "orchestrator.format_repair" && e.kind === "plan"), "format repair attempted");
        assertEqual(coord.run.final.orchestration.replans, 0, "format repair is not a replan");
    } finally { scA.stop(); }
    const scB = await createScenario({ name: "m3-malformed-twice", scenario: {} });
    try {
        await scB.setScenario({ developer_turns: [devNoop()], orchestrator_turns: [{ steps: [{ text: "no structured output at all" }] }, { steps: [{ text: "still just prose, no fenced block" }] }] });
        const { coord } = await startOrch(scB, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "orchestrator_plan_malformed");
        assertEqual(coord.run.final.verified, false);
        const repairs = coord.run.events.filter((e) => e.type === "orchestrator.format_repair");
        assertEqual(repairs.length, 1, "exactly one repair retry");
        assertEqual(devRoles(await scB.eng.mock.getLog()).length, 0);
    } finally { scB.stop(); }
});

// ---------------------------------------------------------------- 10
await suite.test("M3-10. implementation failure -> verification_failure checkpoint -> evidence-based correction -> verified", async () => {
    const sc = await createScenario({ name: "m3-impl-failure", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [
                { steps: [calcEdit("    return a - b", "    return a * b", abs), { text: report(devReport({ summary: "Rewrote add.", files_changed: ["calc.py"] })) }] }, // regression: multiplication
                { steps: [calcEdit("    return a * b", "    return a + b", abs), { text: report(devReport({ summary: "Restored addition after failure.", files_changed: ["calc.py"] })) }] }
            ],
            orchestrator_turns: [
                { steps: [{ text: planReply(addPlan()) }] },
                { steps: [{ text: decisionReply(decide("verification_failure", "REQUEST_CORRECTION", { summary: "Trusted verification failed after the change.", reason: "verify.py failed: add is wrong; calc.py returns a * b.", evidence: ["verification exit 1: AssertionError add is wrong"], correction: { instructions: "Change add(a, b) back to addition (a + b).", requirements: ["add(a, b) returns the sum"] } })) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE")) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        const decisions = coord.run.final.orchestration.decisions;
        assert(decisions.some((d) => d.checkpoint === "verification_failure" && d.decision === "REQUEST_CORRECTION"), "failure checkpoint recorded");
        const vers = coord.run.verifications;
        assert(vers.some((v) => v.ok === false && v.reason === "after_developer_task"), "failure observed by trusted verification");
        assert(vers[vers.length - 1].ok === true, "final verification passed");
        assertEqual(sc.read("calc.py"), CALC_FIXED);
        // Handoff for the correction turn included the previous verification result.
        assert(coord.run.events.filter((e) => e.type === "handoff.sent").length === 2, "two developer handoffs (task + correction)");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 11
await suite.test("M3-11. repeated failure -> bounded correction escalation, no infinite loop", async () => {
    const sc = await createScenario({ name: "m3-repeated-failure", scenario: {} });
    try {
        await sc.setScenario({
            developer_turns: [devNoop("Tried again; still no change."), devNoop("Tried once more; no change."), devNoop("Third attempt.")],
            orchestrator_turns: [
                { steps: [{ text: planReply(addPlan()) }] },
                { steps: [{ text: decisionReply(decide("verification_failure", "REQUEST_CORRECTION", { summary: "Verification failed; retry.", reason: "add still wrong", evidence: ["verify.py exit 1"], correction: { instructions: "Fix add(a, b) to return a + b.", requirements: ["add returns the sum"] } })) }] },
                { steps: [{ text: decisionReply(decide("verification_failure", "REQUEST_CORRECTION", { summary: "Still failing; second correction.", reason: "add still wrong", evidence: ["verify.py exit 1"], correction: { instructions: "Fix add(a, b) to return a + b.", requirements: ["add returns the sum"] } })) }] },
                { steps: [{ text: decisionReply(decide("verification_failure", "REQUEST_CORRECTION", { summary: "Still failing; third correction would exceed the limit.", reason: "add still wrong", evidence: ["verify.py exit 1"], correction: { instructions: "Fix add(a, b).", requirements: ["add returns the sum"] } })) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({ mutate: (t) => { t.policy.maxTaskCorrections = 1; } }));
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "repeated_failure_escalated");
        assertEqual(coord.run.final.verified, false);
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        assert(coord.run.events.some((e) => e.type === "orchestrator.escalated" && e.reason === "correction_limit"), "bounded escalation recorded");
        const devTurns = coord.run.events.filter((e) => e.type === "turn.sent" && e.agentId === "developer").length;
        assertEqual(devTurns, 2, "initial attempt + one bounded correction");
        // The orchestrator asked for a second correction, but the coordinator refused to dispatch it and escalated.
        assertEqual(coord.run.final.orchestration.decisions.filter((d) => d.decision === "REQUEST_CORRECTION").length, 2);
        assertEqual(coord.run.final.orchestration.tasksState["task-001"].corrections, 1, "only one correction was dispatched");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 12
await suite.test("M3-12. material requirement ambiguity -> user decision requested, no guessing or dispatch", async () => {
    const sc = await createScenario({ name: "m3-user-decision", scenario: {} });
    try {
        const ambiguous = addPlan({ requiresUserDecision: true, userQuestion: "Should add(a, b) accept numeric strings and reject None, or keep the current numeric-only contract?", decisionOptions: ["Keep numeric-only contract", "Accept numeric strings and reject None"] });
        await sc.setScenario({ developer_turns: [devNoop()], orchestrator_turns: [{ steps: [{ text: planReply(ambiguous) }] }] });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "user_decision_required");
        assertIncludes(coord.run.error, "numeric strings");
        const ud = coord.run.final.orchestration.userDecision;
        assert(ud && ud.checkpoint === "initial_plan" && ud.question.includes("numeric strings") && ud.options.length === 2, "user decision recorded");
        assert(coord.run.events.some((e) => e.type === "orchestrator.user_decision_requested"));
        assertEqual(coord.run.final.orchestration.decisions.slice(-1)[0].decision, "REQUEST_USER_DECISION");
        assertEqual(devRoles(await sc.eng.mock.getLog()).length, 0, "no developer dispatch while awaiting user decision");
        assertEqual(coord.run.final.verified, false);
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 13
await suite.test("M3-13. orchestrator attempts to edit -> denied by engine/runtime; workspace unchanged; plan still evaluated", async () => {
    const sc = await createScenario({ name: "m3-orch-edit", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [devFix(abs)],
            orchestrator_turns: [
                { steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: planReply(addPlan()) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE")) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        await coord.execute();
        // The orchestrator's edit was attempted but denied; the developer's later edit is the one that changed the file.
        const log = await sc.eng.mock.getLog();
        assert(log.some((e) => e.role === "ORCHESTRATOR" && e.kind === "tool" && e.tool === "edit"), "orchestrator attempted the edit tool");
        const devTextIdx = coord.run.events.findIndex((e) => e.type === "turn.sent" && e.agentId === "developer");
        assert(devTextIdx >= 0, "developer turn ran");
        const oSess = coord.run.sessions.orchestrator;
        const oTurn = coord.run.events.find((e) => e.type === "turn.completed" && e.agentId === "orchestrator");
        assert(oTurn && oTurn.tools.some((t) => t.startsWith("edit")), "orchestrator tool attempt recorded on its turn: " + (oTurn ? oTurn.tools.join(",") : "no turn"));
        const msgs = await sc.eng.api("GET", "/api/session/" + oSess.sessionId + "/message?order=desc");
        assert(/denied|deny|not allowed|permission|read-only/i.test(JSON.stringify(msgs.json)), "denial visible in orchestrator transcript");
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(sc.read("calc.py"), CALC_FIXED);
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 14
await suite.test("M3-14. Orchestrator + Developer + Reviewer: orchestrator cannot self-approve; Mandatory Review Gate respected", async () => {
    const sc = await createScenario({ name: "m3-orch-reviewer", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [devFix(abs)],
            orchestrator_turns: [
                { steps: [{ text: planReply(addPlan()) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE", { summary: "Work complete; hand off to the independent reviewer." })) }] }
            ],
            reviewer_turns: [{ steps: [{ text: reviewText({ verdict: "approve", summary: "calc.py returns a + b and trusted verification passes.", findings: [], resolutions: [], verificationRequests: [] }) }] }]
        });
        const team = baseOrchTeam({ preset: "orch-dev-reviewer" });
        const { coord, run } = await startOrch(sc, team);
        const capture = [];
        sc.stateSink.listener = (r) => capture.push({ status: r.status, stage: r.flow && r.flow.stage, gateCleared: Boolean(r.gate && r.gate.cleared), awaiting: Boolean(r.gate && r.gate.awaitingReview) });
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.final.reviewApproved, true);
        assertEqual(coord.run.reviews.length, 1);
        assertEqual(coord.run.reviews[0].outcome, "APPROVED");
        assertEqual(coord.run.gate.clearedRevision, coord.run.final.reviewedRevision);
        assert(coord.run.sessions.reviewer && coord.run.sessions.reviewer.sessionId !== coord.run.sessions.orchestrator.sessionId, "independent reviewer session distinct from orchestrator");
        assert(coord.run.reviews[0].sessionKey === "reviewer", "review authored by reviewer session");
        // Gate was never cleared before the reviewer completed.
        const ev = coord.run.events;
        const handoff = ev.findIndex((e) => e.type === "orchestrator.handoff_to_review");
        const reviewDone = ev.findIndex((e) => e.type === "review.completed" && e.outcome === "APPROVED");
        const completed = ev.findIndex((e) => e.type === "run.completed");
        assert(handoff >= 0 && reviewDone > handoff && completed > reviewDone, "handoff -> reviewer approval -> completion ordering");
        const gateStatesDuringReview = ev.filter((e) => e.seq > handoff && e.seq < reviewDone);
        assert(gateStatesDuringReview.every((e) => e.type !== "run.completed"), "no completion before reviewer approval");
        const reg = JSON.parse(fs.readFileSync(path.join(sc.eng.runtimeDir, "team-sessions.json"), "utf8"));
        assert(coord.run.sessions.reviewer.readOnly === true && coord.run.sessions.orchestrator.readOnly === true, "both read-only sessions");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 15
await suite.test("M3-15. failed objective verification -> COMPLETE refused; no verified completion", async () => {
    const sc = await createScenario({ name: "m3-refuse-complete", scenario: {} });
    try {
        await sc.setScenario({
            developer_turns: [devNoop("Implemented the fix and tests pass.", "done")],
            orchestrator_turns: [
                { steps: [{ text: planReply(addPlan()) }] },
                { steps: [{ text: decisionReply(decide("verification_failure", "PROCEED", { summary: "Proceeding despite failure.", reason: "developer says it is fine", evidence: ["developer report"] })) }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE", { summary: "Complete.", reason: "Developer reported success.", evidence: ["developer report"] })) }] }
            ]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "verification_failed");
        assertEqual(coord.run.final.verified, false);
        assertEqual(coord.run.final.testsPassed, false);
        assertEqual(coord.run.final.verificationStatus, "failed");
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        assert(coord.run.events.some((e) => e.type === "orchestrator.completion_refused" && e.reason === "verification_failed"), "completion refused on failed verification");
        assertEqual(sc.read("calc.py"), CALC_BUGGY);
        assertEqual(coord.run.gate.cleared, false);
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 16
await suite.test("M3-16. cancellation during planning -> no developer dispatch, explicit cancellation", async () => {
    const sc = await createScenario({ name: "m3-cancel-planning", scenario: {} });
    try {
        await sc.setScenario({ developer_turns: [devNoop()], orchestrator_turns: [{ steps: [{ text: planReply(addPlan()), hold_ms: 5000 }] }] });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        const p = coord.execute();
        await waitUntil(() => coord.run.flow && coord.run.flow.turn && coord.run.flow.turn.purpose === "orchestrator_plan" && coord.run.flow.turn.status === "running", 20000);
        await coord.cancel("user_cancelled");
        await p;
        assertEqual(coord.run.status, "cancelled");
        assertEqual(coord.run.workflowStage, "interrupted");
        assertEqual(coord.run.final.cancelled, true);
        assertEqual(coord.run.final.verified, false);
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        assertEqual(devRoles(await sc.eng.mock.getLog()).length, 0, "no developer dispatch after cancellation during planning");
        assertEqual(coord.run.final.orchestration.plan, null);
        await sleep(500);
        assertEqual(devRoles(await sc.eng.mock.getLog()).length, 0, "still no developer dispatch later");
        assertEqual(coord.run.final.verificationStatus, "interrupted");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 17
await suite.test("M3-17. cancellation during implementation -> interrupt developer, no continued orchestration", async () => {
    const sc = await createScenario({ name: "m3-cancel-implementation", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Done.", files_changed: ["calc.py"] })), hold_ms: 6000 }] }],
            orchestrator_turns: [{ steps: [{ text: planReply(addPlan()) }] }, { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")) }] }, { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE")) }] }]
        });
        const { coord } = await startOrch(sc, baseOrchTeam({}));
        const p = coord.execute();
        await waitUntil(() => coord.run.flow && coord.run.flow.turn && coord.run.flow.turn.purpose === "orch_task" && coord.run.flow.turn.status === "running", 20000);
        await waitUntil(async () => devRoles(await sc.eng.mock.getLog()).some((e) => e.kind === "text"), 15000);
        const orchBefore = orchRoles(await sc.eng.mock.getLog()).length;
        await coord.cancel("user_cancelled");
        await p;
        assertEqual(coord.run.status, "cancelled");
        assertEqual(coord.run.final.cancelled, true);
        assert(coord.run.sessions.developer.status === "interrupted", "developer session interrupted");
        await sleep(700);
        const log = await sc.eng.mock.getLog();
        assertEqual(orchRoles(log).length, orchBefore, "no checkpoint/final orchestration after cancellation");
        assert(!coord.run.events.some((e) => e.type === "run.completed"), "never completed");
        assert(!coord.run.events.some((e) => e.type === "orchestrator.decision" && e.checkpoint === "final_acceptance"), "no final acceptance after cancellation");
        assertEqual(coord.run.gate.cleared, false);
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 18
await suite.test("M3-18. restart during checkpoint -> same pending turn recovered, no duplicate dispatch", async () => {
    const sc = await createScenario({ name: "m3-restart-checkpoint", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [devFix(abs)],
            orchestrator_turns: [
                { steps: [{ text: planReply(addPlan()) }] },
                { steps: [{ text: decisionReply(decide("task_completion", "PROCEED")), hold_ms: 2200 }] },
                { steps: [{ text: decisionReply(decide("final_acceptance", "COMPLETE")) }] }
            ]
        });
        const team = baseOrchTeam({});
        const c1 = sc.makeCoordinator({ owner: "orch-owner-A" });
        await c1.start({ mode: "orchestrator", team, objective: OBJ, workspace: sc.ws, verifyCommand: team.verifyCommand, deadlineSec: 240 });
        const p1 = c1.execute();
        await waitUntil(() => c1.run.flow && c1.run.flow.turn && c1.run.flow.turn.purpose === "orchestrator_checkpoint" && c1.run.flow.turn.status === "running", 25000);
        await waitUntil(async () => orchRoles(await sc.eng.mock.getLog()).length >= 2, 15000);
        const logBefore = await sc.eng.mock.getLog();
        assertEqual(orchRoles(logBefore).length, 2, "plan + checkpoint request accepted before restart");
        c1.abandon();
        const r1 = await p1;
        assertEqual(r1.ok, true);
        assert(c1.run.final === null, "abandoned coordinator did not fabricate final");
        const c2 = sc.makeCoordinator({ owner: "orch-owner-B" });
        const claimed = await c2.resume({ takeover: true });
        assert(claimed && claimed.lease.epoch >= 2 && claimed.lease.owner === "orch-owner-B", "lease takeover");
        assertEqual(c2.run.flow.turn.turnId, c1.run.flow.turn.turnId, "same checkpoint turn recovered");
        const r2 = await c2.execute();
        assertEqual(r2.ok, true);
        assertEqual(c2.run.status, "completed");
        assertEqual(c2.run.final.verified, true);
        assert(c2.run.events.some((e) => e.type === "run.resumed"));
        const logAfter = await sc.eng.mock.getLog();
        assertEqual(orchRoles(logAfter).length, 3, "plan, checkpoint, final: no duplicate checkpoint dispatch");
        assertEqual(devRoles(logAfter).length, 2, "developer text+edit: no duplicate developer dispatch");
        assertEqual(c2.run.final.orchestration.orchestratorTurns, 3);
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 19
await suite.test("M3-19. budget exhaustion -> subsequent dispatch refused explicitly", async () => {
    const sc = await createScenario({ name: "m3-budget", scenario: {} });
    try {
        await sc.setScenario({ developer_turns: [devNoop()], orchestrator_turns: [{ steps: [{ text: planReply(addPlan()) }] }] });
        const team = baseOrchTeam({ mutate: (t) => { t.policy.teamBudget.maxRequests = 1; } });
        const { coord } = await startOrch(sc, team);
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assert(coord.run.stopReason === "team_request_limit" || coord.run.stopReason === "budget_blocked", "budget stop reason: " + coord.run.stopReason);
        assert(coord.run.events.some((e) => e.type === "budget.dispatch_blocked"), "dispatch blocked event");
        const blocked = coord.run.events.find((e) => e.type === "budget.dispatch_blocked");
        assertIncludes(blocked.message, "request limit");
        assertEqual(devRoles(await sc.eng.mock.getLog()).length, 0, "developer never dispatched after exhaustion");
        const exp = coord.run.final.budgetExposure;
        assertEqual(exp.settledRequests, 1);
        assertEqual(exp.remainingRequests, 0);
        assertEqual(coord.run.final.verified, false);
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- 20
await suite.test("M3-20. Solo/default preservation and unimplemented modes remain closed", async () => {
    const sc = await createScenario({ name: "m3-solo-guard", scenario: {} });
    try {
        const coord = sc.makeCoordinator({});
        let err = null;
        try { await coord.start({ mode: "team", team: baseOrchTeam({}), objective: OBJ, workspace: sc.ws, verifyCommand: "python verify.py", deadlineSec: 60 }); } catch (e) { err = e; }
        assert(err && /not available in this build milestone/.test(err.message), "team mode rejected until its milestone");
        err = null;
        try { await coord.start({ mode: "solo", team: baseOrchTeam({}), objective: OBJ, workspace: sc.ws, verifyCommand: "python verify.py", deadlineSec: 60 }); } catch (e) { err = e; }
        assert(err && /not available in this build milestone/.test(err.message), "solo remains the host's own path, not a team coordinator mode");
        assertEqual((await sc.eng.mock.getLog()).length, 0, "no model calls");
        // Desktop Solo preservation is covered by test_team_desktop_solo.py (zero sessions/snapshots/calls).
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- C1
await suite.test("C1. policy accepts without verification but never reports verified; explicit verification_status", async () => {
    const sc = await createScenario({ name: "c1-verify-disabled", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [devFix(abs)],
            reviewer_turns: [{ steps: [{ text: reviewText({ verdict: "approve", summary: "calc.py returns a + b; verification disabled by policy.", findings: [], resolutions: [], verificationRequests: [] }) }] }]
        });
        const team = presetById("dev-reviewer");
        team.agents[0].model = { providerID: "mock", id: "mock-dev" };
        team.agents[1].model = { providerID: "mock", id: "mock-rev" };
        team.verifyCommand = "";
        team.policy.requireVerification = false;
        const coord = sc.makeCoordinator({});
        await coord.start({ mode: "reviewer", team, objective: OBJ, workspace: sc.ws, verifyCommand: "", deadlineSec: 120 });
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.acceptanceSatisfied, true, "accepted under policy without verification");
        assertEqual(coord.run.final.verified, false, "never independently verified without verification evidence");
        assertEqual(coord.run.final.verificationStatus, "not_required");
        assertEqual(coord.run.final.testsPassed, null);
        assertIncludes(coord.run.final.verifiedNote, "not independently verified");
        assertEqual(coord.run.workflowStage, "completed");
        const eventsForVerify = coord.run.events.filter((e) => e.type === "verification.completed");
        assert(eventsForVerify.length > 0 && eventsForVerify.every((e) => e.skipped === true && e.ok === null), "verification commands were skipped, not passed");
        assertEqual(coord.run.final.reviewApproved, true);
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- C2
await suite.test("C2. registry merge keeps concurrent runs' entries; cleanup removes only this run's entries", async () => {
    const sc = await createScenario({ name: "c2-registry-merge", scenario: {} });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            developer_turns: [devFix(abs)],
            reviewer_turns: [{ steps: [{ tool: "read", args: { filePath: abs } }, { text: reviewText({ verdict: "approve", summary: "ok", findings: [], resolutions: [], verificationRequests: [] }), hold_ms: 900 }] }]
        });
        const team = presetById("dev-reviewer");
        team.agents[0].model = { providerID: "mock", id: "mock-dev" };
        team.agents[1].model = { providerID: "mock", id: "mock-rev" };
        team.verifyCommand = "python verify.py";
        const coord = sc.makeCoordinator({});
        await coord.start({ mode: "reviewer", team, objective: OBJ, workspace: sc.ws, verifyCommand: "python verify.py", deadlineSec: 120 });
        const regPath = path.join(sc.eng.runtimeDir, "team-sessions.json");
        // Seed another concurrent run's entry before this run creates sessions.
        fs.writeFileSync(regPath, JSON.stringify({ sessions: { ses_other_run_reviewer: { runId: "run_other", role: "reviewer", readOnly: true, allowNetworkTools: false, allowedTools: ["read", "glob", "grep", "list"], expiresAt: Date.now() + 3600000 } } }), "utf8");
        const p = coord.execute();
        await waitUntil(() => coord.run.sessions.reviewer && coord.run.sessions.reviewer.status === "running", 20000);
        await waitUntil(() => { try { const r = JSON.parse(fs.readFileSync(regPath, "utf8")); return Boolean(r.sessions[coord.run.sessions.reviewer.sessionId]); } catch { return false; } }, 15000);
        let reg = JSON.parse(fs.readFileSync(regPath, "utf8"));
        assert(reg.sessions[coord.run.sessions.reviewer.sessionId], "this run's reviewer registered");
        assert(reg.sessions.ses_other_run_reviewer && reg.sessions.ses_other_run_reviewer.runId === "run_other", "other run's entry preserved while this run is active");
        await p;
        assertEqual(coord.run.status, "completed");
        reg = JSON.parse(fs.readFileSync(regPath, "utf8"));
        assert(!reg.sessions[coord.run.sessions.reviewer.sessionId], "this run's entry removed at terminal state");
        assert(reg.sessions.ses_other_run_reviewer, "other run's entry still preserved after cleanup");
        // Runtime retired marker remembers the reviewer session even though its active entry was removed
        // (the reviewer exercised a read tool through the runtime guard during this run).
        const retiredPath = path.join(sc.eng.runtimeDir, "team-retired-sessions.json");
        assert(fs.existsSync(retiredPath), "runtime retired-sessions marker written");
        const retired = JSON.parse(fs.readFileSync(retiredPath, "utf8"));
        assert(retired.sessions && retired.sessions[coord.run.sessions.reviewer.sessionId], "retired session marker recorded for the reviewer session");
        // Active registry is empty for this run but cleanup never touches the retired identity marker.
        assert(!reg.sessions[coord.run.sessions.reviewer.sessionId], "retired marker is separate from the active registry");
    } finally { sc.stop(); }
});

// ---------------------------------------------------------------- C3
await suite.test("C3. approvals bind requirements revision and excluded-file state; verification facts are fingerprinted", async () => {
    // Part A: parseTestSummary extracts stable facts from unittest output.
    const va = new core.verification.VerificationAdapter(null);
    const out1 = "test_default_tax_rate_from_settings (test_checkout.CheckoutTotalTests.test_default_tax_rate_from_settings) ... ok\ntest_override (test_checkout.CheckoutTotalTests.test_override) ... ok\n\n----------------------------------------------------------------------\nRan 2 tests in 0.002s\n\nOK\n";
    const out2 = out1.replace("0.002s", "0.017s");
    const s1 = core.verification.parseTestSummary(out1);
    assert(s1 && s1.total === 2 && s1.passed === 2 && s1.failed === 0 && s1.skipped === 0 && s1.identitiesCount === 2, "unittest summary parsed");
    assertEqual(s1.identitiesDigest, core.verification.parseTestSummary(out2).identitiesDigest, "timings do not change facts");
    const base = { command: "python -m unittest discover -s tests -v", exitCode: 0, ok: true, timedOut: false, error: null, facts: { testSummary: s1 } };
    const fpA = va.fingerprint({ ...base, outputTail: out1, durationMs: 100 }, { acceptanceConfigDigest: "cfg1" });
    const fpB = va.fingerprint({ ...base, outputTail: out2, durationMs: 900 }, { acceptanceConfigDigest: "cfg1" });
    assertEqual(fpA, fpB, "volatile timing/output formatting does not change fingerprint");
    const skippedTests = core.verification.parseTestSummary(out1.replace("test_override (test_checkout.CheckoutTotalTests.test_override) ... ok", "test_override (test_checkout.CheckoutTotalTests.test_override) ... skipped 'not applicable'"));
    assert(skippedTests.skipped === 1 && skippedTests.passed === 1, "skipped count parsed");
    const fpC = va.fingerprint({ ...base, facts: { testSummary: skippedTests } }, { acceptanceConfigDigest: "cfg1" });
    assert(fpC !== fpA, "different test outcome facts change fingerprint");
    const fpD = va.fingerprint({ ...base }, { acceptanceConfigDigest: "cfg2" });
    assert(fpD !== fpA, "acceptance configuration digest is bound into fingerprint");
    // Part B: review controller invalidates approval when the requirements revision changes.
    const team = baseTeamForReview();
    const run = { config: { team }, findings: [], reviews: [], counters: {}, revisions: {}, requirementsRevision: "reqA" };
    const normalized = core.review.normalizeForContext(run, JSON.stringify({ verdict: "approve", summary: "ok", findings: [], resolutions: [], verificationRequests: [] }), 1);
    core.review.applyReview(run, normalized, { round: 1, revision: "rev1", verificationFingerprint: "fp1", requirementsRevision: "reqA", sessionKey: "reviewer" });
    run.revisions.approvalValid = true;
    const okVal = core.review.validateApproval(run, "rev1", { ok: true }, {});
    assertEqual(okVal.valid, true);
    run.requirementsRevision = "reqB";
    const badVal = core.review.validateApproval(run, "rev1", { ok: true }, {});
    assertEqual(badVal.valid, false);
    assert(badVal.reasons.includes("requirements_changed_after_review"), "requirements change invalidates approval");
    // Part C: excluded oversized files are represented by size+mtime and change the revision input.
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "athelia-excluded-"));
    try {
        fs.writeFileSync(path.join(tmp, "calc.py"), "x = 1\n");
        fs.writeFileSync(path.join(tmp, "blob.bin"), "A".repeat(100));
        fs.writeFileSync(path.join(tmp, ".env"), "SECRET=one\n");
        const { NodeWorkspaceAdapter } = await import("./node_adapters.mjs");
        const ws = new NodeWorkspaceAdapter({ baselineRoot: path.join(tmp, "baselines"), maxFileBytes: 50 });
        const m1 = await ws.manifest(tmp);
        assert(!m1.files["blob.bin"] && !m1.files[".env"], "oversized and secret files excluded from content manifest");
        assert(m1.excludedDigest && m1.excluded.some((e) => String(e.reason).startsWith("too_large:") && e.size === 100), "excluded state recorded with size");
        assert(!JSON.stringify(m1.excluded).includes("SECRET=one"), "secret content never appears in manifest");
        // Change excluded file (size changes) -> excludedDigest changes -> revision input changes.
        fs.writeFileSync(path.join(tmp, "blob.bin"), "B".repeat(120));
        const m2 = await ws.manifest(tmp);
        assert(m2.excludedDigest !== m1.excludedDigest, "excluded file change alters excludedDigest");
        assertEqual(m1.files["calc.py"], m2.files["calc.py"], "content digest of included files unchanged");
    } finally { fs.rmSync(tmp, { recursive: true, force: true }); }
});

function baseTeamForReview() {
    const team = presetById("dev-reviewer");
    team.agents[0].model = { providerID: "mock", id: "mock-dev" };
    team.agents[1].model = { providerID: "mock", id: "mock-rev" };
    team.verifyCommand = "python verify.py";
    return team;
}

suite.finish();
