// Execution Coordinator: deterministic state machine for ATH-ELIA-ARCH-03.
// Milestone 2 implements the shared execution core and Mode 2 (Developer + Reviewer) with the
// Mandatory Review Gate. Modes 3/4 attach in later milestones through the same turn/ledger/journal
// primitives. Pure relative to injected adapters: no Rune or Node built-ins.

const { clone, clip, makeId, isoTime, jsonHash } = require("./util");
const { resolveRunTeam, isBlockingSeverity } = require("./team-config");
const { OpenCodeClient, AgentSessionAdapter, rolePermissionRules, SessionError } = require("./session-adapter");
const { VerificationAdapter } = require("./verification-adapter");
const budget = require("./budget-controller");
const ledgerLib = require("./ledger");
const { StaleLeaseError, TERMINAL } = require("./recovery-journal");
const reviewCtl = require("./review-controller");
const protocol = require("./protocol");
const prompts = require("./prompts");

const MODES_IMPLEMENTED = new Set(["reviewer"]);

function errorInfo(err) {
    if (!err) return { message: "unknown error" };
    if (typeof err === "string") return { message: err };
    return { message: String(err.message || err), type: err.type || null, status: err.status || null, code: err.code || null };
}

function classifyTurnError(err) {
    const e = errorInfo(err);
    const msg = (e.message || "").toLowerCase();
    const status = Number(e.status || 0);
    if (status === 401 || status === 403 || msg.includes("unauthorized") || msg.includes("api key") || msg.includes("auth")) return { code: "provider_auth", unavailable: true, message: e.message };
    if (status === 429 || msg.includes("rate limit") || msg.includes("usage limit") || msg.includes("quota")) return { code: "provider_rate_limit", unavailable: true, message: e.message };
    if (status === 404 || msg.includes("model unavailable") || msg.includes("model not found") || msg.includes("not found")) return { code: "provider_unavailable", unavailable: true, message: e.message };
    if (status >= 500 || msg.includes("unavailable") || msg.includes("overloaded") || msg.includes("timeout") || msg.includes("econn") || msg.includes("fetch failed")) return { code: "provider_unavailable", unavailable: true, message: e.message };
    if (msg.includes("budget") || msg.includes("usage limit")) return { code: "budget_blocked", unavailable: false, message: e.message };
    return { code: "provider_error", unavailable: true, message: e.message };
}

class TeamCoordinator {
    constructor(env) {
        if (!env) throw new Error("TeamCoordinator requires an env");
        this.client = env.client instanceof OpenCodeClient ? env.client : new OpenCodeClient(env.request || env.client);
        this.sessions = env.sessions || new AgentSessionAdapter(this.client);
        this.workspace = env.workspace;
        this.verification = env.verification || new VerificationAdapter(env.platform);
        this.journal = env.journal;
        this.clock = env.clock || { now: () => Date.now(), sleep: (ms) => new Promise((resolve) => setTimeout(resolve, ms)) };
        this.owner = env.owner || makeId("coord");
        this.graceMs = Number(env.graceMs) || 8000;
        this.turnTimeoutMs = Number(env.turnTimeoutMs) || 180000;
        this.pollMs = Number(env.pollMs) || 250;
        this.maxPollMs = Number(env.maxPollMs) || 1000;
        this.reviewerProvider = env.reviewerProvider || null;
        this.onStateChange = typeof env.onStateChange === "function" ? env.onStateChange : () => {};
        this.logger = typeof env.logger === "function" ? env.logger : null;
        this.run = null;
        this.loopPromise = null;
        this.running = false;
        this.abandoned = false;
        this.cancelRequested = false;
        this.pauseRequested = false;
        this.activeTurnId = null;
        this.wakeSleepers = [];
    }

    now() {
        return this.clock.now();
    }

    async sleep(ms) {
        if (this.abandoned) return;
        const time = Math.max(1, Math.min(Number(ms) || 100, this.maxPollMs));
        await this.clock.sleep(time);
    }

    log(...args) {
        if (this.logger) this.logger(...args);
    }

    persist(run) {
        const r = run || this.run;
        if (!r) return;
        r.updatedAt = this.now();
        r.ledger = ledgerLib.buildLedger(r);
        this.journal.persist(r);
        try {
            this.onStateChange(r);
        } catch (err) {
            this.log("onStateChange failed", err);
        }
    }

    event(run, type, data) {
        return this.journal.event(run, type, data || {});
    }

    refreshLedger(run) {
        run.ledger = ledgerLib.buildLedger(run);
        return run.ledger;
    }

    // ------------------------------------------------------------------ start / stop / pause
    async start(opts) {
        const mode = opts.mode || "reviewer";
        if (!MODES_IMPLEMENTED.has(mode)) {
            throw new Error("Execution mode \"" + mode + "\" is not available in this build milestone. Implemented modes: Solo (existing Athelia) and Developer + Reviewer.");
        }
        const objective = String(opts.objective || "").trim();
        if (!objective) throw new Error("Objective is required.");
        const workspace = String(opts.workspace || "").trim();
        if (!workspace) throw new Error("Workspace folder is required.");
        if (opts.rawTeam) opts.team = opts.rawTeam;
        if (!opts.team) throw new Error("Team configuration is required.");
        const rawTeam = clone(opts.team);
        rawTeam.verifyCommand = String(opts.verifyCommand != null ? opts.verifyCommand : rawTeam.verifyCommand || "").trim();
        rawTeam.acceptanceCriteria = String(opts.acceptanceCriteria != null ? opts.acceptanceCriteria : rawTeam.acceptanceCriteria || "").trim();
        const resolved = resolveRunTeam(rawTeam, { mode, composerModel: opts.composerModel });
        if (resolved.errors.length) {
            const e = new Error(resolved.errors.map((x) => x.message).join(" "));
            e.code = "config_invalid";
            e.errors = resolved.errors;
            throw e;
        }
        const team = resolved.team;
        if (team.policy.requireVerification && !team.verifyCommand) {
            const e = new Error("Verification is required by the review policy but no verification command is configured. Add a test/check command or disable \"Require verification\".");
            e.code = "verification_command_missing";
            throw e;
        }
        const sec = Number(opts.deadlineSec);
        const deadlineAt = Number.isFinite(sec) && sec > 0 ? this.now() + Math.round(sec * 1000) : 0;
        const run = this.journal.createRun({
            mode,
            workspace,
            workspaceMode: "direct",
            objective,
            config: { mode, team, composerModel: opts.composerModel || null, verifyCommand: team.verifyCommand, acceptanceCriteria: prompts.acceptanceCriteria({ team }) },
            disclosure: "Developer + Reviewer edits files directly in your workspace. The reviewer is read-only. Changes are not sandboxed.",
            deadlineAt,
            owner: this.owner
        });
        run.verifications = [];
        run.flow = {
            stage: "init",
            round: 1,
            reviewRound: 0,
            turn: null,
            pendingIssues: [],
            verifyFollowupDone: false,
            formatRepairTried: false,
            approvalInvalidations: 0,
            reviewRequested: false,
            implementation: { completed: false, round: null, status: null },
            baseline: null
        };
        this.run = run;
        this.cancelRequested = false;
        this.pauseRequested = false;
        this.abandoned = false;
        this.event(run, "run.started", { objective: clip(objective, 400), team: team.name, mode, workspaceMode: "direct", deadlineAt });
        this.persist(run);
        return run;
    }

    resumeRun(run) {
        this.run = run;
        this.abandoned = false;
    }

    async resume(opts) {
        const options = opts || {};
        const doc = this.journal.load();
        const run = doc.run;
        if (!run) return null;
        if (TERMINAL.has(run.status)) return run;
        const claim = this.journal.claim(run, this.owner, { takeover: Boolean(options.takeover) });
        if (!claim.ok) {
            const e = new Error("Run " + run.runId + " is owned by another active coordinator until " + isoTime(claim.expiresAt) + ".");
            e.code = "lease_held";
            throw e;
        }
        if (run.status === "paused") run.status = "running";
        this.run = run;
        this.cancelRequested = false;
        this.pauseRequested = false;
        this.abandoned = false;
        this.event(run, "run.resumed", { owner: this.owner, epoch: run.lease.epoch, flowStage: run.flow && run.flow.stage, hadOpenTurn: Boolean(run.flow && run.flow.turn) });
        if (run.flow && run.flow.round > 1) {
            // A resumed correction turn continues from the prior developer response.
        }
        this.persist(run);
        return run;
    }

    abandon() {
        this.abandoned = true;
        this.running = false;
    }

    async cancel(reason) {
        let run = this.run;
        if (!run) run = this.journal.load().run;
        if (!run) return null;
        if (TERMINAL.has(run.status)) return run;
        this.cancelRequested = true;
        if (!run.flow) run.flow = {};
        run.stopReason = reason || "cancelled_by_user";
        run.cancelRequestedAt = this.now();
        await this.interruptActive(run, "cancelled");
        if (!this.running) {
            this.finalizeCancelled(run, run.stopReason);
        } else {
            // The active loop observes cancelRequested; if a turn is held in a long poll, the
            // interrupt makes the engine go idle quickly. Persist the request immediately.
            try { this.persist(run); } catch (err) { if (!(err instanceof StaleLeaseError)) throw err; }
        }
        return run;
    }

    async pause() {
        let run = this.run;
        if (!run) run = this.journal.load().run;
        if (!run || TERMINAL.has(run.status)) return run;
        this.pauseRequested = true;
        await this.interruptActive(run, "paused");
        if (!this.running) {
            run.status = "paused";
            this.event(run, "run.paused", { reason: "user" });
            this.persist(run);
        }
        return run;
    }

    async interruptActive(run, reason) {
        const keys = Object.keys(run.sessions || {});
        const active = keys.filter((k) => {
            const s = run.sessions[k];
            return s && (s.status === "running" || (s.turn && ["dispatching", "running"].includes(s.turn.status)));
        });
        for (const k of active) {
            const s = run.sessions[k];
            if (!s || !s.sessionId) continue;
            try {
                await this.sessions.interrupt(s.sessionId);
                this.event(run, "session.interrupt_requested", { sessionKey: k, sessionId: s.sessionId, reason });
            } catch (err) {
                this.event(run, "session.interrupt_failed", { sessionKey: k, error: errorInfo(err).message });
            }
        }
    }

    // ------------------------------------------------------------------ main loop
    runLoop() {
        if (this.loopPromise) return this.loopPromise;
        this.loopPromise = this._runLoop().catch((err) => {
            return { error: errorInfo(err) };
        }).finally(() => {
            this.loopPromise = null;
        });
        return this.loopPromise;
    }

    async execute() {
        return this.runLoop();
    }

    async _runLoop() {
        if (!this.run) {
            const loaded = this.journal.load().run;
            if (!loaded) throw new Error("No run to execute.");
            this.run = loaded;
        }
        if (!this.run.flow) throw new Error("This run was created before the flow state existed; it cannot be resumed.");
        if (!MODES_IMPLEMENTED.has(this.run.mode)) throw new Error("Mode not implemented in this milestone: " + this.run.mode);
        this.running = true;
        try {
            await this.runReviewerFlow(this.run);
        } catch (err) {
            if (err instanceof StaleLeaseError) {
                this.abandoned = true;
                return { ok: false, code: "stale_lease", message: errorInfo(err).message };
            }
            const run = this.run;
            if (run && !TERMINAL.has(run.status)) {
                run.error = errorInfo(err).message;
                run.stopReason = run.stopReason || "coordinator_error";
                this.event(run, "run.error", { error: run.error });
                try {
                    this.finalizeTerminal(run, "needs_intervention", { stopReason: "coordinator_error" });
                } catch (e2) {
                    if (!(e2 instanceof StaleLeaseError)) throw e2;
                }
            }
            return { ok: false, code: "coordinator_error", message: errorInfo(err).message };
        } finally {
            this.running = false;
        }
        return { ok: true, status: this.run.status, runId: this.run.runId };
    }

    checkAbandoned() {
        if (this.abandoned) return { abandoned: true };
        return null;
    }

    // ------------------------------------------------------------------ Mode 2: Developer + Reviewer
    async runReviewerFlow(run) {
        const flow = run.flow;
        if (flow.stage === "init") await this.initReviewerRun(run);
        // A turn persisted as dispatching/running before a restart is reconciled, never resent.
        if (flow.turn && (flow.turn.status === "dispatching" || flow.turn.status === "running")) {
            const result = await this.waitForTurn(run, flow.turn, { resumed: true });
            if (result.code === "abandoned") return;
            const handled = await this.handleTurnResult(run, flow.turn, result);
            if (handled && handled.stop) return;
        }
        while (!TERMINAL.has(run.status)) {
            if (this.abandoned) return;
            if (this.cancelRequested) { this.finalizeCancelled(run, run.stopReason || "cancelled_by_user"); return; }
            if (this.pauseRequested) { this.finalizePaused(run); return; }
            if (flow.stage === "init") { await this.initReviewerRun(run); continue; }
            if (flow.stage === "developer") {
                const r = await this.dispatchDeveloperTurn(run);
                if (r && r.stop) return;
                continue;
            }
            if (flow.stage === "review_gate") {
                const r = await this.reviewGate(run);
                if (r && r.stop) return;
                continue;
            }
            if (flow.stage === "review_turn") {
                const r = await this.dispatchReviewTurn(run);
                if (r && r.stop) return;
                continue;
            }
            if (flow.stage === "after_review") {
                const r = await this.afterReview(run);
                if (r && r.stop) return;
                continue;
            }
            if (flow.stage === "finalize") {
                this.finalizeAccepted(run);
                return;
            }
            throw new Error("Unknown flow stage: " + flow.stage);
        }
    }

    async initReviewerRun(run) {
        const flow = run.flow;
        run.status = "running";
        run.workflowStage = "planned";
        this.event(run, "run.init", { disclosure: run.disclosure });
        // Baseline manifest/copy before any agent acts.
        try {
            const baseline = await this.workspace.capture(run.workspace, { runId: run.runId, runDir: this.journal.runDir ? this.journal.runDir(run.runId) : null });
            run.baseline = { digest: baseline.digest, files: baseline.files, dir: baseline.dir || null, capturedAt: this.now(), excluded: baseline.excluded || [] };
            flow.baseline = run.baseline;
            run.revisions.workspace = baseline.digest;
        } catch (err) {
            run.error = "Could not read workspace baseline: " + errorInfo(err).message;
            this.event(run, "workspace.baseline_failed", { error: run.error });
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "baseline_failed" });
            return;
        }
        this.event(run, "workspace.baseline", { digest: run.baseline.digest, fileCount: Object.keys(run.baseline.files || {}).length });
        const team = run.config.team;
        // Developer session.
        try {
            await this.ensureSession(run, { key: "developer", agentId: this.agentByRole(run, "developer").id, purpose: "developer", category: "implementation" });
        } catch (err) {
            run.error = "Could not create developer session: " + errorInfo(err).message;
            this.event(run, "developer.unavailable", { error: run.error });
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "developer_unavailable" });
            return;
        }
        // Reviewer session (created upfront; making a session performs no model call).
        try {
            await this.ensureSession(run, { key: "reviewer", agentId: this.agentByRole(run, "reviewer").id, purpose: "reviewer", category: "review" });
        } catch (err) {
            run.error = "Could not create reviewer session: " + errorInfo(err).message;
            this.event(run, "reviewer.unavailable", { error: run.error });
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "reviewer_unavailable" });
            return;
        }
        run.gate = { policy: team.policy.reviewPolicy, barrier: team.policy.reviewBarrier, cleared: false, awaitingReview: false, lastReviewId: null, reason: "implementation_not_reviewed", clearedAt: null, clearedRevision: null };
        flow.stage = "developer";
        flow.round = 1;
        this.persist(run);
    }

    // Mandatory Review Gate: dependent work may advance only when cleared is true.
    dependentsMayAdvance(run) {
        const r = run || this.run;
        return Boolean(r && r.gate && r.gate.cleared === true);
    }

    setGate(run, patch) {
        if (!run.gate) run.gate = { policy: run.config.team.policy.reviewPolicy, barrier: run.config.team.policy.reviewBarrier, cleared: false, awaitingReview: false, lastReviewId: null, reason: "", clearedAt: null, clearedRevision: null };
        Object.assign(run.gate, patch);
    }

    agentByRole(run, role) {
        const a = run.config.team.agents.find((x) => x.role === role);
        if (!a) throw new Error("Team has no agent with role " + role);
        return a;
    }

    agentById(run, id) {
        return run.config.team.agents.find((x) => x.id === id) || null;
    }

    async ensureSession(run, spec) {
        if (run.sessions[spec.key]) return run.sessions[spec.key];
        const agent = spec.agentId ? this.agentById(run, spec.agentId) : this.agentByRole(run, spec.role);
        if (!agent) throw new Error("Agent not found: " + spec.agentId);
        const directory = spec.directory || run.workspace;
        const title = "[Athelia Team] " + run.config.team.name + " · " + agent.name + " · " + spec.purpose + " · " + run.runId.slice(-6);
        let s;
        try {
            s = await this.sessions.createAgentSession({
                title,
                agentConfig: agent,
                engineAgent: undefined,
                model: agent.model,
                directory,
                permissions: rolePermissionRules(agent),
                metadata: { atheliaTeam: { runId: run.runId, agentId: agent.id, role: agent.role, purpose: spec.purpose, category: spec.category || "implementation", workspaceMode: run.workspaceMode || "direct" } }
            });
        } catch (err) {
            if (err instanceof SessionError) throw err;
            throw new SessionError(errorInfo(err).message, "create_failed", Number(err && err.status) || 0);
        }
        const now = this.now();
        run.sessions[spec.key] = {
            sessionKey: spec.key,
            sessionId: s.id,
            agentId: agent.id,
            agentName: agent.name,
            role: agent.role,
            purpose: spec.purpose,
            category: spec.category || "implementation",
            directory,
            model: clone(agent.model),
            engineAgent: agent.access.workspace === "edit" ? "build" : "plan",
            readOnly: agent.access.workspace !== "edit",
            status: "idle",
            usage: ledgerLib.emptyUsage(),
            lastAssistantText: "",
            toolCalls: [],
            error: null,
            turn: null,
            createdAt: now,
            updatedAt: now,
            title
        };
        this.event(run, "session.created", { sessionKey: spec.key, sessionId: s.id, agentId: agent.id, role: agent.role, purpose: spec.purpose, model: agent.model });
        this.persist(run);
        return run.sessions[spec.key];
    }

    // ------------------------------------------------------------------ turn lifecycle
    turnId(run, purpose) {
        run.counters = run.counters || {};
        run.counters.turn = (Number(run.counters.turn) || 0) + 1;
        return "turn_" + String(run.counters.turn).padStart(4, "0");
    }

    async dispatchDeveloperTurn(run) {
        const flow = run.flow;
        const team = run.config.team;
        const agent = this.agentByRole(run, "developer");
        const sess = await this.ensureSession(run, { key: "developer", agentId: agent.id, purpose: "developer", category: "implementation" });
        const round = flow.round;
        const openFindings = round === 1 ? [] : (run.findings || []).filter((f) => ["open", "disputed", "upheld", "unresolved"].includes(f.status) || (f.developerResponse && f.developerResponse.round === round - 1) || f.lastSeenRound === round - 1);
        const lastReview = run.reviews.length ? run.reviews[run.reviews.length - 1] : null;
        const pendingUser = this.takeUserMessages(run, "developer");
        const text = prompts.developerPrompt({
            runId: run.runId,
            turnId: "pending",
            round,
            objective: run.objective,
            criteria: run.config.acceptanceCriteria || prompts.acceptanceCriteria({ team }),
            agent,
            workspace: run.workspace,
            workspaceMode: run.workspaceMode,
            openFindings,
            reviewSummary: lastReview ? lastReview.summary || lastReview.outcome : "",
            reviewNotes: lastReview && lastReview.gateNotes && lastReview.gateNotes.length ? lastReview.gateNotes.join(" ") : "",
            issues: (flow.pendingIssues || []).slice()
        });
        const turn = await this.beginTurn(run, { sessionKey: "developer", session: sess, purpose: "developer", round, stage: "developer", promptBuilder: (tid) => prompts.developerPrompt({
            runId: run.runId, turnId: tid, round, objective: run.objective, criteria: run.config.acceptanceCriteria || prompts.acceptanceCriteria({ team }), agent, workspace: run.workspace,
            workspaceMode: run.workspaceMode, openFindings, reviewSummary: lastReview ? lastReview.summary || lastReview.outcome : "", reviewNotes: lastReview && lastReview.gateNotes ? lastReview.gateNotes.join(" ") : "",
            issues: flow.pendingIssues || [], userMessages: pendingUser
        }) });
        if (!turn.ok) return this.handleTurnNotDispatched(run, turn);
        flow.turn = turn.turn;
        flow.stage = "developer_turn";
        this.persist(run);
        const result = await this.waitForTurn(run, turn.turn, { resumed: false });
        if (result.code === "abandoned") return { stop: true };
        return this.handleTurnResult(run, turn.turn, result);
    }

    takeUserMessages(run, targetRole) {
        const queued = (run.userMessages || []).filter((m) => m.status === "queued" && (m.target === "team" || m.target === targetRole || m.target === "developer" && targetRole === "developer"));
        for (const m of queued) { m.status = "delivered"; m.deliveredAt = this.now(); }
        return queued;
    }

    async beginTurn(run, spec) {
        const sess = spec.session;
        const agent = this.agentById(run, sess.agentId);
        // Check cancellation/pause/deadline before doing anything.
        if (this.cancelRequested) return { ok: false, code: "cancelled" };
        if (this.pauseRequested) return { ok: false, code: "paused" };
        const now = this.now();
        if (run.deadlineAt && now >= run.deadlineAt) return { ok: false, code: "deadline_exceeded", message: "Run time budget exhausted." };
        // Snapshot existing message ids + refresh session usage before dispatch.
        let rawBefore = [];
        try {
            rawBefore = await this.client.messages(sess.sessionId);
        } catch (err) {
            return { ok: false, code: "messages_failed", message: errorInfo(err).message };
        }
        sess.usage = ledgerLib.usageFromMessages(rawBefore);
        sess.updatedAt = now;
        this.refreshLedger(run);
        const reservation = budget.reserve(run, { ledger: run.ledger, agentId: agent.id, sessionKey: sess.sessionKey, purpose: spec.purpose, estimate: { requests: 1, costUsd: 0, tokens: 0 }, nowMs: now });
        if (!reservation.ok) {
            this.event(run, "budget.dispatch_blocked", { code: reservation.code, message: reservation.message, agentId: agent.id, purpose: spec.purpose });
            this.persist(run);
            return { ok: false, code: reservation.code || "budget_blocked", message: reservation.message || "Budget limit reached" };
        }
        const tid = this.turnId(run, spec.purpose);
        const beforeIds = AgentSessionAdapter.snapshotBeforeIds(rawBefore);
        const promptText = spec.promptBuilder(tid);
        const turn = {
            turnId: tid,
            round: spec.round,
            purpose: spec.purpose,
            agentId: agent.id,
            sessionKey: sess.sessionKey,
            sessionId: sess.sessionId,
            promptAt: 0,
            beforeIds,
            status: "dispatching",
            reservationId: reservation.reservation.reservationId,
            startedAt: 0,
            endedAt: 0,
            error: null,
            resultOutcome: null
        };
        // Write-ahead the dispatching state with a stable turn id, then send.
        sess.status = "running";
        sess.turn = clone(turn);
        if (!run.flow) run.flow = {};
        run.flow.turn = clone(turn);
        sess.updatedAt = now;
        this.event(run, "turn.dispatching", { turnId: tid, purpose: spec.purpose, round: spec.round, agentId: agent.id, sessionKey: sess.sessionKey, sessionId: sess.sessionId, reservationId: turn.reservationId });
        this.persist(run);
        turn.promptAt = this.now();
        turn.startedAt = turn.promptAt;
        sess.turn = clone(turn);
        run.flow.turn = clone(turn);
        try {
            await this.sessions.send(sess.sessionId, promptText);
        } catch (err) {
            // The HTTP call failed. We cannot know whether the request was accepted in rare transport
            // failures; keep the reservation unresolved and mark the turn failed explicitly.
            const info = errorInfo(err);
            budget.settle(run, turn.reservationId, { status: "unresolved", reason: "prompt_dispatch_failed", nowMs: this.now() });
            turn.status = "failed";
            turn.error = { code: "prompt_failed", message: info.message };
            turn.endedAt = this.now();
            sess.status = "failed";
            sess.error = info.message;
            sess.turn = clone(turn);
            run.flow.turn = clone(turn);
            this.event(run, "turn.dispatch_failed", { turnId: tid, error: info.message });
            this.persist(run);
            return { ok: false, code: "prompt_failed", message: info.message, turn };
        }
        turn.status = "running";
        turn.promptAt = this.now();
        sess.turn = clone(turn);
        run.flow.turn = clone(turn);
        this.event(run, "turn.sent", { turnId: tid, purpose: spec.purpose, promptAt: turn.promptAt });
        this.persist(run);
        return { ok: true, turn };
    }

    syncTurn(run, turn) {
        const sess = run.sessions[turn.sessionKey];
        if (sess) sess.turn = clone(turn);
        if (run.flow && run.flow.turn && run.flow.turn.turnId === turn.turnId) run.flow.turn = clone(turn);
    }

    async handleTurnNotDispatched(run, r) {
        const code = r.code || "turn_not_dispatched";
        if (code === "cancelled") { this.finalizeCancelled(run, "cancelled_by_user"); return { stop: true }; }
        if (code === "paused") { this.finalizePaused(run); return { stop: true }; }
        if (code === "deadline_exceeded") {
            run.stopReason = "deadline_exceeded";
            this.event(run, "deadline.exceeded", { message: r.message || "" });
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "deadline_exceeded" });
            return { stop: true };
        }
        if (String(code).includes("limit") || code === "budget_blocked") {
            run.stopReason = code;
            run.error = r.message || "Budget limit reached";
            this.event(run, "budget.stop", { code, message: r.message || "" });
            this.finalizeTerminal(run, "needs_intervention", { stopReason: code });
            return { stop: true };
        }
        run.error = r.message || "Could not dispatch turn";
        run.stopReason = code;
        this.event(run, "turn.not_dispatched", { code, message: run.error });
        this.finalizeTerminal(run, "needs_intervention", { stopReason: code });
        return { stop: true };
    }

    // Waits for an already-sent (or recovered) turn to reach an idle marker. Enforces deadline,
    // cancellation, pause, step cap and supplementary mid-turn budget checks.
    async waitForTurn(run, turn, opts) {
        const sess = run.sessions[turn.sessionKey];
        const agent = this.agentById(run, sess.agentId);
        const started = this.now();
        let interruptedByUs = null;
        let cancelSentAt = 0;
        let poll = Math.max(50, this.pollMs);
        while (true) {
            if (this.abandoned) return { ok: false, code: "abandoned" };
            const inspect = await this.sessions.inspectTurn(sess.sessionId, turn);
            sess.usage = inspect.allUsage;
            sess.toolCalls = inspect.toolCalls;
            sess.updatedAt = this.now();
            this.refreshLedger(run);
            if (inspect.idle) {
                const turnUsage = ledgerLib.usageFromMessages(inspect.assistantMessages);
                budget.settle(run, turn.reservationId, { status: "settled", actual: { requests: turnUsage.requests, costUsd: turnUsage.costUsd, tokens: turnUsage.tokens }, nowMs: this.now() });
                budget.reconcile(run, turn.sessionKey);
                turn.endedAt = inspect.idle.created || this.now();
                turn.resultOutcome = inspect.idle.outcome;
                sess.lastAssistantText = clip(inspect.text || "", 12000);
                if (inspect.idle.outcome === "interrupted") {
                    sess.status = "interrupted";
                    sess.error = inspect.idle.error ? inspect.idle.error.message || "interrupted" : "interrupted";
                    turn.status = "interrupted";
                    turn.error = { code: "interrupted", message: sess.error };
                    this.syncTurn(run, turn);
                    this.event(run, "turn.interrupted", { turnId: turn.turnId, purpose: turn.purpose, reason: sess.error });
                    this.persist(run);
                    return { ok: false, code: "interrupted", message: sess.error, inspect, turn };
                }
                if (inspect.idle.outcome !== "succeeded") {
                    sess.status = "failed";
                    const info = inspect.idle.error || { message: "model turn failed without details" };
                    sess.error = info.message || "model turn failed";
                    turn.status = "failed";
                    turn.error = { code: classifyTurnError(info).code, message: sess.error, type: info.type || null, status: info.status || null };
                    this.syncTurn(run, turn);
                    this.event(run, "turn.failed", { turnId: turn.turnId, purpose: turn.purpose, agentId: agent.id, error: turn.error });
                    this.persist(run);
                    return { ok: false, code: turn.error.code, message: sess.error, error: info, inspect, turn };
                }
                sess.status = "idle";
                sess.error = null;
                turn.status = "completed";
                turn.error = null;
                this.syncTurn(run, turn);
                this.event(run, "turn.completed", { turnId: turn.turnId, purpose: turn.purpose, agentId: agent.id, round: turn.round, requests: turnUsage.requests, tokens: turnUsage.tokens, costUsd: turnUsage.costUsd, tools: inspect.toolCalls.map((t) => t.name + ":" + t.status) });
                this.persist(run);
                return { ok: true, text: inspect.text || "", inspect, turn, turnUsage };
            }
            // Not idle yet.
            if (this.cancelRequested) {
                if (!interruptedByUs) {
                    await this.sessions.interrupt(sess.sessionId).catch(() => {});
                    interruptedByUs = "cancelled";
                    cancelSentAt = this.now();
                }
                if (this.now() - cancelSentAt > this.graceMs) {
                    sess.status = "interrupted";
                    turn.status = "interrupted";
                    turn.error = { code: "cancelled", message: "cancelled by user" };
                    sess.turn = clone(turn);
                    this.refreshLedger(run);
                    try { this.persist(run); } catch (err) { if (!(err instanceof StaleLeaseError)) throw err; }
                    return { ok: false, code: "cancelled", inspect, turn };
                }
                await this.sleep(poll);
                continue;
            }
            if (this.pauseRequested) {
                if (!interruptedByUs) {
                    await this.sessions.interrupt(sess.sessionId).catch(() => {});
                    interruptedByUs = "paused";
                    cancelSentAt = this.now();
                }
                if (this.now() - cancelSentAt > this.graceMs) {
                    sess.status = "interrupted";
                    turn.status = "interrupted";
                    turn.error = { code: "paused", message: "paused by user" };
                    sess.turn = clone(turn);
                    return { ok: false, code: "paused", inspect, turn };
                }
                await this.sleep(poll);
                continue;
            }
            if (run.deadlineAt && this.now() >= run.deadlineAt) {
                await this.sessions.interrupt(sess.sessionId).catch(() => {});
                budget.settle(run, turn.reservationId, { status: "unresolved", reason: "deadline_exceeded", nowMs: this.now() });
                sess.status = "interrupted";
                turn.status = "interrupted";
                turn.error = { code: "deadline_exceeded", message: "Run time budget exhausted." };
                sess.turn = clone(turn);
                sess.error = "deadline_exceeded";
                this.event(run, "deadline.exceeded", { turnId: turn.turnId, purpose: turn.purpose });
                try { this.persist(run); } catch (err) { if (!(err instanceof StaleLeaseError)) throw err; }
                return { ok: false, code: "deadline_exceeded", inspect, turn };
            }
            const ledger = this.refreshLedger(run);
            const stepCap = Number(agent.budget && agent.budget.maxSteps) || 0;
            const steps = Number(sess.usage.steps) || 0;
            if (stepCap > 0 && (steps > stepCap || inspect.assistantSteps > stepCap)) {
                await this.sessions.interrupt(sess.sessionId).catch(() => {});
                budget.settle(run, turn.reservationId, { status: "unresolved", reason: "step_limit", nowMs: this.now() });
                sess.status = "interrupted";
                turn.status = "failed";
                turn.error = { code: "agent_step_limit", message: "Agent exceeded its step limit (" + steps + " / " + stepCap + ")." };
                sess.turn = clone(turn);
                sess.error = turn.error.message;
                this.event(run, "step_limit.exceeded", { turnId: turn.turnId, agentId: agent.id, steps, stepCap });
                try { this.persist(run); } catch (err) { if (!(err instanceof StaleLeaseError)) throw err; }
                return { ok: false, code: "agent_step_limit", message: turn.error.message, inspect, turn };
            }
            const breach = budget.midTurnBreach(run, ledger, agent.id);
            if (breach) {
                await this.sessions.interrupt(sess.sessionId).catch(() => {});
                budget.settle(run, turn.reservationId, { status: "unresolved", reason: breach.code, nowMs: this.now() });
                sess.status = "interrupted";
                turn.status = "failed";
                turn.error = { code: breach.code, message: breach.message };
                sess.turn = clone(turn);
                sess.error = breach.message;
                this.event(run, "budget.stop", { code: breach.code, message: breach.message, agentId: agent.id, turnId: turn.turnId });
                try { this.persist(run); } catch (err) { if (!(err instanceof StaleLeaseError)) throw err; }
                return { ok: false, code: breach.code, message: breach.message, inspect, turn };
            }
            if (this.now() - started > this.turnTimeoutMs && !opts.resumed) {
                await this.sessions.interrupt(sess.sessionId).catch(() => {});
                budget.settle(run, turn.reservationId, { status: "unresolved", reason: "turn_timeout", nowMs: this.now() });
                sess.status = "interrupted";
                turn.status = "failed";
                turn.error = { code: "turn_timeout", message: "Turn timed out after " + this.turnTimeoutMs + " ms." };
                sess.turn = clone(turn);
                sess.error = turn.error.message;
                this.persist(run);
                return { ok: false, code: "turn_timeout", message: turn.error.message, inspect, turn };
            }
            if (opts.resumed && turn.status === "dispatching") {
                // A stored "dispatching" turn might never have reached the engine. If the session is
                // active or a new prompt/idle exists, treat it as running; otherwise fail ambiguous.
                let active = null;
                try { active = await this.client.activeSessions(); } catch { active = null; }
                const hasNewPrompt = inspect.messages.some((m) => m.type === "user" && m.created >= turn.promptAt - 2000 && !turn.beforeIds.includes(m.id));
                if (hasNewPrompt || (active && active.includes(sess.sessionId))) {
                    turn.status = "running";
                    sess.turn = clone(turn);
                    this.persist(run);
                } else if (this.now() - turn.promptAt > this.graceMs) {
                    sess.status = "unknown";
                    turn.status = "needs_attention";
                    sess.turn = clone(turn);
                    this.event(run, "turn.ambiguous", { turnId: turn.turnId, purpose: turn.purpose, message: "Turn was persisted as dispatching before restart; the engine shows no prompt/idle and the session is not active. Not resending." });
                    this.persist(run);
                    return { ok: false, code: "ambiguous_turn", inspect, turn };
                }
            }
            if (opts.resumed && turn.status === "running") {
                let active = null;
                try { active = await this.client.activeSessions(); } catch { active = null; }
                if (active && !active.includes(sess.sessionId) && this.now() - turn.promptAt > this.graceMs) {
                    // Session is inactive without an idle marker for our turn: reconcile as ambiguous.
                    sess.status = "unknown";
                    turn.status = "needs_attention";
                    sess.turn = clone(turn);
                    this.event(run, "turn.ambiguous", { turnId: turn.turnId, purpose: turn.purpose, message: "Session is inactive without an idle marker for this turn after restart. Not resending; needs attention." });
                    this.persist(run);
                    return { ok: false, code: "ambiguous_turn", inspect, turn };
                }
            }
            poll = Math.min(this.maxPollMs, Math.round(poll * 1.25));
            await this.sleep(poll);
        }
    }

    // Handles the result of a developer or reviewer turn and advances flow.stage.
    async handleTurnResult(run, turn, result) {
        const flow = run.flow;
        const sess = run.sessions[turn.sessionKey];
        if (result.code === "abandoned" || result.code === "stale_lease") return { stop: true };
        if (this.cancelRequested) {
            sess.turn = clone(turn);
            sess.status = "interrupted";
            turn.status = "interrupted";
            this.finalizeCancelled(run, run.stopReason || "cancelled_by_user");
            return { stop: true };
        }
        if (this.pauseRequested) {
            sess.turn = clone(turn);
            sess.status = "interrupted";
            turn.status = "interrupted";
            turn.error = { code: "paused", message: "paused by user" };
            if (turn.purpose === "developer") flow.stage = "developer";
            else if (turn.purpose === "developer_correction") flow.stage = "developer";
            else flow.stage = "review_turn";
            flow.turn = null;
            this.finalizePaused(run);
            return { stop: true };
        }
        if (result.code === "deadline_exceeded") {
            run.stopReason = "deadline_exceeded";
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "deadline_exceeded" });
            return { stop: true };
        }
        if (result.code === "interrupted") {
            run.stopReason = "interrupted";
            this.finalizeTerminal(run, "cancelled", { stopReason: "interrupted" });
            return { stop: true };
        }
        if (result.code === "ambiguous_turn") {
            run.stopReason = "ambiguous_turn_after_restart";
            run.error = "A turn was in flight when the coordinator restarted and the engine shows no completion marker. It was not resent.";
            this.finalizeTerminal(run, "needs_attention", { stopReason: run.stopReason });
            return { stop: true };
        }
        if (result.code === "agent_step_limit" || String(result.code).includes("limit") || result.code === "budget_blocked") {
            run.stopReason = result.code;
            run.error = result.message || "Budget or step limit reached";
            this.event(run, "budget.stop", { code: result.code, message: run.error });
            this.finalizeTerminal(run, "needs_intervention", { stopReason: result.code });
            return { stop: true };
        }
        if (!result.ok) {
            const code = result.code || "turn_failed";
            run.error = result.message || "Model turn failed";
            if (sess && sess.role === "reviewer") {
                this.event(run, "reviewer.unavailable", { turnId: turn.turnId, code, error: run.error });
                run.stopReason = "reviewer_unavailable";
                this.finalizeTerminal(run, "needs_intervention", { stopReason: "reviewer_unavailable" });
            } else {
                this.event(run, "developer.turn_failed", { turnId: turn.turnId, code, error: run.error });
                run.stopReason = code === "prompt_failed" ? "developer_unavailable" : code;
                this.finalizeTerminal(run, "needs_intervention", { stopReason: run.stopReason });
            }
            return { stop: true };
        }
        // Successful turn: dispatch to the stage-specific handler.
        flow.turn = null;
        if (turn.purpose === "developer" || turn.purpose === "developer_correction") {
            await this.afterDeveloperTurn(run, turn, result.text || "");
            return {};
        }
        await this.afterReviewerTurn(run, turn, result.text || "");
        return {};
    }

    async afterDeveloperTurn(run, turn, text) {
        const flow = run.flow;
        const report = protocol.normalizeTaskReport(text);
        flow.developerReport = report;
        run.implementation = { completed: report.status === "done", status: report.status, round: turn.round, summary: clip(report.summary || "", 4000) };
        const openBefore = (run.findings || []).filter((f) => ["open", "disputed", "upheld", "unresolved"].includes(f.status));
        if (turn.round > 1 || openBefore.length) {
            const responses = protocol.normalizeDeveloperResponses(report, openBefore.map((f) => f.id));
            if (responses.length) {
                reviewCtl.applyDeveloperResponses(run, responses, turn.round);
                for (const r of responses) {
                    this.event(run, "finding.developer_response", { findingId: r.findingId, action: r.action, round: turn.round, explanation: clip(r.explanation || "", 600), evidence: clip(r.evidence || "", 600) });
                }
            }
        }
        this.event(run, "developer.report", { turnId: turn.turnId, round: turn.round, structured: report.structured, status: report.status, summary: clip(report.summary || "", 500) });
        // Collect workspace changes + run trusted verification.
        let changes;
        try {
            changes = await this.collectChanges(run, "developer");
        } catch (err) {
            run.error = "Could not collect workspace changes: " + errorInfo(err).message;
            this.event(run, "changes.failed", { error: run.error });
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "changes_failed" });
            return;
        }
        let verification;
        try {
            verification = await this.runVerification(run, { scope: "workspace", round: turn.round, reason: "after_developer_turn" });
        } catch (err) {
            run.error = "Verification adapter error: " + errorInfo(err).message;
            this.event(run, "verification.error", { error: run.error });
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "verification_error" });
            return;
        }
        const vfp = this.verification.fingerprint(verification);
        const revision = reviewCtl.computeRevision(changes.manifestDigest, vfp);
        run.revisions.workspace = changes.manifestDigest;
        flow.currentChanges = { revision, manifestDigest: changes.manifestDigest, files: changes.files, diffText: changes.diffText, verificationId: verification.id, verificationFingerprint: vfp, collectedAt: this.now() };
        if (verification.skipped) run.revisions.approvalValid = null;
        this.event(run, "revision.computed", { revision, round: turn.round, changedFiles: changes.files.map((f) => f.path), verificationId: verification.id, verificationOk: verification.skipped ? null : verification.ok });
        flow.pendingIssues = verification.skipped || verification.ok ? [] : ["Trusted verification failed (exit " + verification.exitCode + "): " + clip(verification.outputTail || verification.error || "", 1200)];
        this.setGate(run, { cleared: false, awaitingReview: false, reason: "implementation_changed", lastReviewId: null, clearedAt: null, clearedRevision: null });
        flow.stage = "review_gate";
        flow.verifyFollowupDone = false;
        flow.formatRepairTried = false;
        this.persist(run);
    }

    async reviewGate(run) {
        const flow = run.flow;
        const team = run.config.team;
        const cur = flow.currentChanges;
        if (!cur) { this.finalizeTerminal(run, "needs_intervention", { stopReason: "missing_change_evidence" }); return { stop: true }; }
        const verification = run.verifications.find((v) => v.id === cur.verificationId) || run.verifications[run.verifications.length - 1];
        const failed = !verification.skipped && verification.ok !== true;
        const blocked = run.implementation && run.implementation.status === "blocked";
        if (!reviewCtl.reviewerAgent(run)) {
            flow.stage = "finalize";
            flow.noReviewRequiredReason = "no reviewer configured";
            run.reviewsSkippedReason = flow.noReviewRequiredReason;
            this.setGate(run, { cleared: true, awaitingReview: false, reason: "review_not_required:no reviewer configured", clearedAt: this.now(), clearedRevision: cur.revision });
            this.event(run, "review.skipped", { reason: flow.noReviewRequiredReason });
            this.persist(run);
            return { stop: false };
        }
        if (team.policy.reviewPolicy === "on_demand" && !flow.reviewRequested) {
            run.status = "awaiting_review";
            run.workflowStage = "awaiting_review";
            this.setGate(run, { cleared: false, awaitingReview: true, reason: "awaiting_manual_review_request" });
            this.event(run, "review.awaiting_manual_request", { round: flow.round, revision: cur.revision });
            this.persist(run);
            return { stop: true };
        }
        const req = team.policy.reviewPolicy === "on_demand"
            ? { required: true, reason: "manual review requested" }
            : reviewCtl.reviewRequired(run, failed ? "verification_failure" : blocked ? "blocked" : "completion");
        if (!req.required) {
            // on_failure policy with passing verification: accept without a reviewer call.
            flow.stage = "finalize";
            flow.noReviewRequiredReason = req.reason;
            run.reviewsSkippedReason = req.reason;
            this.setGate(run, { cleared: true, awaitingReview: false, reason: "review_not_required:" + req.reason, clearedAt: this.now(), clearedRevision: cur.revision });
            this.event(run, "review.skipped", { reason: req.reason });
            this.persist(run);
            return { stop: false };
        }
        this.setGate(run, { cleared: false, awaitingReview: true, reason: "review_pending" });
        // Prepare the review packet flags; actual dispatch happens in dispatchReviewTurn.
        flow.reviewKind = flow.round <= 1 ? "initial" : (flow.reReviewOnly ? "reevaluation" : "reevaluation");
        flow.stage = "review_turn";
        this.persist(run);
        return { stop: false };
    }

    async dispatchReviewTurn(run) {
        const flow = run.flow;
        const team = run.config.team;
        const agent = this.agentByRole(run, "reviewer");
        const sess = await this.ensureSession(run, { key: "reviewer", agentId: agent.id, purpose: "reviewer", category: "review" });
        const cur = flow.currentChanges;
        const verification = run.verifications.find((v) => v.id === cur.verificationId) || run.verifications[run.verifications.length - 1];
        const round = flow.round;
        const beforeFindings = (run.findings || []).filter((f) => f.status !== "withdrawn");
        const responses = (run.findings || []).filter((f) => f.developerResponse).map((f) => ({ findingId: f.id, ...f.developerResponse }));
        const changes = { revision: cur.revision, files: cur.files, diffText: cur.diffText };
        let purpose = "reviewer";
        let promptFn;
        if (flow.reviewFollowup) {
            purpose = "reviewer_followup";
            const reqs = flow.followupRequests || [];
            promptFn = (tid) => prompts.verificationRequestPrompt({ runId: run.runId, turnId: tid, round, requests: reqs, verification, changes, workspace: run.workspace });
        } else if (flow.formatRepair) {
            purpose = "reviewer_format_repair";
            promptFn = (tid) => {
                const base = prompts.reviewerPrompt({
                    runId: run.runId, turnId: tid, round, objective: run.objective, criteria: run.config.acceptanceCriteria || prompts.acceptanceCriteria({ team }), changes, verification,
                    priorFindings: round > 1 ? beforeFindings : [], responses: round > 1 ? responses : [], agent, workspace: run.workspace,
                    adversarialNote: "FORMAT REPAIR: your previous reply for this exact evidence was not valid structured output. Re-emit the review as a valid fenced athelia-team JSON block."
                });
                return base;
            };
        } else {
            purpose = round <= 1 ? "reviewer" : "reviewer_reevaluation";
            promptFn = (tid) => prompts.reviewerPrompt({
                runId: run.runId, turnId: tid, round, objective: run.objective, criteria: run.config.acceptanceCriteria || prompts.acceptanceCriteria({ team }), changes, verification,
                priorFindings: round > 1 ? beforeFindings : [], responses: round > 1 ? responses : [], agent, workspace: run.workspace
            });
        }
        // External reviewer provider extension point (not used by built-in path).
        if (this.reviewerProvider && typeof this.reviewerProvider.requestReview === "function") {
            const tid = this.turnId(run, purpose);
            flow.turn = { turnId: tid, round, purpose, agentId: agent.id, sessionKey: "reviewer", externalProvider: true, status: "running", promptAt: this.now(), beforeIds: [] };
            flow.stage = "review_turn";
            this.persist(run);
            let text = "";
            let err = null;
            try {
                const out = await this.reviewerProvider.requestReview({ runId: run.runId, turnId: tid, round, objective: run.objective, criteria: run.config.acceptanceCriteria || prompts.acceptanceCriteria({ team }), changes, verification, priorFindings: round > 1 ? beforeFindings : [], responses: round > 1 ? responses : [], agent, workspace: run.workspace });
                text = typeof out === "string" ? out : out && typeof out.text === "string" ? out.text : "";
            } catch (e) {
                err = e;
            }
            flow.turn = null;
            if (err) return this.handleTurnResult(run, { sessionKey: "reviewer", purpose, turnId: tid }, { ok: false, code: "provider_error", message: errorInfo(err).message });
            return this.afterReviewerTurn(run, { sessionKey: "reviewer", purpose, turnId: tid, round }, text);
        }
        const turn = await this.beginTurn(run, { sessionKey: "reviewer", session: sess, purpose, round, stage: "review_turn", promptBuilder: promptFn });
        if (!turn.ok) return this.handleTurnNotDispatched(run, turn);
        flow.turn = turn.turn;
        flow.stage = "review_turn";
        this.persist(run);
        const result = await this.waitForTurn(run, turn.turn, { resumed: false });
        if (result.code === "abandoned") return { stop: true };
        return this.handleTurnResult(run, turn.turn, result);
    }

    async afterReviewerTurn(run, turn, text) {
        const flow = run.flow;
        const team = run.config.team;
        const cur = flow.currentChanges;
        const verification = run.verifications.find((v) => v.id === cur.verificationId) || run.verifications[run.verifications.length - 1];
        const vfp = this.verification.fingerprint(verification);
        const normalized = reviewCtl.normalizeForContext(run, text, flow.round, null);
        if (normalized.outcome === protocol.REVIEW_OUTCOMES.MALFORMED) {
            if (!flow.formatRepairTried) {
                flow.formatRepairTried = true;
                flow.formatRepair = true;
                flow.stage = "review_turn";
                this.event(run, "review.malformed_retry", { round: flow.round, turnId: turn.turnId, notes: normalized.gateNotes });
                this.persist(run);
                return {};
            }
            // Second malformed output -> explicit MALFORMED review, never approval.
            flow.formatRepair = false;
            const applied = reviewCtl.applyReview(run, normalized, { round: flow.round, revision: cur.revision, verificationFingerprint: vfp, sessionKey: "reviewer", nowMs: this.now() });
            this.event(run, "review.malformed", { round: flow.round, reviewId: applied.review.id, notes: applied.gateNotes });
            flow.stage = "after_review";
            flow.lastReviewId = applied.review.id;
            this.persist(run);
            return {};
        }
        flow.formatRepair = false;
        flow.reviewFollowup = false;
        const applied = reviewCtl.applyReview(run, normalized, { round: flow.round, revision: cur.revision, verificationFingerprint: vfp, sessionKey: "reviewer", nowMs: this.now() });
        run.revisions.reviewed = cur.revision;
        if (protocol.isApproval(applied.outcome)) run.revisions.approvalValid = true;
        flow.followupRequests = [];
        flow.lastReviewId = applied.review.id;
        flow.stage = "after_review";
        this.event(run, "review.completed", { reviewId: applied.review.id, round: flow.round, outcome: applied.outcome, parsedOutcome: normalized.outcome, findingIds: applied.review.findingIds, gateNotes: applied.gateNotes, summary: clip(applied.review.summary, 500), reviewedRevision: cur.revision });
        this.persist(run);
        return {};
    }

    async afterReview(run) {
        const flow = run.flow;
        const team = run.config.team;
        const review = run.reviews.find((r) => r.id === flow.lastReviewId) || run.reviews[run.reviews.length - 1];
        const outcome = review.outcome;
        const cur = flow.currentChanges;
        const maxRounds = Math.max(1, Number(team.policy.maxReviewRounds) || 1);

        // 1) Malformed -> explicit intervention, never approval.
        if (outcome === protocol.REVIEW_OUTCOMES.MALFORMED) {
            run.stopReason = "review_malformed";
            run.error = "The reviewer did not return parseable structured output after a format-repair retry. No approval was inferred.";
            this.setGate(run, { cleared: false, awaitingReview: false, reason: "review_malformed" });
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "review_malformed" });
            return { stop: true };
        }

        // 2) Approval path: verify exact revision + fresh deterministic verification before acceptance.
        if (protocol.isApproval(outcome)) {
            let manifest;
            try {
                manifest = await this.workspace.manifest(run.workspace);
            } catch (err) {
                run.error = "Could not re-read workspace before acceptance: " + errorInfo(err).message;
                this.finalizeTerminal(run, "needs_intervention", { stopReason: "baseline_failed" });
                return { stop: true };
            }
            let freshVerify;
            try {
                freshVerify = await this.runVerification(run, { scope: "workspace", round: flow.round, reason: "acceptance_recheck" });
            } catch (err) {
                run.error = "Verification adapter error before acceptance: " + errorInfo(err).message;
                this.finalizeTerminal(run, "needs_intervention", { stopReason: "verification_error" });
                return { stop: true };
            }
            const freshFp = this.verification.fingerprint(freshVerify);
            const freshRevision = reviewCtl.computeRevision(manifest.digest, freshFp);
            const validity = reviewCtl.validateApproval(run, freshRevision, freshVerify, { nowMs: this.now() });
            const approval = validity.lastApproval;
            const approvedRevision = approval ? approval.reviewedRevision : null;
            if (!validity.valid) {
                const reasons = validity.reasons.slice();
                run.revisions.approvalValid = false;
                this.setGate(run, { cleared: false, awaitingReview: false, reason: "approval_invalidated:" + reasons.join(","), lastReviewId: approval ? approval.id : null });
                flow.approvalInvalidations = (flow.approvalInvalidations || 0) + 1;
                this.event(run, "review.approval_invalidated", { reviewId: approval ? approval.id : null, reviewedRevision: approvedRevision, currentRevision: freshRevision, reasons, verificationOk: freshVerify.skipped ? null : freshVerify.ok });
                const verificationFailed = !freshVerify.skipped && freshVerify.ok !== true;
                // Update current change evidence to the fresh revision.
                let changes;
                try {
                    changes = await this.collectChanges(run, "developer");
                } catch (err) {
                    run.error = "Could not collect workspace changes: " + errorInfo(err).message;
                    this.finalizeTerminal(run, "needs_intervention", { stopReason: "changes_failed" });
                    return { stop: true };
                }
                flow.currentChanges = { revision: freshRevision, manifestDigest: manifest.digest, files: changes.files, diffText: changes.diffText, verificationId: freshVerify.id, verificationFingerprint: freshFp, collectedAt: this.now() };
                run.revisions.workspace = manifest.digest;
                if (flow.round >= maxRounds) {
                    run.stopReason = "approval_invalidated";
                    run.error = "Reviewer approval could not be bound to the final workspace state (" + reasons.join("; ") + ").";
                    this.finalizeTerminal(run, "needs_intervention", { stopReason: "approval_invalidated" });
                    return { stop: true };
                }
                flow.round += 1;
                flow.formatRepairTried = false;
                flow.verifyFollowupDone = false;
                if (verificationFailed) {
                    flow.pendingIssues = ["Trusted verification failed after review approval (exit " + freshVerify.exitCode + "): " + clip(freshVerify.outputTail || freshVerify.error || "", 1200), "The previous reviewer approval was invalidated because verification did not pass on this revision."];
                    flow.reReviewOnly = false;
                    flow.stage = "developer";
                } else {
                    // Only the workspace changed after review; re-review the new revision directly.
                    flow.pendingIssues = [];
                    flow.reReviewOnly = true;
                    flow.stage = "review_gate";
                }
                this.persist(run);
                return { stop: false };
            }
            this.setGate(run, { cleared: true, awaitingReview: false, reason: "reviewer_cleared_revision", lastReviewId: approval ? approval.id : null, clearedAt: this.now(), clearedRevision: freshRevision });
            flow.stage = "finalize";
            this.finalizeAccepted(run, { reviewedRevision: freshRevision });
            return { stop: true };
        }

        // 3) Non-approval outcomes.
        this.setGate(run, { cleared: false, awaitingReview: false, reason: outcome, lastReviewId: review.id });
        if (outcome === protocol.REVIEW_OUTCOMES.NEEDS_HUMAN_DECISION || outcome === protocol.REVIEW_OUTCOMES.BLOCKED) {
            run.stopReason = outcome === protocol.REVIEW_OUTCOMES.BLOCKED ? "reviewer_blocked" : "needs_human_decision";
            this.finalizeTerminal(run, "needs_intervention", { stopReason: run.stopReason });
            return { stop: true };
        }
        if (outcome === protocol.REVIEW_OUTCOMES.INSUFFICIENT_EVIDENCE) {
            const vreqs = (review.verificationRequests || []);
            if (vreqs.length > 0 && !flow.verifyFollowupDone && team.verifyCommand) {
                flow.verifyFollowupDone = true;
                flow.followupRequests = vreqs;
                flow.reviewFollowup = true;
                let fresh;
                try {
                    fresh = await this.runVerification(run, { scope: "workspace", round: flow.round, reason: "reviewer_requested_verification" });
                } catch (err) {
                    run.error = "Verification adapter error: " + errorInfo(err).message;
                    this.finalizeTerminal(run, "needs_intervention", { stopReason: "verification_error" });
                    return { stop: true };
                }
                const manifest = await this.workspace.manifest(run.workspace);
                const fp = this.verification.fingerprint(fresh);
                const changes = await this.collectChanges(run, "developer");
                flow.currentChanges = { revision: reviewCtl.computeRevision(manifest.digest, fp), manifestDigest: manifest.digest, files: changes.files, diffText: changes.diffText, verificationId: fresh.id, verificationFingerprint: fp, collectedAt: this.now() };
                flow.stage = "review_turn";
                this.persist(run);
                return { stop: false };
            }
            flow.reviewFollowup = false;
            if (flow.round >= maxRounds) {
                run.stopReason = "review_insufficient_evidence";
                this.finalizeTerminal(run, "needs_intervention", { stopReason: run.stopReason });
                return { stop: true };
            }
            flow.round += 1;
            flow.pendingIssues = ["The reviewer could not verify the work from the available evidence (" + (review.summary || "insufficient evidence") + "). Address the reviewer's findings and provide concrete evidence."];
            flow.formatRepairTried = false;
            flow.verifyFollowupDone = false;
            flow.stage = "developer";
            this.persist(run);
            return { stop: false };
        }

        // CHANGES_REQUIRED
        flow.reviewFollowup = false;
        if (flow.round >= maxRounds) {
            run.stopReason = "max_review_rounds_reached";
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "max_review_rounds_reached" });
            return { stop: true };
        }
        const blocking = reviewCtl.blockingFindings(run);
        flow.round += 1;
        flow.pendingIssues = [];
        if (!blocking || blocking.length === 0) {
            flow.pendingIssues.push("The reviewer requested changes; inspect the previous review summary and current files and address all issues: " + (review.summary || ""));
        }
        flow.formatRepairTried = false;
        flow.verifyFollowupDone = false;
        flow.reReviewOnly = false;
        flow.stage = "developer";
        this.persist(run);
        return { stop: false };
    }

    // ------------------------------------------------------------------ evidence + verification
    async collectChanges(run, sessionKey) {
        const ws = this.workspace;
        const current = await ws.manifest(run.workspace);
        const baseFiles = run.baseline && run.baseline.files ? run.baseline.files : {};
        const curFiles = current.files || {};
        const sess = run.sessions[sessionKey] || null;
        let patches = [];
        try {
            if (sess && sess.sessionId && typeof this.client.diff === "function") patches = await this.client.diff(sess.sessionId);
        } catch { patches = []; }
        const patchByPath = {};
        for (const p of patches || []) {
            if (!p || !p.file) continue;
            const path = String(p.file).replace(/\\/g, "/");
            patchByPath[path] = p;
        }
        let diffText = "";
        if (patches && patches.length) {
            const parts = patches.map((p) => "### " + p.file + " (" + (p.status || "modified") + ", +" + (p.additions || 0) + " -" + (p.deletions || 0) + ")\n" + (p.patch || "")).filter(Boolean);
            diffText = parts.join("\n\n");
        } else if (typeof ws.diff === "function") {
            try { diffText = String((await ws.diff({ workspace: run.workspace, baseline: run.baseline, current })) || ""); } catch { diffText = ""; }
        }
        const files = [];
        const all = new Set([...Object.keys(baseFiles), ...Object.keys(curFiles)]);
        for (const path of Array.from(all).sort()) {
            const before = baseFiles[path];
            const after = curFiles[path];
            if (before === after) continue;
            const status = before == null ? "added" : after == null ? "deleted" : "modified";
            const patchInfo = patchByPath[path] || null;
            files.push({ path, status, additions: patchInfo ? patchInfo.additions : null, deletions: patchInfo ? patchInfo.deletions : null, sha256: after || null });
        }
        // Prefer session patch list if manifest comparison found no differences but patches exist (e.g. excluded paths? include only manifest-visible).
        return { manifestDigest: current.digest, files, diffText: clip(diffText, 40000), manifest: current };
    }

    async runVerification(run, opts) {
        const num = run.verifications.length + 1;
        const res = await this.verification.run({
            command: run.config.team.verifyCommand,
            cwd: run.workspace,
            scope: (opts && opts.scope) || "workspace",
            timeoutMs: Number(run.config.team.policy.verifyTimeoutSec || 120) * 1000,
            nowMs: this.now()
        });
        res.round = opts && opts.round != null ? opts.round : null;
        res.reason = opts && opts.reason ? opts.reason : null;
        res.seq = num;
        run.verifications.push(res);
        if (run.verifications.length > 60) run.verifications = run.verifications.slice(run.verifications.length - 60);
        run.revisions.verificationFingerprint = this.verification.fingerprint(res);
        this.event(run, "verification.completed", { verificationId: res.id, scope: res.scope, ok: res.skipped ? null : res.ok, skipped: Boolean(res.skipped), exitCode: res.exitCode, timedOut: res.timedOut, durationMs: res.durationMs, reason: res.reason, round: res.round, outputTail: clip(res.outputTail || res.error || "", 500) });
        this.persist(run);
        return res;
    }

    // ------------------------------------------------------------------ finalization
    finalizePaused(run) {
        run.status = "paused";
        run.workflowStage = "waiting";
        run.stopReason = "paused_by_user";
        this.event(run, "run.paused", { reason: "user" });
        this.persist(run);
    }

    finalizeCancelled(run, reason) {
        if (TERMINAL.has(run.status)) return;
        const flow = run.flow || {};
        if (flow.turn && ["dispatching", "running"].includes(flow.turn.status)) {
            flow.turn.status = "interrupted";
            flow.turn.error = { code: "cancelled", message: reason || "cancelled_by_user" };
        }
        this.refreshLedger(run);
        // Release coordinator reservations: any active reservations are marked settled if their turn's
        // usage was recorded, otherwise unresolved (conservative) and reconciled from messages later.
        for (const r of run.budget && Array.isArray(run.budget.reservations) ? run.budget.reservations : []) {
            if (r.kind === "reserved") {
                // Conservative: cancelled before settlement is counted as unresolved usage until reconciled.
                r.kind = "unresolved";
                r.unresolvedReason = "cancelled_before_settlement";
                r.resolvedAt = isoTime(this.now());
            }
        }
        run.status = "cancelled";
        run.workflowStage = "interrupted";
        if (run.gate) this.setGate(run, { cleared: false, awaitingReview: false, reason: "cancelled" });
        run.stopReason = reason || "cancelled_by_user";
        run.endedAt = this.now();
        run.final = this.buildFinal(run, { cancelled: true });
        this.event(run, "run.cancelled", { reason: run.stopReason });
        try { this.persist(run); } catch (err) { if (!(err instanceof StaleLeaseError)) throw err; }
    }

    finalizeTerminal(run, status, opts) {
        if (TERMINAL.has(run.status)) return;
        this.refreshLedger(run);
        for (const r of run.budget && Array.isArray(run.budget.reservations) ? run.budget.reservations : []) {
            if (r.kind === "reserved") {
                r.kind = "settled";
                r.settledAt = isoTime(this.now());
            }
        }
        run.status = status;
        if (run.gate && !(status === "completed")) this.setGate(run, { cleared: false, awaitingReview: false, reason: status });
        run.workflowStage = status === "cancelled" ? "interrupted" : ["needs_intervention", "needs_attention"].includes(status) ? "needs_attention" : "completed";
        run.stopReason = (opts && opts.stopReason) || run.stopReason || status;
        run.endedAt = this.now();
        run.final = this.buildFinal(run, { terminalStatus: status });
        this.event(run, "run." + status, { stopReason: run.stopReason, error: run.error || null });
        this.persist(run);
    }

    finalizeAccepted(run, opts) {
        const flow = run.flow;
        this.refreshLedger(run);
        if (!(run.implementation && run.implementation.completed)) {
            run.stopReason = "implementation_not_completed";
            run.error = "Reviewer clearance was recorded for the revision, but the implementation was not reported as completed.";
            this.finalizeTerminal(run, "needs_intervention", { stopReason: "implementation_not_completed" });
            return;
        }
        flow.stage = "done";
        flow.completedAt = this.now();
        run.status = "completed";
        run.stopReason = null;
        run.error = null;
        run.endedAt = this.now();
        run.final = this.buildFinal(run, { accepted: true, reviewedRevision: opts && opts.reviewedRevision });
        run.workflowStage = run.final.verified === true ? "verified" : "completed";
        this.event(run, "run.completed", { verified: run.final.verified, reviewApproved: run.final.reviewApproved, testsPassed: run.final.testsPassed, acceptanceSatisfied: run.final.acceptanceSatisfied, reviewedRevision: run.final.reviewedRevision });
        this.persist(run);
    }

    buildFinal(run, opts) {
        const options = opts || {};
        const team = run.config.team;
        const verifyConfigured = Boolean(team.verifyCommand);
        const lastVerification = run.verifications && run.verifications.length ? run.verifications[run.verifications.length - 1] : null;
        const testsPassed = !verifyConfigured ? null : Boolean(lastVerification && !lastVerification.skipped && lastVerification.ok === true);
        const implementationCompleted = Boolean(run.implementation && run.implementation.completed);
        const blocking = reviewCtl.blockingFindings(run);
        const disputes = reviewCtl.unresolvedDisputes(run);
        const lastApproval = [...(run.reviews || [])].reverse().find((r) => protocol.isApproval(r.outcome)) || null;
        const approvalValid = Boolean(lastApproval && run.revisions && run.revisions.approvalValid === true && !lastApproval.invalidated);
        const reviewCompleted = (run.reviews || []).length > 0;
        const reviewPolicy = team.policy.reviewPolicy;
        let reviewRequiredForAcceptance = true;
        if (!reviewCtl.reviewerAgent(run)) reviewRequiredForAcceptance = false;
        else if (reviewPolicy === "on_demand" && !run.flow.reviewRequested && !(run.reviews || []).length) reviewRequiredForAcceptance = false;
        else if (reviewPolicy === "on_failure") {
            const lastReview = run.reviews && run.reviews.length ? run.reviews[run.reviews.length - 1] : null;
            const engaged = Boolean(lastReview && !protocol.isApproval(lastReview.outcome)) || blocking.length > 0 || disputes.length > 0;
            reviewRequiredForAcceptance = testsPassed === false || (run.implementation && run.implementation.status === "blocked") || engaged;
        }
        const reviewApproved = approvalValid ? true : reviewRequiredForAcceptance ? false : lastApproval ? (approvalValid ? true : null) : null;
        const blockingOpen = blocking.map((f) => f.id);
        const unresolved = disputes.filter((f) => ["disputed", "upheld", "unresolved"].includes(f.status)).map((f) => f.id);
        const unresolvedDisagreement = unresolved.length > 0;
        const verified = verifyConfigured ? Boolean(testsPassed === true && (reviewRequiredForAcceptance ? reviewApproved === true : true) && !unresolvedDisagreement) : null;
        let acceptanceSatisfied = false;
        if (options.accepted) {
            acceptanceSatisfied = implementationCompleted && !unresolvedDisagreement && blockingOpen.length === 0 && (reviewRequiredForAcceptance ? reviewApproved === true : true) && (verifyConfigured ? testsPassed === true : true);
        }
        const verifiedNote = !verifyConfigured
            ? "No deterministic verification command was configured; verification was not run."
            : testsPassed === false
                ? "The configured verification command did not pass on the last run."
                : verified
                    ? "The latest verification passed and, where required, the reviewer approved the exact reviewed revision."
                    : "Verification cannot be treated as accepted without the required review clearance.";
        return {
            implementationCompleted,
            implementationStatus: run.implementation ? run.implementation.status : null,
            reviewCompleted,
            reviewRequired: reviewRequiredForAcceptance,
            reviewApproved,
            reviewPolicy,
            reviewedRevision: lastApproval ? lastApproval.reviewedRevision : (options.reviewedRevision || null),
            currentRevision: run.flow && run.flow.currentChanges ? run.flow.currentChanges.revision : null,
            testsPassed,
            verificationSkipped: !verifyConfigured,
            verificationId: lastVerification ? lastVerification.id : null,
            acceptanceSatisfied,
            verified,
            verifiedNote,
            unresolvedFindings: blockingOpen,
            unresolvedDisagreement,
            unresolvedDisputeIds: unresolved,
            blockingFindings: blockingOpen,
            approvedReviews: (run.reviews || []).filter((r) => protocol.isApproval(r.outcome)).map((r) => ({ id: r.id, round: r.round, reviewedRevision: r.reviewedRevision, invalidated: Boolean(r.invalidated), outcome: r.outcome })),
            cancelled: Boolean(options.cancelled),
            directWorkspaceEdits: run.workspaceMode === "direct",
            appliedToWorkspace: run.workspaceMode === "direct" ? true : false
        };
    }

    // ------------------------------------------------------------------ user actions
    async requestReview() {
        const run = this.run || this.journal.load().run;
        if (!run) throw new Error("No run loaded.");
        if (run.status !== "awaiting_review" && !(run.flow && run.flow.stage === "review_gate")) {
            return { ok: false, reason: "Run is not awaiting a review request (status: " + run.status + ")." };
        }
        if (TERMINAL.has(run.status)) return { ok: false, reason: "Run is terminal." };
        this.run = run;
        run.flow.reviewRequested = true;
        run.status = "running";
        run.workflowStage = "planned";
        this.event(run, "review.manual_requested", { round: run.flow.round });
        this.persist(run);
        return this.runLoop();
    }

    queueUserMessage(text, target) {
        const run = this.run || this.journal.load().run;
        if (!run) throw new Error("No run loaded.");
        const msg = { id: makeId("umsg"), ts: this.now(), text: String(text || "").trim(), target: target || "team", status: "queued" };
        if (!msg.text) throw new Error("Message text is required.");
        run.userMessages.push(msg);
        this.event(run, "user.message_queued", { messageId: msg.id, target: msg.target, chars: msg.text.length });
        this.persist(run);
        return msg;
    }

    getFinal() {
        return this.run ? this.run.final : null;
    }
}

module.exports = { TeamCoordinator, MODES_IMPLEMENTED, classifyTurnError, errorInfo };
