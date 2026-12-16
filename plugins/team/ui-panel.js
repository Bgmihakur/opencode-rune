// Team dashboard panel: renders the persisted run state. Every line shown is real coordinator
// state derived from engine messages, findings and verification results.

const ui = require("@opencode/ui");

const STATUS_TONE = {
    starting: "accent", running: "accent", reviewing: "accent", awaiting_review: "warning", awaiting_intervention: "warning",
    needs_intervention: "warning", needs_attention: "warning", paused: "warning", completed: "success", failed: "danger"
};
const STATUS_LABEL = {
    starting: "Starting", running: "Running", reviewing: "Reviewing", awaiting_review: "Awaiting review", needs_intervention: "Needs intervention",
    needs_attention: "Needs attention", paused: "Paused", completed: "Completed", cancelled: "Cancelled", failed: "Failed"
};
const OUTCOME_TONE = {
    APPROVED: "success", APPROVED_WITH_NON_BLOCKING_FINDINGS: "success", CHANGES_REQUIRED: "warning", INSUFFICIENT_EVIDENCE: "warning",
    BLOCKED: "danger", NEEDS_HUMAN_DECISION: "danger", MALFORMED: "danger"
};
const SEV_TONE = { critical: "danger", high: "danger", medium: "warning", low: undefined, suggestion: undefined };
const FINDING_TONE = { open: "warning", disputed: "warning", upheld: "danger", unresolved: "danger", verified: "success", withdrawn: undefined, corrected: "accent" };

const H = (size, weight, color, extra) => Object.assign({ size: size || 12, weight: weight || "regular", lineHeight: (size || 12) + 6, color: color || "text-base", wrap: true }, extra || {});
const TITLE = Object.freeze({ size: 14, weight: "semibold", lineHeight: 20, color: "text-strong" });
const SECTION = Object.freeze({ size: 11, weight: "semibold", lineHeight: 16, color: "text-muted" });
const MUTED = Object.freeze({ size: 12, weight: "regular", lineHeight: 17, color: "text-weak", wrap: true });
const SMALL = Object.freeze({ size: 11.5, weight: "regular", lineHeight: 16, color: "text-weak", wrap: true });
const MONO = Object.freeze({ size: 11, weight: "regular", lineHeight: 16, color: "text-weak", mono: true, wrap: true, selectable: true });

function fmtCost(v) {
    const n = Number(v) || 0;
    return "$" + n.toFixed(n > 0 && n < 0.01 ? 6 : 4);
}
function fmtTokens(v) {
    return Math.round(Number(v) || 0).toLocaleString("en-US");
}
function shortRev(rev) {
    return rev ? String(rev).slice(0, 10) : "—";
}
function clip(s, max) {
    const t = String(s == null ? "" : s);
    return t.length > max ? t.slice(0, max - 1) + "…" : t;
}
function eventLine(ev) {
    const parts = [String(ev.type || "")];
    if (ev.outcome) parts.push(String(ev.outcome));
    if (ev.round != null) parts.push("round " + ev.round);
    if (ev.reason) parts.push(String(ev.reason));
    if (ev.code) parts.push(String(ev.code));
    if (ev.message) parts.push(clip(String(ev.message), 120));
    if (ev.reasons) parts.push(Array.isArray(ev.reasons) ? ev.reasons.join(",") : String(ev.reasons));
    return parts.join(" · ");
}

function sectionTitle(text, right) {
    const kids = [ui.text(text, SECTION)];
    if (right) { kids.push(ui.spacer()); kids.push(right); }
    return ui.row({ key: "hdr-" + text, w: "full", align: "center", gap: 6 }, kids);
}

function agentCard(env, view, run, agent) {
    const session = (Object.values(run.sessions || {})).find((s) => s && s.agentId === agent.id);
    const working = session && (session.status === "running" || (run.flow && run.flow.turn && run.flow.turn.sessionKey === session.sessionKey && ["dispatching", "running"].includes(run.flow.turn.status)));
    const stateLabel = !session ? "Not started" : working ? "Working" : session.status === "failed" ? "Failed" : session.status === "interrupted" ? "Interrupted" : session.turn && session.turn.status === "completed" ? "Last turn completed" : "Idle";
    const roleLine = agent.role === "reviewer" ? "Read-only · independent review" : "Edit access · direct workspace";
    const model = agent.model ? (env.modelLabel(agent.model.providerID, agent.model.id, agent.model.variant)) : "No model";
    const kids = [
        ui.row({ key: "agent-top-" + agent.id, w: "full", align: "center", gap: 6 }, [
            ui.text(agent.name, { size: 13, weight: "semibold", lineHeight: 18, color: "text-strong", truncate: true, shrink: true, minW: 0 }),
            ui.spacer(),
            ui.pill({ key: "agent-state-" + agent.id, text: stateLabel, tone: working ? "accent" : session && session.status === "failed" ? "danger" : undefined })
        ]),
        ui.text(model + " · " + roleLine, SMALL),
        session ? ui.text("Session " + session.sessionId + " · " + fmtTokens(session.usage && session.usage.tokens) + " tok · " + fmtCost(session.usage && session.usage.costUsd) + " · " + ((session.usage && session.usage.requests) || 0) + " req", SMALL) : null,
        session && session.lastAssistantText ? ui.text(clip(session.lastAssistantText.replace(/```athelia-team[\s\S]*?```/g, "[structured report]"), 380), MONO) : null,
        session && session.toolCalls && session.toolCalls.length ? ui.text("Tools: " + session.toolCalls.slice(-8).map((t) => t.name + (t.status ? ":" + t.status : "")).join(", "), SMALL) : null,
        session && session.error ? ui.text("Error: " + clip(session.error, 240), H(12, "regular", "status-danger")) : null
    ];
    if (session && session.sessionId && env.openSession) {
        kids.push(ui.row({ key: "agent-actions-" + agent.id, w: "full", gap: 6 }, [
            ui.button({ key: "open-session-" + agent.id, text: "Open session", size: "small", variant: "outline", onPress: view.Handler(() => env.openSession(session.sessionId)) })
        ]));
    }
    return ui.col({ key: "agent-card-" + agent.id, w: "full", gap: 4, pad: 10, radius: 8, fill: "surface-1" }, kids);
}

function renderEmpty(env, view) {
    return ui.col({ key: "team-empty", w: "full", h: "full", fill: "bg-base", px: 20, py: 20, gap: 10 }, [
        ui.text("Developer + Reviewer", { size: 18, weight: "semibold", lineHeight: 24, color: "text-strong" }),
        ui.text("Have one developer model implement your task while an independent read-only reviewer model inspects the actual files, diff and trusted verification evidence. Findings and corrections are bounded and recorded; Solo stays the default.", MUTED),
        ui.row({ key: "team-empty-actions", w: "full", gap: 8, pt: 4 }, [
            ui.button({ key: "empty-start", text: "Start Developer + Reviewer…", variant: "primary", size: "small", onPress: view.Handler(() => env.actions.openSetup("")) }),
            ui.button({ key: "empty-solo", text: "Stay on Solo", variant: "ghost", size: "small", onPress: view.Handler(() => env.actions.selectSolo()) })
        ]),
        ui.text("Tip: type /reviewer <task> in the composer, or use the execution pill above it.", SMALL)
    ]);
}

function renderRun(env, view, run) {
    const final = run.final || null;
    const active = env.isActive(run);
    const status = run.status || "starting";
    const team = (run.config && run.config.team) || { agents: [], policy: {} };
    const gate = run.gate || {};
    const ledger = run.ledger || { total: {}, categories: {}, agents: {}, outcomes: {} };
    const findings = run.findings || [];
    const reviews = run.reviews || [];
    const verifications = run.verifications || [];
    const events = (run.events || []).slice(-14).reverse();
    const root = [];

    // Header
    root.push(ui.row({ key: "run-head", w: "full", align: "center", gap: 6 }, [
        ui.text("Team run", TITLE),
        ui.pill({ key: "run-status", text: STATUS_LABEL[status] || status, tone: STATUS_TONE[status] }),
        ui.spacer(),
        ui.pill({ key: "run-mode", text: run.workspaceMode === "direct" ? "Direct edits" : (run.workspaceMode || "direct") })
    ]));
    root.push(ui.text(run.objective, { size: 13, weight: "regular", lineHeight: 19, color: "text-base", wrap: true, selectable: true }));
    root.push(ui.text("Workspace: " + run.workspace + " · run " + String(run.runId).slice(-8) + (run.deadlineAt ? " · time budget " + Math.max(0, Math.round((run.deadlineAt - (run.startedAt || run.createdAt)) / 1000)) + "s" : ""), SMALL));
    if (run.disclosure) root.push(ui.text(run.disclosure, H(11.5, "regular", "text-weak", { wrap: true })));
    if (run.stopReason && !active) root.push(ui.text("Stop reason: " + run.stopReason + (run.error ? " — " + clip(run.error, 300) : ""), H(12, "regular", "status-warning")));

    // Controls
    const controls = [];
    if (active) {
        if (status === "awaiting_review") controls.push(ui.button({ key: "btn-review-now", text: "Run review", variant: "primary", size: "small", disabled: env.isDriving(), onPress: view.Handler(() => env.actions.requestReview()) }));
        if (!env.isDriving()) controls.push(ui.button({ key: "btn-stop", text: "Stop run", variant: "danger", size: "small", onPress: view.Handler(() => env.actions.stopRun()) }));
    } else {
        controls.push(ui.button({ key: "btn-new-run", text: "New run…", variant: "primary", size: "small", onPress: view.Handler(() => env.actions.openSetup("")) }));
        if (status === "paused" && env.actions.resumeRun) controls.push(ui.button({ key: "btn-resume-run", text: "Resume run", variant: "outline", size: "small", onPress: view.Handler(() => env.actions.resumeRun()) }));
    }
    controls.push(ui.button({ key: "btn-open-setup", text: "Configure…", variant: "ghost", size: "small", onPress: view.Handler(() => env.actions.openSetup("")) }));
    root.push(ui.row({ key: "run-controls", w: "full", gap: 8, wrap: true, pt: 2 }, controls));

    // Final outcomes (separate fields; never collapsed into one "success")
    if (final) {
        const fields = [
            ["Implementation", final.implementationCompleted ? "Completed" : (final.implementationStatus || "Incomplete")],
            ["Review", final.reviewRequired ? (final.reviewApproved === true ? "Approved" : final.reviewCompleted ? "Not approved" : "Pending") : "Not required"],
            ["Verification", final.testsPassed === true ? "Passed" : final.testsPassed === false ? "Failed" : "Not run"],
            ["Acceptance", final.acceptanceSatisfied ? "Satisfied" : (final.cancelled ? "Cancelled" : "Not satisfied")],
            ["Verified", final.verified === true ? "Yes" : final.verified === false ? "No" : "Not run"]
        ];
        root.push(ui.col({ key: "run-final", w: "full", gap: 4, pad: 10, radius: 8, fill: "surface-1" }, [
            sectionTitle("Outcome"),
            ui.row({ key: "final-pills", w: "full", gap: 6, wrap: true }, fields.map(([k, v]) => ui.pill({
                key: "pill-" + k, text: k + ": " + v,
                tone: /^Passed|^Approved|^Satisfied|^Completed|^Yes$/.test(v) ? "success" : /^Failed|^No$|^Not satisfied|^Not approved/.test(v) ? "danger" : undefined
            }))),
            ui.text(final.verifiedNote || "", SMALL),
            final.unresolvedFindings && final.unresolvedFindings.length ? ui.text("Open blocking findings: " + final.unresolvedFindings.join(", "), H(12, "regular", "status-danger")) : null,
            final.unresolvedDisagreement ? ui.text("Unresolved disagreement: " + (final.unresolvedDisputeIds || []).join(", ") + " — decide whether to request another review, accept manually, or stop.", H(12, "regular", "status-warning")) : null,
            final.approvedReviews && final.approvedReviews.length ? ui.text("Approvals: " + final.approvedReviews.map((a) => "round " + a.round + " rev " + shortRev(a.reviewedRevision) + (a.invalidated ? " (invalidated)" : "")).join("; "), SMALL) : null
        ]));
    }

    // Review gate
    root.push(ui.col({ key: "run-gate", w: "full", gap: 4, pad: 10, radius: 8, fill: "surface-1" }, [
        sectionTitle("Mandatory review gate"),
        ui.row({ key: "gate-row", w: "full", gap: 6, align: "center", wrap: true }, [
            ui.pill({ key: "gate-state", text: gate.cleared ? "Cleared" : gate.awaitingReview ? "Awaiting reviewer" : "Blocked", tone: gate.cleared ? "success" : gate.awaitingReview ? "warning" : undefined }),
            ui.text("Policy: " + (team.policy ? team.policy.reviewPolicy : "—") + " · barrier: " + (team.policy ? team.policy.reviewBarrier : "task") + " · " + (gate.reason || "not evaluated"), SMALL)
        ]),
        gate.clearedRevision ? ui.text("Cleared revision: " + shortRev(gate.clearedRevision), SMALL) : null
    ]));

    // Agents
    root.push(ui.col({ key: "run-agents", w: "full", gap: 8 }, [
        sectionTitle("Agents (" + team.agents.length + ")"),
        ...team.agents.map((a) => agentCard(env, view, run, a))
    ]));

    // Findings
    if (findings.length) {
        const fkids = [sectionTitle("Findings (" + findings.length + ")")];
        for (const f of findings) {
            const items = [
                ui.row({ key: "finding-head-" + f.id, w: "full", gap: 6, align: "center", wrap: true }, [
                    ui.text(f.id, { size: 12, weight: "semibold", lineHeight: 17, color: "text-strong" }),
                    ui.pill({ key: "fsev-" + f.id, text: f.severity || "medium", tone: SEV_TONE[f.severity] }),
                    ui.pill({ key: "fstat-" + f.id, text: f.status || "open", tone: FINDING_TONE[f.status] })
                ]),
                ui.text(f.title, { size: 12.5, weight: "medium", lineHeight: 18, color: "text-strong", wrap: true })
            ];
            if (f.files && f.files.length) items.push(ui.text("Files: " + f.files.join(", "), SMALL));
            if (f.requirement) items.push(ui.text("Requirement: " + f.requirement, SMALL));
            if (f.evidence) items.push(ui.text("Evidence: " + clip(f.evidence, 500), MONO));
            if (f.explanation) items.push(ui.text(f.explanation, MUTED));
            if (f.recommendation) items.push(ui.text("Correction: " + f.recommendation, SMALL));
            if (f.resolutionCriteria) items.push(ui.text("Resolved when: " + f.resolutionCriteria, SMALL));
            if (f.developerResponse) items.push(ui.text("Developer response (" + f.developerResponse.action + "): " + clip(f.developerResponse.explanation || "", 360) + (f.developerResponse.evidence ? " — " + clip(f.developerResponse.evidence, 240) : ""), SMALL));
            if (f.resolution) items.push(ui.text("Reviewer resolution (" + f.resolution.status + "): " + clip(f.resolution.explanation || "", 360), SMALL));
            fkids.push(ui.col({ key: "finding-" + f.id, w: "full", gap: 4, pad: 10, radius: 8, fill: "surface-1" }, items));
        }
        root.push(ui.col({ key: "run-findings", w: "full", gap: 8 }, fkids));
    }

    // Reviews
    if (reviews.length) {
        const rkids = [sectionTitle("Reviews (" + reviews.length + ")")];
        for (const r of reviews) {
            rkids.push(ui.col({ key: "review-" + r.id, w: "full", gap: 3, pad: 10, radius: 8, fill: "surface-1" }, [
                ui.row({ key: "rev-head-" + r.id, w: "full", gap: 6, align: "center", wrap: true }, [
                    ui.text("Round " + r.round, { size: 12, weight: "semibold", lineHeight: 17, color: "text-strong" }),
                    ui.pill({ key: "rev-out-" + r.id, text: r.outcome, tone: OUTCOME_TONE[r.outcome] }),
                    r.invalidated ? ui.pill({ key: "rev-inv-" + r.id, text: "invalidated", tone: "danger" }) : null,
                    ui.text("rev " + shortRev(r.reviewedRevision), SMALL)
                ]),
                r.summary ? ui.text(clip(r.summary, 500), MUTED) : null,
                r.gateNotes && r.gateNotes.length ? ui.text("Gate: " + r.gateNotes.join(" "), H(11.5, "regular", "status-warning")) : null,
                r.invalidated && r.invalidationReasons ? ui.text("Invalidated because: " + r.invalidationReasons.join(", "), SMALL) : null
            ]));
        }
        root.push(ui.col({ key: "run-reviews", w: "full", gap: 8 }, rkids));
    }

    // Verification
    root.push(ui.col({ key: "run-verify", w: "full", gap: 6 }, [
        sectionTitle("Verification (" + verifications.length + ")"),
        verifications.length === 0 ? ui.text("No verification run yet.", SMALL) : null,
        ...verifications.slice(-6).map((v) => ui.col({ key: "ver-" + v.id, w: "full", gap: 3, pad: 8, radius: 8, fill: "surface-1" }, [
            ui.row({ key: "ver-head-" + v.id, w: "full", gap: 6, align: "center", wrap: true }, [
                ui.pill({ key: "ver-ok-" + v.id, text: v.skipped ? "NOT RUN" : v.ok ? "PASSED" : "FAILED", tone: v.skipped ? undefined : v.ok ? "success" : "danger" }),
                ui.text((v.reason || v.scope || "verify") + (v.round != null ? " · round " + v.round : "") + " · exit " + (v.exitCode == null ? "—" : v.exitCode) + (v.timedOut ? " · timed out" : ""), SMALL)
            ]),
            ui.text(v.command || "(no command)", MONO),
            v.outputTail || v.error ? ui.text(clip(v.outputTail || v.error, 420), MONO) : null
        ]))
    ]));

    // Usage ledger
    const total = ledger.total || {};
    const cats = ledger.categories || {};
    const catOrder = ["orchestration", "implementation", "review", "research", "testing", "communication", "integration"];
    const catRows = catOrder.filter((c) => cats[c] && (cats[c].requests > 0 || cats[c].tokens > 0 || cats[c].costUsd > 0)).map((c) => c + ": " + fmtCost(cats[c].costUsd) + " · " + fmtTokens(cats[c].tokens) + " tok · " + (cats[c].requests || 0) + " req");
    const agentRows = Object.keys(ledger.agents || {}).map((id) => {
        const a = ledger.agents[id];
        const cfg = team.agents.find((x) => x.id === id);
        return (cfg ? cfg.name : id) + ": " + fmtCost(a.usage.costUsd) + " · " + fmtTokens(a.usage.tokens) + " tok · " + a.usage.requests + " req";
    });
    root.push(ui.col({ key: "run-usage", w: "full", gap: 4, pad: 10, radius: 8, fill: "surface-1" }, [
        sectionTitle("Usage (real engine messages)"),
        ui.text("Total: " + fmtCost(total.costUsd) + " · " + fmtTokens(total.tokens) + " tokens · " + (total.requests || 0) + " requests · " + (total.steps || 0) + " steps", { size: 12.5, weight: "medium", lineHeight: 18, color: "text-strong", wrap: true }),
        ...catRows.map((r, i) => ui.text(r, { ...SMALL, key: "cat-" + i })),
        ...agentRows.map((r, i) => ui.text(r, { ...SMALL, key: "agent-" + i })),
        ledger.outcomes && ledger.outcomes.failedAttempts ? ui.text("Outcome dimension: " + ledger.outcomes.failedAttempts + " failed/interrupted session(s), " + fmtCost(ledger.outcomes.failedCostUsd) + " already included in the categories above (not added twice).", SMALL) : null
    ]));

    // Activity
    if (events.length) {
        root.push(ui.col({ key: "run-activity", w: "full", gap: 3, pad: 10, radius: 8, fill: "surface-1" }, [
            sectionTitle("Recent activity"),
            ...events.map((e, i) => ui.text(eventLine(e), { ...SMALL, key: "ev-" + e.seq + "-" + i }))
        ]));
    }

    return ui.col({ key: "team-panel-root", w: "full", h: "full", fill: "bg-base", gap: 10, px: 14, py: 14, scrollY: true }, root);
}

module.exports = { renderRun, renderEmpty, fmtCost, fmtTokens };
