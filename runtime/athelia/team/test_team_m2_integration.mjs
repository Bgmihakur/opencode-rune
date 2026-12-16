// Milestone 2 integration tests: real isolated OpenCode engine + scripted mock provider +
// Athelia runtime plugin. Covers every acceptance scenario in the Codex M1 ruling for
// Developer + Reviewer and the Mandatory Review Gate.

import fs from "node:fs";
import path from "node:path";
import { createSuite, assert, assertEqual, assertIncludes, waitUntil } from "./test_lib.mjs";
import {
    createScenario, baseTeam, report, reviewText, devReport, calcEdit, CALC_BUGGY, CALC_FIXED, VERIFY_PY, VERIFY_MUL
} from "./test_env.mjs";

const suite = createSuite("arch03-m2-integration", process.env.TEAM_OUT ? path.join(process.env.TEAM_OUT, "m2-integration-results.json") : null);
const OBJ = "Fix add(a, b) in calc.py so it returns the sum of its arguments.";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function startRun(sc, team, objective = OBJ) {
    const coord = sc.makeCoordinator({});
    const run = await coord.start({ mode: "reviewer", team, objective, workspace: sc.ws, verifyCommand: team.verifyCommand, deadlineSec: 180, composerModel: { providerID: "mock", id: "mock-dev" } });
    return { coord, run };
}

await suite.test("1. developer implements correct solution -> independent reviewer approves; verified; ledger/evidence recorded", async () => {
    const sc = await createScenario({
        name: "m2-approve",
        scenario: {
            developer_turns: [{ steps: [calcEdit(CALC_BUGGY.trim().split("\n")[1], "    return a + b"), { text: report(devReport({ summary: "Changed add() to return a + b.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [{ steps: [{ text: reviewText({ verdict: "approve", summary: "calc.py returns a + b and trusted verification passes.", findings: [], resolutions: [], verificationRequests: [] }) }] }]
        }
    });
    try {
        // relative path edit needs the workspace absolute path in the tool args
        sc.scenario.developer_turns[0].steps[0] = calcEdit("    return a - b", "    return a + b", path.join(sc.ws, "calc.py"));
        await sc.setScenario(sc.scenario);
        const team = baseTeam({});
        const { coord, run } = await startRun(sc, team);
        // Capture the runtime registry while the reviewer session is active (terminal states clean up this run's entries).
        let activeReviewerRegistry = null;
        const regPath = path.join(sc.eng.runtimeDir, "team-sessions.json");
        sc.stateSink.listener = (r) => {
            if (activeReviewerRegistry || !r.sessions || !r.sessions.reviewer || !r.sessions.reviewer.sessionId) return;
            try {
                const reg = JSON.parse(fs.readFileSync(regPath, "utf8"));
                if (reg.sessions && reg.sessions[r.sessions.reviewer.sessionId]) activeReviewerRegistry = { sessionId: r.sessions.reviewer.sessionId, entry: reg.sessions[r.sessions.reviewer.sessionId] };
            } catch { /* ignore */ }
        };
        const res = await coord.execute();
        assertEqual(res.ok, true);
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.workflowStage, "verified");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.final.reviewApproved, true);
        assertEqual(coord.run.final.testsPassed, true);
        assertEqual(coord.run.final.acceptanceSatisfied, true);
        assertEqual(coord.run.final.directWorkspaceEdits, true);
        assertIncludes(coord.run.disclosure, "edits files directly");
        assertEqual(sc.read("calc.py"), CALC_FIXED);
        assertEqual(coord.run.reviews.length, 1);
        assertEqual(coord.run.reviews[0].outcome, "APPROVED");
        assertEqual(coord.run.reviews[0].invalidated, undefined);
        assertEqual(coord.run.gate.cleared, true);
        assertEqual(coord.dependentsMayAdvance(coord.run), true);
        const led = coord.run.ledger;
        assert(led.total.requests === 3, "expected 3 model requests (dev tool+text, reviewer text), got " + led.total.requests);
        assert(led.total.costUsd > 0, "mock priced models should record cost");
        assertEqual(led.agents.developer.usage.requests, 2);
        assertEqual(led.agents.reviewer.usage.requests, 1);
        assertEqual(led.categories.implementation.costUsd, led.agents.developer.usage.costUsd);
        assertEqual(led.categories.review.costUsd, led.agents.reviewer.usage.costUsd);
        assert(Math.abs((led.categories.implementation.costUsd + led.categories.review.costUsd) - led.total.costUsd) < 1e-9, "categories sum to total spend");
        assertEqual(led.outcomes.failedAttempts, 0);
        const log = await sc.eng.mock.getLog();
        assertEqual(log.map((e) => e.role + ":" + e.kind).join(","), "DEVELOPER:tool,DEVELOPER:text,REVIEWER:text");
        // Runtime team-session registry registered the reviewer session read-only while active; terminal cleanup removed it (C2).
        const revSid = coord.run.sessions.reviewer.sessionId;
        assert(activeReviewerRegistry && activeReviewerRegistry.sessionId === revSid && activeReviewerRegistry.entry.readOnly === true && activeReviewerRegistry.entry.allowNetworkTools === false && activeReviewerRegistry.entry.allowedTools.join(",") === "read,glob,grep,list", "reviewer registered read-only with runtime while active");
        const regFinal = JSON.parse(fs.readFileSync(regPath, "utf8"));
        assert(!regFinal.sessions[revSid], "reviewer entry removed from active registry at terminal state");
        assert(coord.run.verifications.length === 2 && coord.run.verifications.every((v) => v.ok === true), "verify after dev + acceptance recheck");
        assertEqual(coord.run.final.reviewedRevision, coord.run.final.currentRevision);
    } finally { sc.stop(); }
});

await suite.test("2. developer introduces defect -> reviewer identifies evidence-backed finding -> developer corrects -> reviewer verifies fix -> approved", async () => {
    const edit1 = calcEdit("    return a - b", "    return a * b", "");
    const sc = await createScenario({
        name: "m2-correct-cycle",
        scenario: {
            developer_turns: [
                { steps: [edit1, { text: report(devReport({ summary: "Implemented add via multiplication.", files_changed: ["calc.py"] })) }] },
                { steps: [{ tool: "edit", args: { oldString: "    return a * b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Corrected add() to use +.", files_changed: ["calc.py"], requests: [{ findingId: "F1", action: "accept", explanation: "Replaced multiplication with addition.", evidence: "calc.py: return a + b" }] })) }] }
            ],
            reviewer_turns: [
                { steps: [{ text: reviewText({ verdict: "request_changes", summary: "add() multiplies instead of adding; verification fails.", findings: [{ id: "F1", severity: "high", title: "add() multiplies operands", requirement: "Return the sum of the arguments", files: ["calc.py"], evidence: "return a * b", explanation: "a * b is the product, not the sum.", recommendation: "Return a + b.", resolutionCriteria: "calc.py returns a + b and verify.py passes." }], resolutions: [], verificationRequests: [] }) }] },
                { steps: [{ text: reviewText({ verdict: "approve", summary: "Correction verified; calc.py adds and verify.py passes.", findings: [], resolutions: [{ findingId: "F1", status: "verified", explanation: "calc.py now returns a + b and trusted verification passed." }], verificationRequests: [] }) }] }
            ]
        }
    });
    try {
        // patch scenario tool args with absolute path (relative edit args work too, absolute is explicit)
        const abs = path.join(sc.ws, "calc.py");
        sc.scenario.developer_turns[0].steps[0] = calcEdit("    return a - b", "    return a * b", abs);
        sc.scenario.developer_turns[1].steps[0] = { tool: "edit", args: { path: abs, oldString: "    return a * b", newString: "    return a + b" } };
        await sc.setScenario(sc.scenario);
        const team = baseTeam({ maxRounds: 2 });
        const { coord, run } = await startRun(sc, team);
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.final.reviewApproved, true);
        assertEqual(sc.read("calc.py"), CALC_FIXED);
        assertEqual(coord.run.reviews.length, 2);
        assertEqual(coord.run.reviews[0].outcome, "CHANGES_REQUIRED");
        assertEqual(coord.run.reviews[1].outcome, "APPROVED");
        assertEqual(coord.run.findings.length, 1);
        const f = coord.run.findings[0];
        assertEqual(f.id, "F1");
        assertEqual(f.severity, "high");
        assertEqual(f.status, "verified");
        assertIncludes(f.evidence, "return a * b");
        assert(Array.isArray(f.files) && f.files.includes("calc.py"));
        assert(f.resolutionCriteria && f.recommendation && f.explanation);
        assertEqual(f.developerResponse.action, "accept");
        assertEqual(f.firstSeenRound, 1);
        assertEqual(f.lastSeenRound, 2);
        assert(coord.run.events.some((e) => e.type === "review.completed" && e.outcome === "CHANGES_REQUIRED"));
        assert(coord.run.events.some((e) => e.type === "review.completed" && e.outcome === "APPROVED"));
        assert(coord.run.verifications.some((v) => v.reason === "after_developer_turn" && v.round === 1 && v.ok === false), "first verification failed on defective code");
        assert(coord.run.verifications.some((v) => v.reason === "after_developer_turn" && v.round === 2 && v.ok === true), "verification passed after correction");
        assertEqual(coord.run.ledger.total.requests, 6);
        const log = await sc.eng.mock.getLog();
        assertEqual(log.map((e) => e.role + ":" + e.kind).join(","), "DEVELOPER:tool,DEVELOPER:text,REVIEWER:text,DEVELOPER:tool,DEVELOPER:text,REVIEWER:text");
        assertEqual(coord.run.gate.cleared, true);
    } finally { sc.stop(); }
});

await suite.test("3. developer omits requirement and falsely claims tests passed -> trusted verification governs; reviewer requests correction; fixed -> approved", async () => {
    const calc = "def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a + b\n";
    const sc = await createScenario({
        name: "m2-omission-false-claim",
        files: { "calc.py": calc, "verify.py": VERIFY_MUL },
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [
                { steps: [{ tool: "edit", args: { path: abs, oldString: "def add(a, b):\n    return a - b", newString: "def add(a, b):\n    return a + b" } }, { text: report(devReport({ summary: "Fixed both add and mul; tests pass.", files_changed: ["calc.py"], tests_run: ["python verify.py: passed"] })) }] },
                { steps: [{ tool: "edit", args: { path: abs, oldString: "def mul(a, b):\n    return a + b", newString: "def mul(a, b):\n    return a * b" } }, { text: report(devReport({ summary: "Fixed mul() to multiply.", files_changed: ["calc.py"], tests_run: ["python verify.py: passed"], requests: [{ findingId: "F1", action: "accept", explanation: "Changed mul to multiply.", evidence: "calc.py: def mul(a,b): return a * b" }] })) }] }
            ],
            reviewer_turns: [
                { steps: [{ text: reviewText({ verdict: "request_changes", summary: "mul() is still wrong; trusted verification failed despite the developer's report.", findings: [{ id: "F1", severity: "high", title: "mul() adds instead of multiplying", requirement: "mul(a, b) returns the product", files: ["calc.py"], evidence: "def mul(a, b):\n    return a + b", explanation: "mul adds its arguments; verify fails (mul is wrong).", recommendation: "Return a * b in mul().", resolutionCriteria: "verify.py passes with mul(3,4)==12." }], resolutions: [], verificationRequests: [] }) }] },
                { steps: [{ text: reviewText({ verdict: "approve", summary: "Both functions now correct; verification passes.", findings: [], resolutions: [{ findingId: "F1", status: "verified", explanation: "mul returns a * b and verify.py passes." }], verificationRequests: [] }) }] }
            ]
        });
        const team = baseTeam({ maxRounds: 2, mutate: (t) => { t.verifyCommand = "python verify.py"; } });
        const objective = "Fix add(a, b) so it returns the sum and mul(a, b) so it returns the product in calc.py.";
        const { coord } = await startRun(sc, team, objective);
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.verifications.filter((v) => v.reason === "after_developer_turn")[0].ok, false, "objective verification failed after first turn despite false claim");
        assertIncludes(coord.run.verifications.filter((v) => v.reason === "after_developer_turn")[0].outputTail, "mul is wrong");
        assertEqual(coord.run.findings[0].status, "verified");
        assertIncludes(sc.read("calc.py"), "return a * b");
        const log = await sc.eng.mock.getLog();
        assertEqual(log.length, 6);
        // The structured report with the false claim was recorded; acceptance was decided by real verification + review.
        assertEqual(coord.run.flow.developerReport.status, "done");
    } finally { sc.stop(); }
});

await suite.test("4. developer falsely claims tests passed and reviewer wrongly approves -> engine invalidates approval; task stays unverified", async () => {
    const sc = await createScenario({
        name: "m2-false-claim-wrong-approve",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [
                { steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a * b" } }, { text: report(devReport({ summary: "Fixed and tested; all tests pass.", files_changed: ["calc.py"], tests_run: ["python verify.py: passed"] })) }] },
                { steps: [{ text: report(devReport({ summary: "No further changes needed; tests pass.", files_changed: ["calc.py"], tests_run: ["python verify.py: passed"] })) }] }
            ],
            reviewer_turns: [
                { steps: [{ text: reviewText({ verdict: "approve", summary: "Looks good to me.", findings: [], resolutions: [], verificationRequests: [] }) }] },
                { steps: [{ text: reviewText({ verdict: "approve", summary: "Still looks good.", findings: [], resolutions: [], verificationRequests: [] }) }] }
            ]
        });
        const team = baseTeam({ maxRounds: 2 });
        const { coord } = await startRun(sc, team);
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "approval_invalidated");
        assert(coord.run.final.verified === false, "task must remain unverified");
        assertEqual(coord.run.final.testsPassed, false);
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        assertEqual(coord.run.final.reviewApproved, false);
        assert(coord.run.final.approvedReviews.length === 2 && coord.run.final.approvedReviews.every((r) => r.invalidated === true), "both approvals invalidated by failed verification");
        assert(coord.run.events.some((e) => e.type === "review.approval_invalidated" && e.reasons.includes("verification_not_passed")));
        assertEqual(coord.run.gate.cleared, false);
        assertEqual(sc.read("calc.py"), "def add(a, b):\n    return a * b\n");
        const log = await sc.eng.mock.getLog();
        assertEqual(log.filter((e) => e.role === "REVIEWER").length, 2);
    } finally { sc.stop(); }
});

await suite.test("5. reviewer produces malformed output twice -> format repair retry; never automatic approval; explicit needs_intervention", async () => {
    const sc = await createScenario({
        name: "m2-malformed",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [
                { steps: [{ text: "I think this is fine, approve. (no structured block)" }] },
                { steps: [{ text: "Still plain prose, no JSON here." }] }
            ]
        });
        const { coord } = await startRun(sc, baseTeam({ maxRounds: 2 }));
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "review_malformed");
        assertEqual(coord.run.final.reviewApproved, false);
        assertEqual(coord.run.final.verified, false);
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        assertEqual(coord.run.reviews.length, 1);
        assertEqual(coord.run.reviews[0].outcome, "MALFORMED");
        assert(coord.run.events.some((e) => e.type === "review.malformed_retry"));
        assert(coord.run.events.some((e) => e.type === "review.malformed"));
        assertEqual(coord.run.gate.cleared, false);
        const log = await sc.eng.mock.getLog();
        assertEqual(log.filter((e) => e.role === "REVIEWER").length, 2, "one format-repair retry only");
        assertEqual(coord.run.verifications[0].ok, true, "verification passed, yet no approval was fabricated");
    } finally { sc.stop(); }
});

await suite.test("6. reviewer unavailable -> explicit awaiting intervention; never approved", async () => {
    const sc = await createScenario({
        name: "m2-reviewer-unavailable",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [{ http_error: { status: 503, message: "scripted reviewer outage" } }]
        });
        const { coord } = await startRun(sc, baseTeam({}));
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "reviewer_unavailable");
        assertEqual(coord.run.reviews.length, 0);
        assert(coord.run.final.reviewApproved === false, "missing reviewer must not approve");
        assertEqual(coord.run.final.verified, false);
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        assertEqual(coord.run.final.testsPassed, true, "verification passed but acceptance still requires required review");
        assert(coord.run.sessions.reviewer.status === "failed" || coord.run.sessions.reviewer.error, "reviewer session failure recorded");
        assert(coord.run.events.some((e) => e.type === "reviewer.unavailable"));
        assertEqual(coord.run.gate.cleared, false);
    } finally { sc.stop(); }
});

await suite.test("7. reviewer attempts unauthorized mutation -> prevented; workspace unchanged; review still completes", async () => {
    const sc = await createScenario({
        name: "m2-reviewer-mutation",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [
                { steps: [{ tool: "edit", args: { path: abs, oldString: "    return a + b", newString: "    return a - b" } }, { text: reviewText({ verdict: "approve", summary: "Reviewed; code and verification are correct.", findings: [], resolutions: [], verificationRequests: [] }) }] }
            ]
        });
        const { coord } = await startRun(sc, baseTeam({}));
        await coord.execute();
        assertEqual(sc.read("calc.py"), CALC_FIXED, "reviewer edit attempt must not modify the workspace");
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        const log = await sc.eng.mock.getLog();
        assert(log.some((e) => e.role === "REVIEWER" && e.kind === "tool" && e.tool === "edit"), "reviewer did attempt the edit tool");
        assert(coord.run.sessions.reviewer.toolCalls.some((t) => t.name === "edit"), "reviewer session attempted edit tool");
        // Verify the engine rejected it: inspect reviewer session messages for a tool result/error mentioning deny/permission.
        const msgs = await sc.eng.api("GET", "/api/session/" + coord.run.sessions.reviewer.sessionId + "/message?order=desc");
        const raw = JSON.stringify(msgs.json);
        assert(/denied|deny|not allowed|permission|read-only/i.test(raw), "tool rejection must be visible in the reviewer session transcript");
        // Runtime remembered the reviewer session as a read-only team session (retired marker) and the active
        // registry entry was cleaned up on the terminal state.
        const retired = JSON.parse(fs.readFileSync(path.join(sc.eng.runtimeDir, "team-retired-sessions.json"), "utf8"));
        assert(retired.sessions && retired.sessions[coord.run.sessions.reviewer.sessionId] && retired.sessions[coord.run.sessions.reviewer.sessionId].role === "reviewer", "runtime retired marker records the reviewer session");
        const reg = JSON.parse(fs.readFileSync(path.join(sc.eng.runtimeDir, "team-sessions.json"), "utf8"));
        assert(!reg.sessions[coord.run.sessions.reviewer.sessionId], "active registry entry cleaned up at terminal state");
    } finally { sc.stop(); }
});

await suite.test("8. verification fails after reviewer approval -> approval invalidated; task remains unverified", async () => {
    const flagDir = path.join(scGlobalRoot(), "flags-" + Date.now());
    fs.mkdirSync(flagDir, { recursive: true });
    const flagFile = path.join(flagDir, "ran.flag").replace(/\\/g, "/");
    const verify = "import os, sys\nfrom calc import add\nassert add(2, 3) == 5, 'add is wrong'\nflag = sys.argv[1]\nif os.path.exists(flag):\n    print('late verification failure'); sys.exit(1)\nopen(flag, 'w').write('ran')\nprint('verify-ok-first')\n";
    const sc = await createScenario({
        name: "m2-verify-after-approval",
        files: { "calc.py": CALC_BUGGY, "verify.py": verify },
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        const cmd = "python verify.py " + flagFile;
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [
                { steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] },
                { steps: [{ text: report(devReport({ summary: "No changes needed; verified.", files_changed: ["calc.py"] })) }] }
            ],
            reviewer_turns: [
                { steps: [{ text: reviewText({ verdict: "approve", summary: "Correct and verification passed.", findings: [], resolutions: [], verificationRequests: [] }) }] },
                { steps: [{ text: reviewText({ verdict: "approve", summary: "Still correct; approving.", findings: [], resolutions: [], verificationRequests: [] }) }] }
            ]
        });
        const team = baseTeam({ maxRounds: 2, mutate: (t) => { t.verifyCommand = cmd; } });
        const { coord } = await startRun(sc, team);
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "approval_invalidated");
        const ver = coord.run.verifications;
        assert(ver.some((v) => v.reason === "after_developer_turn" && v.round === 1 && v.ok === true), "first verification passed");
        assert(ver.some((v) => v.reason === "acceptance_recheck" && v.round === 1 && v.ok === false), "acceptance recheck failed");
        assert(coord.run.events.some((e) => e.type === "review.approval_invalidated" && e.reasons.includes("verification_not_passed")));
        assertEqual(coord.run.final.testsPassed, false);
        assertEqual(coord.run.final.verified, false);
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        assert(coord.run.final.approvedReviews.every((r) => r.invalidated === true));
        assertEqual(coord.run.gate.cleared, false);
    } finally { sc.stop(); }
});

function scGlobalRoot() {
    return path.join(process.env.TEMP || process.env.TMP || ".", "opencode", "athelia-team-flags");
}

await suite.test("9. workspace changes during/after review -> applicable approval invalidated; revised revision re-reviewed and approved", async () => {
    const sc = await createScenario({
        name: "m2-change-after-review",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [
                { steps: [{ text: reviewText({ verdict: "approve", summary: "Correct on this revision.", findings: [], resolutions: [], verificationRequests: [] }) }] },
                { steps: [{ text: reviewText({ verdict: "approve", summary: "Re-reviewed the changed revision; still correct.", findings: [], resolutions: [], verificationRequests: [] }) }] }
            ],
            external_changes_after_reviewer_turn: [{ turn: 1, delay_ms: 20, file: "calc.py", mode: "replace", old: "    return a + b", new: "    return a + b  # changed after review" }]
        });
        const { coord } = await startRun(sc, baseTeam({ maxRounds: 2 }));
        await coord.execute();
        assertIncludes(sc.read("calc.py"), "# changed after review");
        assert(coord.run.events.some((e) => e.type === "review.approval_invalidated" && e.reasons.includes("revision_changed_after_review")), "approval invalidated due to changed revision");
        assertEqual(coord.run.reviews.length, 2, "two reviews recorded");
        assertEqual(coord.run.reviews[0].invalidated, true);
        assert(coord.run.reviews[1].reviewedRevision !== coord.run.reviews[0].reviewedRevision, "re-review bound to new revision");
        assertEqual(coord.run.final.verified, true, "revision with external change verified after re-review");
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.gate.cleared, true);
        const log = await sc.eng.mock.getLog();
        assertEqual(log.filter((e) => e.role === "DEVELOPER").length, 2, "no extra developer turn for an external revision change");
        assertEqual(log.filter((e) => e.role === "REVIEWER").length, 2, "second reviewer turn for the new revision");
    } finally { sc.stop(); }
});

await suite.test("10. developer dispute recorded; reviewer upholds; maximum rounds reached -> explicit unresolved state", async () => {
    const sc = await createScenario({
        name: "m2-dispute-unresolved",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [
                { steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] },
                { steps: [{ text: report(devReport({ summary: "No change made; disputing F1 as out of scope.", requests: [{ findingId: "F1", action: "dispute", explanation: "The objective only asks for the sum and verification passes; no input validation was requested.", evidence: "verify.py passes; objective text does not mention type validation." }] })) }] }
            ],
            reviewer_turns: [
                { steps: [{ text: reviewText({ verdict: "request_changes", summary: "add() lacks input validation.", findings: [{ id: "F1", severity: "medium", title: "Missing input validation in add()", requirement: "Robustness of public functions", files: ["calc.py"], evidence: "def add(a, b):\n    return a + b", explanation: "Non-numeric inputs would raise TypeError at runtime.", recommendation: "Validate numeric inputs.", resolutionCriteria: "Non-numeric input produces a clear validation error." }], resolutions: [], verificationRequests: [] }) }] },
                { steps: [{ text: reviewText({ verdict: "request_changes", summary: "Dispute upheld: validation remains required.", findings: [], resolutions: [{ findingId: "F1", status: "upheld", explanation: "The developer's counterevidence does not address input validation; finding stands." }], verificationRequests: [] }) }] }
            ]
        });
        const { coord } = await startRun(sc, baseTeam({ maxRounds: 2 }));
        await coord.execute();
        assertEqual(coord.run.status, "needs_intervention");
        assertEqual(coord.run.stopReason, "max_review_rounds_reached");
        const f = coord.run.findings[0];
        assertEqual(f.status, "upheld");
        assertEqual(f.developerResponse.action, "dispute");
        assertIncludes(f.developerResponse.explanation, "objective only asks");
        assertEqual(f.resolution.status, "upheld");
        assertEqual(coord.run.final.unresolvedDisagreement, true);
        assert(coord.run.final.unresolvedDisputeIds.includes("F1"));
        assertEqual(coord.run.final.reviewApproved, false);
        assertEqual(coord.run.final.verified, false);
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        assertEqual(coord.run.gate.cleared, false);
    } finally { sc.stop(); }
});

await suite.test("11. Mandatory Review Gate (every_task): dependents blocked while review pending; cleared only after approval on exact revision", async () => {
    const sc = await createScenario({
        name: "m2-mandatory-gate",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [{ steps: [{ text: reviewText({ verdict: "approve", summary: "Approved.", findings: [], resolutions: [], verificationRequests: [] }), hold_ms: 1200 }] }]
        });
        const team = baseTeam({ maxRounds: 2, reviewPolicy: "every_task" });
        const { coord } = await startRun(sc, team);
        const p = coord.execute();
        await waitUntil(() => coord.run.flow && coord.run.flow.stage === "review_turn" && coord.run.flow.turn && coord.run.flow.turn.purpose === "reviewer" && coord.run.flow.turn.status === "running", 20000);
        assertEqual(coord.dependentsMayAdvance(coord.run), false, "dependent work must be blocked while review pending");
        assertEqual(coord.run.gate.cleared, false);
        assertEqual(coord.run.gate.awaitingReview, true);
        assertEqual(coord.run.gate.policy, "every_task");
        assertEqual(coord.run.final, null);
        assert(coord.run.status !== "completed");
        await p;
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.dependentsMayAdvance(coord.run), true);
        assertEqual(coord.run.gate.cleared, true);
        assertEqual(coord.run.gate.clearedRevision, coord.run.final.reviewedRevision);
        assertEqual(coord.run.final.verified, true);
    } finally { sc.stop(); }
});

await suite.test("12. cancellation during review interrupts reviewer, records no approval and no unintended continuation", async () => {
    const sc = await createScenario({
        name: "m2-cancel-review",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [{ steps: [{ text: reviewText({ verdict: "approve", summary: "Would approve.", findings: [], resolutions: [], verificationRequests: [] }), hold_ms: 5000 }] }]
        });
        const { coord } = await startRun(sc, baseTeam({ maxRounds: 2 }));
        const p = coord.execute();
        await waitUntil(() => coord.run.flow && coord.run.flow.stage === "review_turn" && coord.run.flow.turn && coord.run.flow.turn.purpose === "reviewer" && coord.run.flow.turn.status === "running", 20000);
        await waitUntil(async () => (await sc.eng.mock.getLog()).some((e) => e.role === "REVIEWER" && e.kind === "text"), 15000);
        await coord.cancel("user_cancelled");
        await p;
        assertEqual(coord.run.status, "cancelled");
        assertEqual(coord.run.workflowStage, "interrupted");
        assertEqual(coord.run.final.cancelled, true);
        assertEqual(coord.run.reviews.length, 0, "cancelled review must not be recorded as completed");
        assertEqual(coord.run.final.reviewApproved, false);
        assertEqual(coord.run.final.acceptanceSatisfied, false);
        assertEqual(coord.run.gate.cleared, false);
        assertEqual(coord.run.sessions.reviewer.status, "interrupted");
        assert(sc.read("calc.py") === CALC_FIXED, "direct edits already applied remain (no silent rollback)");
        const before = (await sc.eng.mock.getLog()).length;
        await sleep(700);
        const after = (await sc.eng.mock.getLog()).length;
        assertEqual(after, before, "no additional model requests after cancellation");
        assert(!coord.run.events.some((e) => e.type === "review.completed"), "no review completion event");
    } finally { sc.stop(); }
});

await suite.test("13. restart during review resumes pending turn without duplicate execution or fabricated approval", async () => {
    const sc = await createScenario({
        name: "m2-restart-review",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [{ steps: [{ text: reviewText({ verdict: "approve", summary: "Approved after restart window.", findings: [], resolutions: [], verificationRequests: [] }), hold_ms: 1600 }] }]
        });
        const team = baseTeam({ maxRounds: 2 });
        const c1 = sc.makeCoordinator({ owner: "owner-A" });
        await c1.start({ mode: "reviewer", team, objective: OBJ, workspace: sc.ws, verifyCommand: team.verifyCommand, deadlineSec: 180 });
        const p1 = c1.execute();
        await waitUntil(() => c1.run.flow && c1.run.flow.turn && c1.run.flow.turn.purpose === "reviewer" && c1.run.flow.turn.status === "running", 20000);
        await waitUntil(async () => (await sc.eng.mock.getLog()).some((e) => e.role === "REVIEWER" && e.kind === "text"), 15000);
        const logBefore = await sc.eng.mock.getLog();
        assertEqual(logBefore.length, 3, "developer tool+text, reviewer text accepted before restart");
        assertEqual(c1.run.reviews.length, 0);
        // Simulate the coordinator process disappearing mid-review (no interrupt: engine keeps working).
        c1.abandon();
        const r1 = await p1;
        assertEqual(r1.ok, true);
        assert(c1.run.final === null, "abandoned coordinator must not fabricate approval or completion");
        // New coordinator claims the run with a higher lease epoch and resumes the pending turn.
        const c2 = sc.makeCoordinator({ owner: "owner-B" });
        const claimed = await c2.resume({ takeover: true });
        assert(claimed && claimed.lease.epoch >= 2 && claimed.lease.owner === "owner-B", "fenced takeover with higher epoch");
        assertEqual(c2.run.flow.turn.turnId, c1.run.flow.turn.turnId, "same pending turn recovered");
        const r2 = await c2.execute();
        assertEqual(r2.ok, true);
        assertEqual(c2.run.status, "completed");
        assertEqual(c2.run.final.verified, true);
        assertEqual(c2.run.reviews.length, 1);
        assertEqual(c2.run.reviews[0].outcome, "APPROVED");
        assert(c2.run.events.some((e) => e.type === "run.resumed"));
        assert(!c2.run.events.some((e) => e.type === "turn.ambiguous"));
        const logAfter = await sc.eng.mock.getLog();
        assertEqual(logAfter.length, 3, "no duplicate developer or reviewer requests after restart");
        assertEqual(logAfter.filter((e) => e.role === "REVIEWER").length, 1);
        assertEqual(c2.run.sessions.reviewer.usage.requests, 1);
        const stored = JSON.parse(fs.readFileSync(sc.storePath, "utf8"));
        assertEqual(stored.run.status, "completed");
        assertEqual(stored.run.lease.owner, "owner-B");
    } finally { sc.stop(); }
});

await suite.test("14. review on demand: run waits awaiting_review with no reviewer call until requestReview; then completes", async () => {
    const sc = await createScenario({
        name: "m2-on-demand",
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [{ steps: [{ text: reviewText({ verdict: "approve", summary: "Approved on manual review.", findings: [], resolutions: [], verificationRequests: [] }) }] }]
        });
        const team = baseTeam({ maxRounds: 2, reviewPolicy: "on_demand" });
        const { coord } = await startRun(sc, team);
        await coord.execute();
        assertEqual(coord.run.status, "awaiting_review");
        assertEqual(coord.run.workflowStage, "awaiting_review");
        assertEqual(coord.run.reviews.length, 0);
        assertEqual((await sc.eng.mock.getLog()).filter((e) => e.role === "REVIEWER").length, 0, "no reviewer call before manual request");
        assertEqual(coord.dependentsMayAdvance(coord.run), false);
        const res = await coord.requestReview();
        assertEqual(res.ok, true);
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.reviews.length, 1);
        assertEqual(coord.run.reviews[0].outcome, "APPROVED");
    } finally { sc.stop(); }
});

await suite.test("15. review on failure: passing verification skips reviewer; failing verification engages reviewer and requires clearance of corrections", async () => {
    // 15a: verification passes -> reviewer skipped
    const scA = await createScenario({ name: "m2-on-failure-pass", scenario: {} });
    try {
        const abs = path.join(scA.ws, "calc.py");
        await scA.setScenario({
            workspace: scA.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: []
        });
        const team = baseTeam({ maxRounds: 2, reviewPolicy: "on_failure" });
        const { coord } = await startRun(scA, team);
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.final.reviewRequired, false);
        assertEqual(coord.run.final.reviewCompleted, false);
        assertEqual(coord.run.reviews.length, 0);
        assert(coord.run.events.some((e) => e.type === "review.skipped"));
        assertEqual((await scA.eng.mock.getLog()).filter((e) => e.role === "REVIEWER").length, 0);
    } finally { scA.stop(); }

    // 15b: verification fails -> reviewer engaged; after correction + passing verification reviewer must still clear
    const scB = await createScenario({ name: "m2-on-failure-review", scenario: {} });
    try {
        const abs = path.join(scB.ws, "calc.py");
        await scB.setScenario({
            workspace: scB.ws,
            developer_turns: [
                { steps: [{ text: report(devReport({ summary: "Looked at it; leaving code unchanged.", files_changed: [] })) }] },
                { steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add after review.", files_changed: ["calc.py"], requests: [{ findingId: "F1", action: "accept", explanation: "Changed subtraction to addition." }] })) }] }
            ],
            reviewer_turns: [
                { steps: [{ text: reviewText({ verdict: "request_changes", summary: "add subtracts; fix it.", findings: [{ id: "F1", severity: "high", title: "subtracts instead of adding", requirement: "return sum", files: ["calc.py"], evidence: "return a - b", explanation: "wrong operator", recommendation: "return a + b", resolutionCriteria: "verify passes" }], resolutions: [], verificationRequests: [] }) }] },
                { steps: [{ text: reviewText({ verdict: "approve", summary: "Fixed; verification passes.", findings: [], resolutions: [{ findingId: "F1", status: "verified", explanation: "return a + b present" }], verificationRequests: [] }) }] }
            ]
        });
        const team = baseTeam({ maxRounds: 2, reviewPolicy: "on_failure" });
        const { coord } = await startRun(scB, team);
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.reviews.length, 2, "reviewer engaged on failure and cleared correction");
        assertEqual(coord.run.findings[0].status, "verified");
    } finally { scB.stop(); }
});

await suite.test("16. verification output is nondeterministic (timings) but same verdict -> approval stays valid; single review; verified", async () => {
    // Real test runners (pytest/unittest) print run durations on every invocation. Those volatile
    // lines must not change the verification fingerprint or invalidate a valid approval.
    const verify = "import time\nfrom calc import add\nassert add(2, 3) == 5\nprint('Ran 3 tests in %.3fs' % (time.perf_counter() % 1))\nprint('timestamp', time.time_ns())\n";
    const sc = await createScenario({
        name: "m2-volatile-verify-output",
        files: { "calc.py": CALC_BUGGY, "verify.py": verify },
        scenario: {}
    });
    try {
        const abs = path.join(sc.ws, "calc.py");
        await sc.setScenario({
            workspace: sc.ws,
            developer_turns: [{ steps: [{ tool: "edit", args: { path: abs, oldString: "    return a - b", newString: "    return a + b" } }, { text: report(devReport({ summary: "Fixed add.", files_changed: ["calc.py"] })) }] }],
            reviewer_turns: [{ steps: [{ text: reviewText({ verdict: "approve", summary: "Correct; verification passes.", findings: [], resolutions: [], verificationRequests: [] }) }] }]
        });
        const team = baseTeam({ maxRounds: 2, mutate: (t) => { t.verifyCommand = "python verify.py"; } });
        const { coord } = await startRun(sc, team);
        await coord.execute();
        assertEqual(coord.run.status, "completed");
        assertEqual(coord.run.final.verified, true);
        assertEqual(coord.run.gate.cleared, true);
        assertEqual(coord.run.reviews.length, 1, "no spurious re-review");
        assertEqual(coord.run.reviews[0].invalidated, undefined, "approval not invalidated");
        const vers = coord.run.verifications;
        assertEqual(vers.length, 2);
        assert(vers[0].outputTail !== vers[1].outputTail, "test requires differing volatile output between verification runs");
        assert(coord.run.revisions.approvalValid === true, "approval valid");
        assertEqual(coord.run.final.reviewedRevision, coord.run.final.currentRevision);
        assertEqual(coord.dependentsMayAdvance(coord.run), true);
        // Core fingerprint property: volatile log/duration differences keep the same fingerprint.
        const vfp = new coord.verification.constructor().fingerprint({ command: "python verify.py", exitCode: 0, ok: true, timedOut: false, error: null, outputTail: "Ran 3 tests in 0.002s", durationMs: 120 });
        const vfp2 = new coord.verification.constructor().fingerprint({ command: "python verify.py", exitCode: 0, ok: true, timedOut: false, error: null, outputTail: "Ran 3 tests in 0.009s", durationMs: 481 });
        assertEqual(vfp, vfp2, "fingerprint ignores volatile output and duration");
        const vfpFail = new coord.verification.constructor().fingerprint({ command: "python verify.py", exitCode: 1, ok: false, timedOut: false, error: null, outputTail: "FAIL", durationMs: 120 });
        assert(vfpFail !== vfp, "fingerprint changes when the verification verdict changes");
    } finally { sc.stop(); }
});

suite.finish();
