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
const VLABEL = {
    not_configured: "Not configured", not_required: "Not required", pending: "Pending", running: "Running",
    passed: "Passed", failed: "Failed", interrupted: "Interrupted", unavailable: "Unavailable"
};
const DECISION_TONE = { PROCEED: "success", COMPLETE: "success", REQUEST_CORRECTION: "warning", REQUEST_EVIDENCE: "warning", REPLAN: "warning", SKIP_UNNECESSARY_WORK: undefined, REQUEST_USER_DECISION: "danger", BLOCKED: "danger" };
const LABEL11 = Object.freeze({ size: 11.5, weight: "semibold", lineHeight: 16, color: "text-muted" });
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
    const roleLine = agent.role === "reviewer" ? "Read-only · independent review" : agent.role === "orchestrator" ? "Read-only · planner & scope supervisor" : "Edit access · direct workspace";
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

function renderOrchestration(run) {
    const o = run.flow && run.flow.orch;
    if (!o || run.mode !== "orchestrator") return null;
    const flowStage = run.flow.stage;
    const kids = [sectionTitle("Orchestration")];
    if (!o.plan) {
        kids.push(ui.text(flowStage === "orch_plan" ? "Orchestrator is analysing the existing code and producing a validated plan…" : "No plan yet.", SMALL));
    } else {
        const plan = o.plan;
        kids.push(ui.text(clip(plan.approach || "", 420), MUTED));
        kids.push(ui.text(
            "Complexity: " + plan.estimatedComplexity + " · tasks: " + plan.tasks.length + " · replans: " + (o.replanCount || 0) +
            " · orchestrator turns: " + (o.orchestratorTurns || 0) + "/" + ((run.config.team.policy && run.config.team.policy.maxOrchestratorIterations) || "?") +
            (o.handoffCount ? " · handoffs " + o.handoffCount + " (~" + o.handoffTokens + " tok)" : ""), SMALL));
        if (plan.requirements && plan.requirements.length) kids.push(ui.text("Requirements: " + plan.requirements.map((r) => "• " + clip(r, 150)).join("  "), SMALL));
        if (plan.existingCapabilities && plan.existingCapabilities.length) kids.push(ui.text("Reused: " + plan.existingCapabilities.map((r) => clip(r, 140)).join("; "), SMALL));
        if (plan.nonGoals && plan.nonGoals.length) kids.push(ui.text("Non-goals: " + plan.nonGoals.map((r) => clip(r, 140)).join("; "), SMALL));
        const st = o.tasksState || {};
        for (const t of plan.tasks) {
            const s = st[t.id] || {};
            const tone = s.status === "completed" ? "success" : s.status === "in_progress" ? "accent" : undefined;
            const tKids = [
                ui.row({ key: "orch-task-head-" + t.id, w: "full", gap: 6, align: "center", wrap: true }, [
                    ui.text(t.id, { size: 11.5, weight: "semibold", lineHeight: 16, color: "text-strong", mono: true }),
                    ui.pill({ key: "orch-task-status-" + t.id, text: s.status || "pending", tone }),
                    t.dependencies && t.dependencies.length ? ui.text("after " + t.dependencies.join(", "), SMALL) : null
                ]),
                ui.text(t.title, { size: 12, weight: "medium", lineHeight: 17, color: "text-base", wrap: true })
            ];
            if (t.expectedFiles && t.expectedFiles.length) tKids.push(ui.text("Files: " + t.expectedFiles.join(", "), SMALL));
            if (s.attempts) tKids.push(ui.text("Attempts: " + s.attempts + " · corrections: " + (s.corrections || 0), SMALL));
            if (s.skipReason) tKids.push(ui.text("Skipped: " + clip(s.skipReason, 220), SMALL));
            kids.push(ui.col({ key: "orch-task-" + t.id, w: "full", gap: 2, pad: 8, radius: 8, fill: "surface-2" }, tKids));
        }
    }
    const decisions = (o.decisions || []).slice(-10);
    if (decisions.length) {
        const rows = decisions.map((d) => ui.col({ key: "orch-dec-" + d.seq, w: "full", gap: 2 }, [
            ui.row({ key: "orch-dec-head-" + d.seq, w: "full", gap: 6, align: "center", wrap: true }, [
                ui.pill({ key: "orch-dec-pill-" + d.seq, text: d.decision, tone: DECISION_TONE[d.decision] }),
                ui.text(d.checkpoint + (d.turnId ? " · " + d.turnId : ""), SMALL)
            ]),
            d.summary ? ui.text(clip(d.summary, 360), MUTED) : null,
            d.reason && d.reason !== d.summary ? ui.text("Reason: " + clip(d.reason, 360), SMALL) : null,
            d.evidence && d.evidence.length ? ui.text("Evidence: " + clip(d.evidence.join(" · "), 500), MONO) : null,
            d.correction && d.correction.instructions ? ui.text("Correction: " + clip(d.correction.instructions, 400), SMALL) : null,
            d.scopeFindings && d.scopeFindings.length ? ui.text("Scope: " + d.scopeFindings.map((f) => f.type + " (" + f.severity + ")" + (f.proposedAlternative ? " → " + clip(f.proposedAlternative, 140) : "")).join(" | "), H(11.5, "regular", "status-warning")) : null
        ]));
        kids.push(ui.col({ key: "orch-decisions", w: "full", gap: 6 }, [ui.text("Checkpoint decisions", LABEL11), ...rows]));
    }
    if (o.pendingScopeFindings && o.pendingScopeFindings.length) {
        const scopeKids = [ui.text("Scope findings requiring correction", LABEL11)];
        o.pendingScopeFindings.forEach((f, i) => {
            scopeKids.push(ui.text("• " + f.type + " [" + f.severity + "]: " + clip((f.evidence || []).join(" "), 260) + (f.proposedAlternative ? " → " + clip(f.proposedAlternative, 200) : ""), { ...H(11.5, "regular", "status-warning"), key: "scope-" + i }));
        });
        kids.push(ui.col({ key: "orch-scope", w: "full", gap: 2 }, scopeKids));
    }
    if (o.userDecision) kids.push(ui.text("User decision requested: " + clip(o.userDecision.question || "", 400) + (o.userDecision.options && o.userDecision.options.length ? " Options: " + o.userDecision.options.join(" / ") : ""), H(12, "medium", "status-warning")));
    return ui.col({ key: "run-orchestration", w: "full", gap: 6, pad: 10, radius: 8, fill: "surface-1" }, kids);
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
        const vStatus = final.verificationStatus || (final.testsPassed === true ? "passed" : final.testsPassed === false ? "failed" : "not_configured");
        const fields = [
            ["Implementation", final.implementationCompleted ? "Completed" : (final.implementationStatus || "Incomplete")],
            ["Review", final.reviewRequired ? (final.reviewApproved === true ? "Approved" : final.reviewCompleted ? "Not approved" : "Pending") : "Not required"],
            ["Verification", VLABEL[vStatus] || vStatus],
            ["Acceptance", final.acceptanceSatisfied ? "Satisfied" : (final.cancelled ? "Cancelled" : "Not satisfied")],
            ["Verified", final.verified === true ? "Yes" : "No"]
        ];
        const pillTone = (v) => /^Passed|^Approved|^Satisfied|^Completed|^Yes$/.test(v) ? "success" : /^Failed|^No$|^Not satisfied|^Not approved|^Unavailable/.test(v) ? "danger" : /^Pending|^Interrupted|^Running|^Not approved/.test(v) ? "warning" : undefined;
        root.push(ui.col({ key: "run-final", w: "full", gap: 4, pad: 10, radius: 8, fill: "surface-1" }, [
            sectionTitle("Outcome"),
            ui.row({ key: "final-pills", w: "full", gap: 6, wrap: true }, fields.map(([k, v]) => ui.pill({
                key: "pill-" + k, text: k + ": " + v, tone: pillTone(v)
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

    // Orchestration (Mode 3): plan, task graph progress, scope findings and checkpoint decisions
    const orchCard = renderOrchestration(run);
    if (orchCard) root.push(orchCard);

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
