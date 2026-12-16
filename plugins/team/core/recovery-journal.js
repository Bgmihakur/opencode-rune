// Recovery journal: durable run state + lease fencing + bounded transition history.
// Storage is injected (Rune Store.Value, or a JSON file in Node tests). Persist reloads the doc
// before writing and rejects a stale coordinator whose lease epoch/owner no longer matches.

const { makeId, clone, isoTime } = require("./util");

const SCHEMA = 1;
const TERMINAL = new Set(["completed", "cancelled", "failed", "needs_intervention", "needs_attention", "discarded"]);

class StaleLeaseError extends Error {
    constructor(message) {
        super(message || "stale coordinator lease");
        this.name = "StaleLeaseError";
        this.code = "stale_lease";
    }
}

function defaultDoc() {
    return { schema: SCHEMA, activeRunId: null, run: null, recent: [] };
}

function summarizeRun(run) {
    const total = run.ledger && run.ledger.total ? run.ledger.total : { costUsd: 0, tokens: 0, requests: 0, steps: 0 };
    return {
        runId: run.runId,
        mode: run.mode,
        teamName: run.config && run.config.team ? run.config.team.name : "",
        objective: String(run.objective || "").slice(0, 500),
        status: run.status,
        workflowStage: run.workflowStage,
        createdAt: run.createdAt,
        endedAt: run.endedAt || null,
        verified: run.final ? run.final.verified : null,
        reviewApproved: run.final ? run.final.reviewApproved : null,
        testsPassed: run.final ? run.final.testsPassed : null,
        costUsd: Number(total.costUsd) || 0,
        tokens: Number(total.tokens) || 0,
        requests: Number(total.requests) || 0
    };
}

class RecoveryJournal {
    constructor(store, opts) {
        if (!store || typeof store.load !== "function" || typeof store.save !== "function") throw new Error("RecoveryJournal requires a store {load, save}");
        this.store = store;
        this.opts = opts || {};
        this.leaseTtlMs = Number(this.opts.leaseTtlMs) || 15000;
        this.maxEvents = Number(this.opts.maxEvents) || 600;
        this.maxRecent = Number(this.opts.maxRecent) || 8;
        this.clock = this.opts.clock || { now: () => Date.now() };
    }

    now() {
        return this.clock.now();
    }

    load() {
        const raw = this.store.load();
        if (!raw || typeof raw !== "object") return defaultDoc();
        const doc = { schema: SCHEMA, activeRunId: raw.activeRunId || null, run: raw.run && typeof raw.run === "object" ? raw.run : null, recent: Array.isArray(raw.recent) ? raw.recent : [] };
        return doc;
    }

    saveDoc(doc) {
        this.store.save(doc);
    }

    createRun(fields) {
        const doc = this.load();
        if (doc.run && !TERMINAL.has(doc.run.status) && doc.run.lease && doc.run.lease.expiresAt > this.now()) {
            throw new Error("An active run already exists. Stop it or wait for it to finish before starting another.");
        }
        if (doc.run) {
            doc.recent = [{ ...summarizeRun(doc.run), summaryOnly: true }, ...(doc.recent || [])].slice(0, this.maxRecent);
        }
        const runId = makeId("run");
        const now = this.now();
        const run = {
            schema: SCHEMA,
            runId,
            mode: fields.mode,
            status: "starting",
            workflowStage: "planned",
            workspace: fields.workspace,
            workspaceMode: fields.workspaceMode || "direct",
            objective: fields.objective,
            config: clone(fields.config),
            disclosure: fields.disclosure || "",
            createdAt: now,
            startedAt: now,
            deadlineAt: fields.deadlineAt || 0,
            updatedAt: now,
            endedAt: null,
            lease: { owner: fields.owner, epoch: 1, expiresAt: now + this.leaseTtlMs },
            seq: 0,
            revisions: { workspace: null, reviewed: null, approvalValid: null },
            agents: {},
            sessions: {},
            baseline: null,
            rounds: { review: 0, developer: 0, orchestrator: 0, communication: 0 },
            findings: [],
            reviews: [],
            resolutions: [],
            messages: [],
            decisions: [],
            verifications: [],
            verificationsByRound: [],
            budget: { reservations: [] },
            ledger: null,
            final: null,
            error: null,
            stopReason: null,
            userMessages: [],
            events: [],
            history: [],
            counters: {},
            ui: {}
        };
        run.history.push({ seq: 0, ts: now, type: "run.created", data: { mode: run.mode, teamName: run.config && run.config.team ? run.config.team.name : "", workspace: run.workspace, workspaceMode: run.workspaceMode } });
        doc.run = run;
        doc.activeRunId = runId;
        this.saveDoc(doc);
        return run;
    }

    claim(run, owner, opts) {
        const now = this.now();
        const options = opts || {};
        const doc = this.load();
        const storedRun = doc.run && doc.run.runId === run.runId ? doc.run : null;
        // Always evaluate the lease against the stored document (single source of truth), not the
        // caller's possibly stale in-memory copy.
        const lease = (storedRun && storedRun.lease) || run.lease || { owner: null, epoch: 0, expiresAt: 0 };
        if (lease.owner !== owner && lease.expiresAt > now && !options.takeover) {
            return { ok: false, owner: lease.owner, expiresAt: lease.expiresAt, epoch: lease.epoch };
        }
        const next = { owner, epoch: (Number(lease.epoch) || 0) + 1, expiresAt: now + this.leaseTtlMs };
        run.lease = next;
        if (storedRun) {
            storedRun.lease = { ...next };
            doc.run = storedRun;
            this.saveDoc(doc);
        }
        return { ok: true, owner, epoch: next.epoch, expiresAt: next.expiresAt };
    }

    renew(run) {
        if (run.lease && run.lease.owner) run.lease.expiresAt = this.now() + this.leaseTtlMs;
    }

    event(run, type, data) {
        run.seq = (Number(run.seq) || 0) + 1;
        const ev = { seq: run.seq, ts: this.now(), type, ...(data || {}) };
        run.history.push(ev);
        if (run.history.length > this.maxEvents) {
            // Keep the newest events but preserve run.created at the front for deterministic replay.
            const first = run.history[0] && run.history[0].type === "run.created" ? [run.history[0]] : [];
            run.history = first.concat(run.history.slice(run.history.length - (this.maxEvents - first.length)));
        }
        run.events.push(ev);
        if (run.events.length > 200) run.events = run.events.slice(run.events.length - 200);
        run.updatedAt = this.now();
        return ev;
    }

    // Fenced persist: reload the stored doc and verify this coordinator still owns the run lease.
    persist(run) {
        const doc = this.load();
        const stored = doc.run && doc.run.runId === run.runId ? doc.run : null;
        if (stored) {
            const sl = stored.lease || {};
            const ml = run.lease || {};
            if (sl.owner !== ml.owner || Number(sl.epoch) !== Number(ml.epoch)) {
                throw new StaleLeaseError("Coordinator " + ml.owner + " (epoch " + ml.epoch + ") lost the lease to " + sl.owner + " (epoch " + sl.epoch + ").");
            }
            if (TERMINAL.has(stored.status) && !TERMINAL.has(run.status) && stored.runId === run.runId && stored.status !== "starting") {
                // Another persisted terminal state wins; do not resurrect a finished run.
                run.status = stored.status;
                run.workflowStage = stored.workflowStage;
                run.endedAt = stored.endedAt;
                throw new StaleLeaseError("Run " + run.runId + " is already terminal (" + stored.status + ").");
            }
        }
        this.renew(run);
        run.updatedAt = this.now();
        doc.run = run;
        doc.activeRunId = run.runId;
        // Keep recent list in sync for the current run's summary so the library is always current.
        const summary = { ...summarizeRun(run), summaryOnly: true };
        const others = (doc.recent || []).filter((r) => r && r.runId !== run.runId);
        doc.recent = [summary, ...others].slice(0, this.maxRecent);
        this.saveDoc(doc);
        return true;
    }

    loadRun() {
        const doc = this.load();
        return doc.run || null;
    }

    summarize(run) {
        return summarizeRun(run);
    }
}

module.exports = { RecoveryJournal, StaleLeaseError, TERMINAL, summarizeRun, defaultDoc };
