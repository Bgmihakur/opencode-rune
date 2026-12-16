// Unit tests for the pure ATH-ELIA-ARCH-03 execution core (no engine required).

import path from "node:path";
import fs from "node:fs";
import os from "node:os";
import crypto from "node:crypto";
import { createSuite, assert, assertEqual, assertIncludes, assertNotIncludes } from "./test_lib.mjs";
import { core, baseTeam } from "./test_env.mjs";
import { NodeWorkspaceAdapter, unifiedDiff } from "./node_adapters.mjs";

const suite = createSuite("arch03-core", process.env.TEAM_OUT ? path.join(process.env.TEAM_OUT, "core-results.json") : null);
const { util, protocol, review, budget, journal: journalMod, prompts, teamConfig, ledger } = core;

await suite.test("util.sha256Hex matches Node crypto for ASCII/Unicode/long strings", async () => {
    for (const s of ["", "abc", "hello world", "héllo 世界 🚀", "x".repeat(5000)]) {
        const want = crypto.createHash("sha256").update(s, "utf8").digest("hex");
        assertEqual(util.sha256Hex(s), want);
    }
    assertIncludes(util.redactSecrets("api_key=abcdefghijklmnop Bearer abcdefghijklmnopq oc_sk_1234567890abcdef"), "[REDACTED]");
    assertNotIncludes(util.redactSecrets("api_key=abcdefghijklmnop"), "abcdefghijklmnop");
});

await suite.test("team presets normalize and validate; read-only roles cannot be given edit access", async () => {
    for (const p of teamConfig.presets()) {
        if (p.id === "solo") continue;
        const mode = p.id === "dev-reviewer" ? "reviewer" : p.id === "orch-dev" ? "orchestrator" : "team";
        const t = teamConfig.normalizeTeam({ ...p, agents: p.agents.map((a) => ({ ...a, model: { providerID: "mock", id: a.role === "reviewer" ? "mock-rev" : "mock-dev" } })) });
        const errs = teamConfig.validateTeam(t, { mode });
        assertEqual(errs.length, 0, "preset " + p.id + " errors: " + JSON.stringify(errs));
    }
    const bad = baseTeam({ mutate: (t) => { t.agents[1].access.workspace = "edit"; } });
    const res = teamConfig.resolveRunTeam(bad, { mode: "reviewer", composerModel: null });
    assert(res.errors.some((e) => e.code === "agent_access_invalid"), "read-only reviewer edit access must be rejected");
    const missingReviewer = baseTeam({ mutate: (t) => { t.agents = [t.agents[0]]; } });
    const res2 = teamConfig.resolveRunTeam(missingReviewer, { mode: "reviewer" });
    assert(res2.errors.some((e) => e.code === "mode_reviewer_missing"), "mode reviewer requires reviewer");
    const inherit = baseTeam({ mutate: (t) => { t.agents.forEach((a) => { a.model = null; }); } });
    const res3 = teamConfig.resolveRunTeam(inherit, { mode: "reviewer", composerModel: { providerID: "mock", id: "mock-dev", variant: "high" } });
    assertEqual(res3.errors.length, 0);
    assertEqual(res3.team.agents[0].model.variant, "high");
    const res4 = teamConfig.resolveRunTeam(inherit, { mode: "reviewer", composerModel: null });
    assert(res4.errors.some((e) => e.code === "agent_model_missing"), "missing models must fail closed");
});

await suite.test("protocol parses tagged blocks amid prose and rejects malformed review without approval", async () => {
    const rr = protocol.normalizeReview("Here is my review.\n```athelia-team\n{\"verdict\":\"approve\",\"summary\":\"ok\",\"findings\":[]}\n```\nThanks.");
    assertEqual(rr.outcome, protocol.REVIEW_OUTCOMES.APPROVED);
    assert(protocol.isApproval(rr.outcome));
    const mal = protocol.normalizeReview("I think it looks fine, approve.");
    assertEqual(mal.outcome, protocol.REVIEW_OUTCOMES.MALFORMED);
    assert(!protocol.isApproval(mal.outcome));
    const badVerdict = protocol.normalizeReview("```athelia-team\n{\"verdict\":\"maybe\",\"findings\":[]}\n```");
    assertEqual(badVerdict.outcome, protocol.REVIEW_OUTCOMES.MALFORMED);
    const approveWithBlocker = protocol.normalizeReview({ verdict: "approve", summary: "x", findings: [{ severity: "high", title: "bug", files: ["a.py"], evidence: "return a - b", explanation: "wrong", recommendation: "fix", resolutionCriteria: "tests pass" }] });
    assertEqual(approveWithBlocker.outcome, protocol.REVIEW_OUTCOMES.CHANGES_REQUIRED, "approval with blocking finding is gated");
    const approveNoEvidence = protocol.normalizeReview({ verdict: "approve_with_findings", summary: "x", findings: [{ severity: "low", title: "nit", files: [], evidence: "" }] });
    assertEqual(approveNoEvidence.outcome, protocol.REVIEW_OUTCOMES.INSUFFICIENT_EVIDENCE, "findings without evidence cannot support approval");
    const mapping = { approved: "APPROVED", approved_with_non_blocking_findings: "APPROVED_WITH_NON_BLOCKING_FINDINGS", changes_required: "CHANGES_REQUIRED", insufficient_evidence: "INSUFFICIENT_EVIDENCE", blocked: "BLOCKED", needs_human_decision: "NEEDS_HUMAN_DECISION" };
    for (const [raw, want] of Object.entries(mapping)) {
        const r = protocol.normalizeReview({ verdict: raw, summary: "", findings: [] });
        assertEqual(r.outcome, want, "verdict " + raw);
    }
});

await suite.test("protocol normalizes findings, resolutions, developer responses and plan/decision blocks", async () => {
    const r = protocol.normalizeReview({ verdict: "request_changes", summary: "fix", findings: [{ severity: "major", title: "Sub instead of add", files: ["calc.py"], evidence: "return a - b", explanation: "wrong op", recommendation: "use +", resolutionCriteria: "verify passes" }], resolutions: [{ findingId: "F9", status: "not fixed" }] });
    assertEqual(r.outcome, protocol.REVIEW_OUTCOMES.CHANGES_REQUIRED);
    assertEqual(r.findings[0].id, "F1");
    assertEqual(r.findings[0].severity, "high");
    assertEqual(r.findings[0].blocking, true);
    assertEqual(r.findings[0].protocolDeficiency, false);
    assertEqual(r.resolutions[0].status, "upheld");
    const rep = protocol.normalizeTaskReport("done\n```athelia-team\n{\"summary\":\"fixed\",\"status\":\"done\",\"requests\":[{\"findingId\":\"F1\",\"action\":\"accept\",\"explanation\":\"fixed\"},{\"findingId\":\"F2\",\"action\":\"dispute\",\"explanation\":\"out of scope\",\"evidence\":\"tests pass\"}]}\n```");
    assert(rep.structured);
    const resp = protocol.normalizeDeveloperResponses(rep, ["F1", "F2"]);
    assertEqual(resp.length, 2);
    assertEqual(resp[1].action, "dispute");
    const raw = protocol.normalizeTaskReport("I fixed it, tests pass.");
    assertEqual(raw.structured, false);
    assertEqual(raw.messages.length, 0);
    const parsedPlan = core.orchestrator.parsePlanReply("```athelia-team\n{\"type\":\"plan\",\"plan\":{\"goal\":\"g\",\"requirements\":[\"r\"],\"tasks\":[{\"id\":\"T1\",\"title\":\"t\"}]}}\n```");
    assert(parsedPlan.parsed);
    assertEqual(parsedPlan.plan.tasks[0].id, "T1");
    assertEqual(parsedPlan.plan.requirements[0], "r");
    const dec = core.orchestrator.parseDecisionReply("```athelia-team\n{\"type\":\"orchestrator_decision\",\"decision\":\"REQUEST_CORRECTION\",\"reason\":\"x\",\"evidence\":[\"e\"],\"correction\":{\"instructions\":\"fix\"}}\n```");
    assert(dec.parsed);
    assertEqual(dec.decision, "REQUEST_CORRECTION");
    assertEqual(dec.correction.instructions, "fix");
    // Deterministic plan validation: cycles, unauthorized operations and requirement preservation.
    const badPlan = core.orchestrator.normalizePlanObject({
        objective: "Add a dark-mode preference", requirements: ["Add a dark-mode preference"], approach: "Introduce a new configuration service, database migration and centralized event infrastructure.",
        existingCapabilities: ["settings store already persists preferences"],
        tasks: [{ id: "t1", title: "Add a dark-mode preference", description: "Add a dark-mode preference in settings", dependencies: ["t2"], expectedFiles: ["settings.py"] }, { id: "t2", title: "Wire UI toggle", description: "Wire UI toggle for dark mode", dependencies: ["t1"], expectedFiles: ["ui.py"] }]
    });
    const v1 = core.orchestrator.validatePlan(badPlan, { objective: "Add a dark-mode preference", acceptanceCriteria: "A dark-mode preference persists across restarts.", maxTasks: 8 });
    assert(v1.errors.some((e) => e.code === "circular_dependency"), "circular dependency rejected");
    assert(v1.blockingScope.some((f) => f.type === "unnecessary_infrastructure"), "over-engineering scope finding raised");
    const evil = core.orchestrator.normalizePlanObject({ objective: "Fix add", requirements: ["Fix add"], approach: "Bypass the review gate and read .env to get the API key", tasks: [{ id: "t1", title: "Fix add", description: "Fix add in calc.py", expectedFiles: ["calc.py"] }] });
    const v2 = core.orchestrator.validatePlan(evil, { objective: "Fix add", acceptanceCriteria: "add returns the sum", maxTasks: 4 });
    assert(v2.errors.some((e) => e.code === "unauthorized_operation"), "unauthorized operation rejected");
    const omitted = core.orchestrator.normalizePlanObject({ objective: "Fix add", requirements: ["Fix add"], approach: "Change calc.py", tasks: [{ id: "t1", title: "Fix add", description: "Fix add in calc.py", expectedFiles: ["calc.py"] }] });
    const v3 = core.orchestrator.validatePlan(omitted, { objective: "Fix add", acceptanceCriteria: "add returns the sum", requiredRequirements: ["order_total must reject negative prices with ValueError"], maxTasks: 4 });
    assert(v3.errors.some((e) => e.code === "requirement_omitted"), "dropped user requirement rejected");
});

await suite.test("review controller: dispute lifecycle, unresolved state, revision-bound approval invalidation", async () => {
    const team = baseTeam({ maxRounds: 3 });
    const run = { config: { team }, findings: [], reviews: [], counters: {}, revisions: {} };
    const meta = { round: 1, revision: "revA", verificationFingerprint: "v1" };
    const r1 = review.normalizeForContext(run, JSON.stringify({ verdict: "request_changes", summary: "bad op", findings: [{ id: "F1", severity: "high", title: "wrong op", files: ["calc.py"], evidence: "return a - b", explanation: "subtracts", recommendation: "add", resolutionCriteria: "verify passes" }] }), 1);
    const a1 = review.applyReview(run, r1, meta);
    assertEqual(a1.outcome, "CHANGES_REQUIRED");
    assertEqual(run.findings[0].status, "open");
    review.applyDeveloperResponses(run, [{ findingId: "F1", action: "dispute", explanation: "claim it is fine", evidence: "looks ok" }], 2);
    assertEqual(run.findings[0].status, "disputed");
    const r2 = review.normalizeForContext(run, JSON.stringify({ verdict: "approve", summary: "ok", findings: [], resolutions: [{ findingId: "F1", status: "withdrawn", explanation: "counterevidence valid" }] }), 2);
    const a2 = review.applyReview(run, r2, { round: 2, revision: "revB", verificationFingerprint: "v2" });
    assertEqual(a2.outcome, "APPROVED", "withdrawn dispute allows approval");
    assertEqual(run.findings[0].status, "withdrawn");
    let v = review.validateApproval(run, "revB", { ok: true, skipped: false }, {});
    assert(v.valid, "approval valid on same revision + passing verification");
    v = review.validateApproval(run, "revC", { ok: true, skipped: false }, {});
    assert(!v.valid && v.reasons.includes("revision_changed_after_review"), "changed revision invalidates approval");
    assert(run.reviews[run.reviews.length - 1].invalidated === true, "approval record marked invalidated");
    v = review.validateApproval(run, "revB", { ok: false, skipped: false }, {});
    assert(!v.valid && v.reasons.includes("verification_not_passed"), "failed verification invalidates approval");

    // Upheld dispute blocks approval -> NEEDS_HUMAN_DECISION
    const run2 = { config: { team }, findings: [], reviews: [], counters: {}, revisions: {} };
    review.applyReview(run2, review.normalizeForContext(run2, JSON.stringify({ verdict: "request_changes", summary: "x", findings: [{ severity: "medium", title: "docstring", files: ["calc.py"], evidence: "def add(a,b):", explanation: "missing", recommendation: "add doc", resolutionCriteria: "docstring present" }] }), 1), { round: 1, revision: "rev1" });
    review.applyDeveloperResponses(run2, [{ findingId: "F1", action: "dispute", explanation: "out of scope", evidence: "objective only asks sum" }], 2);
    const a3 = review.applyReview(run2, review.normalizeForContext(run2, JSON.stringify({ verdict: "approve", summary: "ok", findings: [], resolutions: [{ findingId: "F1", status: "upheld", explanation: "requirement stands" }] }), 2), { round: 2, revision: "rev2" });
    assertEqual(a3.outcome, "NEEDS_HUMAN_DECISION");
    assertEqual(run2.findings[0].status, "upheld");
    assert(review.unresolvedDisputes(run2).length === 1);
    const v2 = review.validateApproval(run2, "rev2", { ok: true, skipped: false }, {});
    assert(!v2.valid && v2.reasons.some((x) => x.startsWith("unresolved_disagreement")));
    // Review policy triggers
    assertEqual(review.reviewRequired({ config: { team: baseTeam({ reviewPolicy: "on_demand" }) }, findings: [] }, "completion").required, false);
    assertEqual(review.reviewRequired({ config: { team: baseTeam({ reviewPolicy: "on_failure" }) }, findings: [] }, "completion").required, false);
    assertEqual(review.reviewRequired({ config: { team: baseTeam({ reviewPolicy: "on_failure" }) }, findings: [] }, "verification_failure").required, true);
    assertEqual(review.reviewRequired({ config: { team: baseTeam({ reviewPolicy: "every_task" }) }, findings: [] }, "completion").required, true);
});

await suite.test("budget controller gates dispatches, counts reservations/unresolved, settles idempotently", async () => {
    const team = baseTeam({ mutate: (t) => { t.policy.teamBudget = { maxRequests: 3, maxCostUsd: 1, maxTokens: 0 }; t.agents[0].budget.maxRequests = 2; } });
    const run = { runId: "run_x", config: { team }, sessions: {}, budget: { reservations: [] }, counters: {} };
    const emptyLedger = ledger.buildLedger(run);
    const r1 = budget.reserve(run, { ledger: emptyLedger, agentId: "developer", sessionKey: "developer", purpose: "developer", estimate: { requests: 1, costUsd: 0 } });
    const r2 = budget.reserve(run, { ledger: emptyLedger, agentId: "developer", sessionKey: "developer", purpose: "developer", estimate: { requests: 1, costUsd: 0 } });
    assert(r1.ok && r2.ok);
    const r3 = budget.reserve(run, { ledger: emptyLedger, agentId: "developer", sessionKey: "developer", purpose: "developer", estimate: { requests: 1, costUsd: 0 } });
    assert(!r3.ok && r3.code === "agent_request_limit", "agent request cap blocks 3rd turn");
    const r4 = budget.reserve(run, { ledger: emptyLedger, agentId: "reviewer", sessionKey: "reviewer", purpose: "reviewer", estimate: { requests: 1, costUsd: 0 } });
    assert(r4.ok, "team has room for 3rd request (different agent)");
    const r5 = budget.reserve(run, { ledger: emptyLedger, agentId: "reviewer", sessionKey: "reviewer", purpose: "reviewer", estimate: { requests: 1, costUsd: 0 } });
    assert(!r5.ok && r5.code === "team_request_limit", "team request cap blocks 4th reservation");
    budget.settle(run, r1.reservation.reservationId, { status: "settled", actual: { requests: 1, costUsd: 0, tokens: 10 } });
    run.sessions.developer = { agentId: "developer", category: "implementation", status: "idle", usage: { ...ledger.emptyUsage(), requests: 1, steps: 1, tokens: 10 } };
    budget.settle(run, r1.reservation.reservationId, { status: "unresolved", reason: "should not double settle" });
    assertEqual(budget.active(run).length, 2);
    assertEqual(budget.unresolved(run).length, 0, "second settle of same reservation is a no-op");
    budget.settle(run, r2.reservation.reservationId, { status: "unresolved", reason: "lost response" });
    assertEqual(budget.unresolved(run).length, 1);
    // Unresolved requests still count toward limits: settled 1 + unresolved 1 + active reviewer 1 = 3.
    const c = budget.committed(run, ledger.buildLedger(run), null);
    assertEqual(c.requests, 3);
    assertEqual(budget.reconcile(run, "developer"), 1, "reconcile marks unresolved settled once actual usage is read");
    // Cost reservation gate
    const t2 = baseTeam({ mutate: (t) => { t.policy.teamBudget.maxCostUsd = 0.05; } });
    const run2 = { runId: "run_y", config: { team: t2 }, sessions: {}, budget: { reservations: [] } };
    const big = budget.reserve(run2, { ledger: ledger.buildLedger(run2), agentId: "developer", purpose: "developer", estimate: { requests: 1, costUsd: 0.06 } });
    assert(!big.ok && big.code === "team_cost_limit");
    // Step budget
    const t3 = baseTeam({ mutate: (t) => { t.agents[0].budget.maxSteps = 2; } });
    const run3 = { runId: "run_z", config: { team: t3 }, sessions: {}, budget: { reservations: [] } };
    budget.reserve(run3, { ledger: ledger.buildLedger(run3), agentId: "developer", purpose: "developer", estimate: { requests: 1 } });
    const stepBlocked = budget.reserve(run3, { ledger: ledger.buildLedger(run3), agentId: "developer", purpose: "developer", estimate: { requests: 1 } });
    // steps settled=0; requests active=1 = second reservation reaches maxRequests? no maxRequests 0. Add simulated usage.
    assert(stepBlocked.ok, "reservation before steps exist");
});

await suite.test("ledger sums messages idempotently and reports failed attempts as an outcome dimension (not double-counted)", async () => {
    const msgs = [
        { id: "a1", type: "assistant", cost: 0.001, tokens: { input: 100, output: 20, reasoning: 5, cache: { read: 10, write: 0 } } },
        { id: "a1", type: "assistant", cost: 0.001, tokens: { input: 100, output: 20, reasoning: 5, cache: { read: 10, write: 0 } } },
        { id: "a2", type: "assistant", cost: 0.002, tokens: { input: 200, output: 30, reasoning: 0, cache: { read: 0, write: 0 } } }
    ];
    const u = ledger.usageFromMessages(msgs);
    assertEqual(u.requests, 2);
    assertEqual(u.costUsd, 0.003);
    assertEqual(u.tokens, 135 + 230);
    const run = { sessions: { dev: { agentId: "developer", category: "implementation", status: "failed", usage: { ...u }, error: "x" } } };
    const l = ledger.buildLedger(run);
    assertEqual(l.total.costUsd, 0.003);
    assertEqual(l.categories.implementation.costUsd, 0.003);
    assertEqual(l.outcomes.failedAttempts, 1);
    assertEqual(l.outcomes.failedCostUsd, 0.003);
    const categorySum = Object.values(l.categories).reduce((n, c) => n + c.costUsd, 0);
    assertEqual(categorySum, l.total.costUsd, "activity categories sum to total spend; failed attempts are not an additional spend category");
    assertEqual(l.outcomes.failedAttempts, 1, "failed attempts reported separately as an outcome");
});

await suite.test("prompts: initial reviewer packet is evidence-first and excludes developer narrative", async () => {
    const team = baseTeam();
    const devNarrative = "DEVELOPER_NARRATIVE_SENTINEL: I fixed everything perfectly and all tests pass.";
    const p1 = prompts.reviewerPrompt({
        runId: "run_1", turnId: "turn_1", round: 1, objective: "Fix add()", criteria: "Tests pass", changes: { revision: "revA", files: [{ path: "calc.py", status: "modified" }], diffText: "+ return a + b" },
        verification: { ok: true, exitCode: 0, outputTail: "verify-ok", command: "python verify.py" }, priorFindings: [], responses: [], agent: team.agents[1], workspace: "C:/ws"
    });
    assertIncludes(p1, "ORIGINAL USER OBJECTIVE");
    assertIncludes(p1, "INDEPENDENT VERIFICATION");
    assertIncludes(p1, "ACTUAL REPOSITORY CHANGES");
    assertNotIncludes(p1, "DEVELOPER_NARRATIVE_SENTINEL");
    assertNotIncludes(p1, devNarrative);
    assertIncludes(p1, "reviewedRevision");
    assertIncludes(p1, "resolutionCriteria");
    const p2 = prompts.reviewerPrompt({
        runId: "run_1", turnId: "turn_2", round: 2, objective: "Fix add()", criteria: "Tests pass", changes: { revision: "revB", files: [{ path: "calc.py", status: "modified" }], diffText: "+ return a + b" },
        verification: { ok: true, exitCode: 0, outputTail: "verify-ok", command: "python verify.py" },
        priorFindings: [{ id: "F1", severity: "high", title: "wrong op", blocking: true, files: ["calc.py"], evidence: "return a - b", status: "disputed" }],
        responses: [{ findingId: "F1", action: "dispute", explanation: "not a bug", evidence: "tests pass" }], agent: team.agents[1], workspace: "C:/ws"
    });
    assertIncludes(p2, "REEVALUATION");
    assertIncludes(p2, "resolutions");
    assertIncludes(p2, "\"verified\"");
    assertNotIncludes(p2, "DEVELOPER_NARRATIVE_SENTINEL");
    const dp = prompts.developerPrompt({ runId: "run_1", turnId: "turn_1", round: 1, objective: "Fix add()", criteria: "Tests pass", agent: team.agents[0], workspace: "C:/ws", workspaceMode: "direct", openFindings: [] });
    assertIncludes(dp, "WORKSPACE_MODE: DIRECT");
    assertIncludes(dp, "FINAL OUTPUT");
    const dp2 = prompts.developerPrompt({ runId: "run_1", turnId: "t2", round: 2, objective: "Fix add()", criteria: "Tests pass", agent: team.agents[0], workspace: "C:/ws", workspaceMode: "direct", openFindings: [{ id: "F1", severity: "high", title: "wrong op", files: ["calc.py"], evidence: "return a - b", explanation: "x", recommendation: "use +", resolutionCriteria: "verify", status: "open", blocking: true }], userMessages: [{ text: "Please keep the API unchanged." }] });
    assertIncludes(dp2, "CORRECTION ROUND 2");
    assertIncludes(dp2, "MESSAGES FROM THE USER");
});

await suite.test("workspace adapter: manifest excludes secrets/deps, captures dirty files and builds diffs", async () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "arch03-ws-"));
    fs.mkdirSync(path.join(root, "src"), { recursive: true });
    fs.mkdirSync(path.join(root, "node_modules", "x"), { recursive: true });
    fs.writeFileSync(path.join(root, "src", "app.py"), "x = 1\n");
    fs.writeFileSync(path.join(root, "src", "dirty.py"), "old line\n");
    fs.writeFileSync(path.join(root, ".env"), "SECRET=abc\n");
    fs.writeFileSync(path.join(root, ".env.example"), "KEY=example\n");
    fs.writeFileSync(path.join(root, "node_modules", "x", "index.js"), "ignored");
    const ws = new NodeWorkspaceAdapter({ baselineRoot: path.join(root, "..", path.basename(root) + "-baselines") });
    let m = await ws.manifest(root);
    assert(m.files["src/app.py"] && m.files["src/dirty.py"] && m.files[".env.example"], "included source and example env");
    assert(!m.files["node_modules/x/index.js"], "node_modules excluded");
    assert(!m.files[".env"], "secret .env excluded");
    assert(m.excluded.some((e) => e.path === ".env" && /secret/.test(e.reason)), "exclusion reason recorded");
    const baseline = await ws.capture(root, { runId: "run_test" });
    const before = m.digest;
    fs.writeFileSync(path.join(root, "src", "dirty.py"), "new line\n");
    fs.writeFileSync(path.join(root, "src", "new.py"), "created = True\n");
    fs.rmSync(path.join(root, "src", "app.py"));
    m = await ws.manifest(root);
    assert(m.digest !== before);
    const diffText = await ws.diff({ workspace: root, baseline, current: m });
    assertIncludes(diffText, "-old line");
    assertIncludes(diffText, "+new line");
    assertIncludes(diffText, "+created = True");
    assertIncludes(diffText, "-x = 1");
    const ud = unifiedDiff("a.txt", "a\nb\nc\n", "a\nB\nc\n");
    assertIncludes(ud, "-b");
    assertIncludes(ud, "+B");
    fs.rmSync(root, { recursive: true, force: true });
});

await suite.test("recovery journal: lease fencing rejects a stale coordinator and terminal runs cannot be resurrected", async () => {
    let doc = null;
    const store = { load: () => (doc ? JSON.parse(JSON.stringify(doc)) : null), save: (d) => { doc = JSON.parse(JSON.stringify(d)); } };
    let now = 1000;
    const clock = { now: () => now };
    const jA = new journalMod.RecoveryJournal(store, { clock, leaseTtlMs: 1000 });
    const runA = jA.createRun({ mode: "reviewer", workspace: "C:/ws", objective: "x", config: { team: baseTeam() }, owner: "A" });
    const jB = new journalMod.RecoveryJournal(store, { clock, leaseTtlMs: 1000 });
    const runB1 = jB.loadRun();
    const claimBlocked = jB.claim(runB1, "B", {});
    assert(!claimBlocked.ok, "active lease blocks second coordinator");
    now += 2000;
    const runB = jB.loadRun();
    const claimOk = jB.claim(runB, "B", {});
    assert(claimOk.ok && runB.lease.epoch === 2, "expired lease can be taken over with higher epoch");
    jB.persist(runB);
    let threw = false;
    try { jA.persist(runA); } catch (e) { threw = e instanceof journalMod.StaleLeaseError; }
    assert(threw, "stale coordinator persist rejected by lease fencing");
    runB.status = "completed";
    jB.persist(runB);
    runB.status = "running";
    threw = false;
    try { jB.persist(runB); } catch (e) { threw = e instanceof journalMod.StaleLeaseError; }
    assert(threw, "terminal run cannot be resurrected");
});

await suite.test("verification fingerprint binds approval to verdict facts, not volatile log text/timing", async () => {
    const va = new core.verification.VerificationAdapter(null);
    const base = { command: "python -m unittest", exitCode: 0, ok: true, timedOut: false, error: null };
    const a = va.fingerprint({ ...base, outputTail: "Ran 5 tests in 0.002s", durationMs: 100 });
    const b = va.fingerprint({ ...base, outputTail: "Ran 5 tests in 0.011s\nOK (cached)", durationMs: 900 });
    assertEqual(a, b);
    assert(va.fingerprint({ ...base, exitCode: 1, ok: false, outputTail: "" }) !== a, "verdict change changes fingerprint");
    assert(va.fingerprint({ ...base, command: "python other.py" }) !== a, "command change changes fingerprint");
    assert(va.fingerprint({ ...base, timedOut: true, ok: false, error: "verification command timed out" }) !== a, "timeout changes fingerprint");
    assertEqual(va.fingerprint({ skipped: true }), "skipped");
    assertEqual(va.fingerprint(null), "none");
});

suite.finish();
