// ATH-ELIA-ARCH-03 — Athelia Team plugin (window half). Milestone 2: Developer + Reviewer.
// Thin Rune presentation adapter over the UI-independent execution core in ./core/*.

const plugin = require("@opencode/plugin");
const ui = require("@opencode/ui");
const core = require("./core");
const { createRuneServices } = require("./rune-adapter");
const { createSetupUi, POLICIES } = require("./ui-setup");
const panel = require("./ui-panel");

const TERMINAL = new Set(["completed", "cancelled", "failed", "needs_intervention", "needs_attention", "discarded"]);
const ACTIVE_STATUS = new Set(["starting", "running", "reviewing", "awaiting_review", "paused"]);

function normDir(p) {
    return String(p || "").replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
}

function modelKey(m) {
    return m ? m.providerID + "::" + m.id : "";
}

module.exports = plugin.defineWindow((ctx) => {
    const I18n = ctx.GetService("I18n");
    const Sessions = ctx.GetService("Sessions");
    const Models = ctx.GetService("Models");
    const Layout = ctx.GetService("Layout");
    const System = ctx.GetService("System");
    const Toast = ctx.GetService("Toast");
    const Store = ctx.GetService("Store");
    const Composer = ctx.GetService("Composer");
    const Dialog = ctx.GetService("Dialog");
    const Popover = ctx.GetService("Popover");
    const Theme = ctx.GetService("Theme");
    const Tabs = ctx.GetService("Tabs");
    const svc = createRuneServices(ctx);
    const changed = ctx.CreateSignal();
    const modelsChanged = ctx.CreateSignal();
    const docStore = Store.Value("arch03-doc", null);
    const uiStore = Store.Value("arch03-ui", { mode: "solo", teamId: "dev-reviewer" });
    const objectiveEditor = ctx.CreateEditor("");
    const verifyEditor = ctx.CreateEditor("");
    const minutesEditor = ctx.CreateEditor("15");
    const store = { load: () => docStore.Get(), save: (doc) => { docStore.Set(doc); } };
    const journal = new core.journal.RecoveryJournal(store, { clock: svc.clock });
    let coord = null;
    let driving = false;
    let lastNotified = "";
    let models = [];
    let modelsLoadedAt = 0;
    let modelsLoading = false;

    const initialUi = uiStore.Get() || {};
    if (!verifyEditor.Text() && initialUi.verifyDefault) verifyEditor.SetText(initialUi.verifyDefault);
    if (!minutesEditor.Text()) minutesEditor.SetText("15");

    function getRun() {
        const doc = docStore.Get();
        return doc && doc.run ? doc.run : null;
    }
    function isActive(run) {
        return Boolean(run && ACTIVE_STATUS.has(run.status));
    }
    function isDriving() {
        return driving;
    }
    function modelName(providerID, modelID, variant) {
        let name = modelID;
        try {
            const info = Models.Get(providerID, modelID);
            if (info && info.modelName) name = info.modelName;
        } catch { /* ignore */ }
        if (variant && variant !== "default") return name + " · " + variant;
        return name;
    }
    function getComposerModel() {
        try {
            const m = Composer.Model();
            if (!m) return null;
            const ref = { providerID: m.providerId, id: m.modelId };
            if (m.variant && m.variant !== "default") ref.variant = m.variant;
            return ref;
        } catch { return null; }
    }
    function getComposerKey() {
        const m = getComposerModel();
        return m ? modelKey(m) : null;
    }

    function notifyTerminal(run) {
        if (!run || !TERMINAL.has(run.status)) return;
        const stamp = run.runId + ":" + run.status;
        if (stamp === lastNotified) return;
        lastNotified = stamp;
        const fin = run.final || {};
        try {
            if (run.status === "completed") {
                if (fin.verified === true) Toast.Success("Team run: completed and verified", "Trusted verification passed and, where required, the independent reviewer approved the exact revision.");
                else Toast.Info("Team run: completed (not independently verified)", (fin.verifiedNote || "The run was accepted under policy without qualifying verification evidence.") + " Open the Team panel for the exact statuses.");
            } else if (run.status === "cancelled") {
                Toast.Info("Team run: cancelled", "Active sessions were interrupted. Edits already written to the workspace remain.");
            } else if (run.status === "failed") {
                Toast.Error("Team run: failed", run.stopReason || "The run failed.");
            } else {
                Toast.Error("Team run: needs attention", run.stopReason || run.error || "Open the Team panel to review what is unresolved.");
            }
        } catch { /* ignore */ }
    }

    function makeCoordinator(extra) {
        const opts = extra || {};
        return new core.coordinator.TeamCoordinator({
            client: new core.session.OpenCodeClient(svc.request),
            workspace: svc.workspace,
            verification: new core.verification.VerificationAdapter(svc.platform),
            journal,
            clock: svc.clock,
            owner: opts.owner || core.util.makeId("win"),
            pollMs: opts.pollMs || 450,
            maxPollMs: opts.maxPollMs || 900,
            graceMs: 6000,
            turnTimeoutMs: 180000,
            logger: svc.logger,
            onStateChange: (run) => {
                svc.syncTeamSessions(run);
                changed.Fire();
                notifyTerminal(run);
            }
        });
    }

    function drive(c, fn) {
        if (driving) return;
        driving = true;
        changed.Fire();
        task.spawn(async () => {
            try {
                const res = await fn();
                if (res && res.code === "stale_lease") Toast.Info("Run recovered by another window", "This window stopped driving the run to avoid duplicate execution.");
            } catch (err) {
                try { Toast.Error("Team run error", String(err && err.message ? err.message : err)); } catch { /* ignore */ }
            } finally {
                driving = false;
                changed.Fire();
            }
        });
    }

    function selectSolo(silent) {
        uiStore.Set({ ...(uiStore.Get() || {}), mode: "solo" });
        changed.Fire();
        if (!silent) {
            const run = getRun();
            if (run && isActive(run)) Toast.Info("Solo selected for new prompts", "An active team run keeps running until you stop it in the Team panel.");
            else Toast.Info("Solo mode", "Standard Athelia behavior. No team sessions or extra model calls are created.");
        }
    }

    const setup = createSetupUi({
        I18n, Composer, Dialog, Layout, Toast, Sessions,
        uiStore, objectiveEditor, verifyEditor, minutesEditor,
        changed, modelsChanged, isDriving, isActive, getRun, modelName: modelName,
        getModels: () => models,
        getComposerKey,
        ensureModels: (force) => ensureModels(force),
        startRun: (input) => startRun(input),
        focusRun: () => focusRun()
    });

    function openSetup(prefill, setupMode) {
        setup.open(prefill, setupMode);
    }

    async function ensureModels(force) {
        if (modelsLoading) return;
        if (!force && models.length && Date.now() - modelsLoadedAt < 60000) return;
        modelsLoading = true;
        task.spawn(async () => {
            try {
                const res = await svc.request("GET", "/api/model");
                const raw = res && res.ok ? res.json : null;
                const list = raw && Array.isArray(raw.data) ? raw.data : Array.isArray(raw) ? raw : [];
                const out = [];
                for (const m of list) {
                    if (!m || !m.providerID || !m.id) continue;
                    const costs = Array.isArray(m.cost) ? m.cost : [];
                    const priced = costs.some((c) => c && ((Number(c.input) || 0) > 0 || (Number(c.output) || 0) > 0));
                    const free = !priced;
                    out.push({
                        key: m.providerID + "::" + m.id, providerID: m.providerID, id: m.id,
                        name: m.name || m.id, providerName: Models.Get(m.providerID, m.id).providerName || m.providerID,
                        paid: !free, free, enabled: m.enabled !== false, variants: Array.isArray(m.variants) ? m.variants : []
                    });
                }
                out.sort((a, b) => (Number(b.free) - Number(a.free)) || String(a.name).localeCompare(String(b.name)));
                if (out.length) { models = out; modelsLoadedAt = Date.now(); }
            } catch (err) {
                svc.logger("model catalog fetch failed", String(err && err.message ? err.message : err));
            } finally {
                if (!models.length) {
                    try {
                        const fallback = Models.List() || [];
                        models = fallback.filter((m) => m && m.providerId && m.modelId).map((m) => ({
                            key: m.providerId + "::" + m.modelId, providerID: m.providerId, id: m.modelId, name: m.name || m.modelId,
                            providerName: m.providerName || m.providerId, paid: Boolean(m.paid), free: Boolean(m.free) || !m.paid, enabled: true, variants: []
                        }));
                        models.sort((a, b) => (Number(b.free) - Number(a.free)) || String(a.name).localeCompare(String(b.name)));
                    } catch { /* ignore */ }
                }
                modelsLoading = false;
                modelsLoadedAt = Date.now();
                modelsChanged.Fire();
                changed.Fire();
            }
        });
    }

    async function startRun(input) {
        if (driving) { Toast.Info("A team run is already active"); return; }
        const existing = getRun();
        if (existing && isActive(existing)) { Toast.Error("A team run is already active", "Stop it before starting another."); return; }
        const setupMode = input.mode === "orchestrator" || input.mode === "orch-reviewer" ? input.mode : "reviewer";
        const runMode = setupMode === "reviewer" ? "reviewer" : "orchestrator";
        const presetId = setupMode === "reviewer" ? "dev-reviewer" : setupMode === "orch-reviewer" ? "orch-dev-reviewer" : "orch-dev";
        const preset = core.teamConfig.presetById(presetId);
        const team = core.teamConfig.normalizeTeam(preset);
        const dev = team.agents.find((a) => a.role === "developer");
        const rev = team.agents.find((a) => a.role === "reviewer");
        const orc = team.agents.find((a) => a.role === "orchestrator");
        if (dev) dev.model = input.devModel;
        if (rev) rev.model = input.revModel;
        if (orc) orc.model = input.orchModel;
        team.verifyCommand = input.verifyCommand;
        team.policy.reviewPolicy = runMode === "reviewer" ? input.reviewPolicy : "at_completion";
        team.policy.requireVerification = input.requireVerification !== false;
        team.policy.maxReviewRounds = 2;
        if (runMode === "orchestrator") team.policy.maxOrchestratorIterations = setupMode === "orch-reviewer" ? 8 : 6;
        const c = makeCoordinator({});
        try {
            await c.start({
                mode: runMode,
                team,
                objective: input.objective,
                workspace: input.workspace,
                verifyCommand: input.verifyCommand,
                deadlineSec: Math.round(input.minutes * 60),
                composerModel: getComposerModel()
            });
        } catch (err) {
            Toast.Error("Cannot start run", String(err && err.message ? err.message : err));
            return;
        }
        coord = c;
        const cur = uiStore.Get() || {};
        uiStore.Set({
            ...cur, mode: runMode, setupMode, teamId: presetId, reviewPolicy: input.reviewPolicy,
            requireVerify: input.requireVerification !== false, verifyDefault: input.verifyCommand,
            devModel: modelKey(input.devModel), revModel: input.revModel ? modelKey(input.revModel) : cur.revModel,
            orchModel: input.orchModel ? modelKey(input.orchModel) : cur.orchModel
        });
        objectiveEditor.SetText("");
        minutesEditor.SetText(String(input.minutes));
        Dialog.Close();
        changed.Fire();
        focusRun();
        drive(c, () => c.execute());
    }

    async function claimExisting() {
        const run = getRun();
        if (!run) throw new Error("No run found.");
        if (coord && coord.run && coord.run.runId === run.runId && coord.run.lease && coord.run.lease.owner === coord.owner) return coord;
        const c = makeCoordinator({});
        await c.resume({ takeover: true });
        coord = c;
        return c;
    }

    function stopRun() {
        task.spawn(async () => {
            try {
                const run = getRun();
                if (!run || TERMINAL.has(run.status)) return;
                let c = coord;
                if (!c || !c.run || c.run.runId !== run.runId) c = await claimExisting();
                await c.cancel("user_cancelled");
                if (!driving) changed.Fire();
            } catch (err) {
                Toast.Error("Could not stop run", String(err && err.message ? err.message : err));
            }
        });
    }

    function requestReviewNow() {
        if (driving) return;
        const run = getRun();
        if (!run) return;
        if (coord && coord.run && coord.run.runId === run.runId) {
            drive(coord, () => coord.requestReview());
            return;
        }
        task.spawn(async () => {
            try {
                const c = await claimExisting();
                drive(c, () => c.requestReview());
            } catch (err) {
                Toast.Error("Could not start review", String(err && err.message ? err.message : err));
            }
        });
    }

    function resumeRun() {
        if (driving) return;
        const run = getRun();
        if (!run || TERMINAL.has(run.status)) return;
        task.spawn(async () => {
            try {
                const c = await claimExisting();
                drive(c, () => c.execute());
            } catch (err) {
                Toast.Error("Could not resume run", String(err && err.message ? err.message : err));
            }
        });
    }

    function openSession(sessionId) {
        try {
            if (Tabs && typeof Tabs.Open === "function") Tabs.Open({ sessionId, focus: true });
        } catch (err) {
            Toast.Info("Agent session", sessionId);
        }
    }

    // Panels live in a session's side region (never on the Home draft). Open the developer session
    // tab and the Team dashboard there so the user sees live progress, findings and the final gate.
    function openDashboard(sessionId) {
        const run = getRun();
        const sessions = (run && run.sessions) || {};
        const sid = sessionId || (sessions.developer && sessions.developer.sessionId) || (sessions.reviewer && sessions.reviewer.sessionId) || null;
        if (!sid) return false;
        try {
            Layout.OpenPanel("dashboard", { sessionId: sid });
            return true;
        } catch (err) {
            svc.logger("openDashboard failed", String(err && err.message ? err.message : err));
            return false;
        }
    }

    function focusRun() {
        const run = getRun();
        const sessions = (run && run.sessions) || {};
        const sid = (sessions.developer && sessions.developer.sessionId) || (sessions.reviewer && sessions.reviewer.sessionId) || null;
        if (sid) {
            openSession(sid);
            openDashboard(sid);
            return;
        }
        // The coordinator creates both engine sessions at the start of execute(); wait briefly for it.
        let tries = 0;
        const tick = () => {
            tries += 1;
            const r = getRun();
            const s = (r && r.sessions) || {};
            const id = (s.developer && s.developer.sessionId) || (s.reviewer && s.reviewer.sessionId) || null;
            if (id) {
                openSession(id);
                openDashboard(id);
                return;
            }
            if (tries < 50) { try { task.delay(0.2, tick); } catch { /* ignore */ } }
        };
        try { task.delay(0.15, tick); } catch { /* ignore */ }
    }

    // Auto-resume an interrupted coordinator only after its lease has expired (never races an active window).
    function maybeResumeOnLoad() {
        const run = getRun();
        if (!run || TERMINAL.has(run.status) || run.status === "awaiting_review" || run.status === "paused") return;
        const lease = run.lease || {};
        if (lease.expiresAt && lease.expiresAt > Date.now()) return;
        const c = makeCoordinator({});
        task.spawn(async () => {
            try {
                const claimed = await c.resume({ takeover: false });
                if (claimed) {
                    coord = c;
                    drive(c, () => c.execute());
                }
            } catch (err) {
                if (!(err && err.code === "lease_held")) svc.logger("resume on load failed", String(err && err.message ? err.message : err));
            }
        });
    }

    const panelEnv = {
        I18n, Theme, changed, docStore, modelName, modelLabel: modelName, openSession,
        getRun, isActive, isDriving,
        actions: {
            openSetup: (prefill, mode) => openSetup(prefill || "", mode),
            selectSolo: () => selectSolo(false),
            stopRun: () => stopRun(),
            requestReview: () => requestReviewNow(),
            resumeRun: () => resumeRun()
        }
    };

    // ------------------------------------------------------------------ contribution: Team panel
    function runModeTitle() {
        const r = getRun();
        if (!r) return "Team run";
        if (r.mode === "orchestrator") {
            const hasReviewer = Boolean(r.config && r.config.team && r.config.team.agents && r.config.team.agents.some((a) => a.role === "reviewer"));
            return hasReviewer ? "Orchestrator + Team" : "Orchestrator + Developer";
        }
        return "Developer + Reviewer";
    }

    ctx.AddPanel({
        id: "dashboard",
        title: "Team run",
        tabTitle: () => runModeTitle(),
        description: "Team runs: plans, scope findings, review findings, verification evidence and usage",
        icon: "review",
        order: 40,
        width: 500,
        mobile: { title: "Review", order: 40, kind: "drawer", icon: "review" },
        render: (view, props) => {
            const version = [docStore.Version(), changed.Version(), Theme.Current().id, Theme.IsDark(), I18n.Locale().id, props.sessionId || "", props.placement || ""].join(":");
            return view.Memo("arch03-team-panel", version, () => {
                const run = getRun();
                return run ? panel.renderRun(panelEnv, view, run) : panel.renderEmpty(panelEnv, view);
            });
        }
    });

    // ------------------------------------------------------------------ contribution: setup dialog
    ctx.AddDialog({
        id: "setup",
        title: "Team run — New run",
        size: "large",
        layer: "standard",
        render: (view, props) => setup.render(view, props)
    });

    // ------------------------------------------------------------------ contribution: slash commands
    ctx.AddCommand({
        id: "reviewer",
        title: "Developer + Reviewer: Start a reviewed run…",
        description: "One developer model implements; an independent read-only reviewer model inspects real files and verification evidence",
        keywords: "review reviewer developer team model slash",
        order: 40,
        section: "session",
        slash: { name: "reviewer", arguments: true },
        requiresSession: false,
        run: (input) => {
            try { Popover.Close(); } catch { /* ignore */ }
            openSetup(input || "");
            return null;
        }
    });

    ctx.AddCommand({
        id: "solo",
        title: "Execution mode: Solo",
        description: "Standard Athelia behavior — one model, no team sessions, no extra calls",
        keywords: "solo single default mode",
        order: 41,
        section: "session",
        slash: { name: "solo" },
        requiresSession: false,
        run: () => {
            try { Popover.Close(); } catch { /* ignore */ }
            selectSolo(false);
            return null;
        }
    });

    ctx.AddCommand({
        id: "orchestrator",
        title: "Orchestrator + Developer: Start a supervised run…",
        description: "A read-only orchestrator plans, guards scope against over-engineering and evaluates evidence while a developer implements",
        keywords: "orchestrate orchestrator supervisor plan scope developer team",
        order: 42,
        section: "session",
        slash: { name: "orchestrator", arguments: true },
        requiresSession: false,
        run: (input) => {
            try { Popover.Close(); } catch { /* ignore */ }
            openSetup(input || "", "orchestrator");
            return null;
        }
    });

    // ------------------------------------------------------------------ contribution: execution-mode pill
    function matchingRun(directory) {
        const run = getRun();
        if (!run) return null;
        if (!directory) return run;
        return normDir(run.workspace) === normDir(directory) ? run : null;
    }

    ctx.AddComposerPill({
        id: "team-mode",
        order: 5,
        show: (props) => {
            const run = matchingRun(props && props.directory);
            const uiState = uiStore.Get() || {};
            if (run) {
                const status = run.status;
                const pre = run.mode === "orchestrator" ? "Orch" : "Review";
                const what = run.mode === "orchestrator" ? "Orchestrator run" : "Developer + Reviewer run";
                if (status === "awaiting_review") return { label: pre + " · review pending", icon: "review", tone: "warning", title: what + " awaiting manual review" };
                if (status === "needs_intervention" || status === "needs_attention") return { label: pre + " · needs attention", icon: "review", tone: "danger", title: what + " needs attention" };
                if (status === "completed") return { label: run.final && run.final.verified === true ? pre + " · verified" : pre + " · completed", icon: "review", tone: run.final && run.final.verified === true ? "success" : "warning", title: what + " completed" + (run.final && run.final.verified === true ? " and verified" : " (not independently verified)") };
                if (status === "cancelled") return { label: pre + " · cancelled", icon: "review", tone: "warning", title: what + " cancelled" };
                if (status === "failed") return { label: pre + " · failed", icon: "review", tone: "danger", title: what + " failed" };
                if (status === "paused") return { label: pre + " paused", icon: "review", tone: "warning", title: what + " paused" };
                return { label: pre + " · running", icon: "review", tone: "accent", title: what + " in progress" };
            }
            if (uiState.mode === "orchestrator") return { label: "Orchestrator + Developer", icon: "review", tone: "accent", title: "Execution mode: Orchestrator + Developer (no active run in this workspace)" };
            if (uiState.mode === "reviewer") return { label: "Developer + Reviewer", icon: "review", tone: "accent", title: "Execution mode: Developer + Reviewer (no active run in this workspace)" };
            return { label: "Solo", icon: "review", title: "Execution mode: Solo" };
        },
        renderMenu: (view, props) => {
            const version = [docStore.Version(), changed.Version(), uiStore.Version(), Theme.Current().id, I18n.Locale().id, props.sessionId || "", props.directory || ""].join(":");
            return view.Memo("arch03-team-pill-menu", version, () => {
                const run = matchingRun(props && props.directory);
                const uiState = uiStore.Get() || {};
                const selectedMode = run && isActive(run) ? "run" : uiState.mode === "orchestrator" ? "orchestrator" : uiState.mode === "reviewer" ? "reviewer" : "solo";
                const kids = [];
                kids.push(ui.text("Execution mode", { key: "pm-title", size: 13, weight: "semibold", lineHeight: 18, color: "text-strong" }));
                kids.push(ui.text("Solo is the default. Team modes add real model calls and are never started by accident.", { key: "pm-desc", size: 11.5, weight: "regular", lineHeight: 16, color: "text-weak", wrap: true }));
                kids.push(ui.button({
                    key: "pm-solo", text: (selectedMode === "solo" ? "✓ " : "") + "Solo — standard single-model Athelia", variant: selectedMode === "solo" ? "primary" : "ghost", size: "small", w: "full",
                    onPress: view.Handler(() => { Popover.Close(); selectSolo(false); })
                }));
                kids.push(ui.button({
                    key: "pm-review", text: (selectedMode === "reviewer" ? "✓ " : "") + "Developer + Reviewer…", variant: selectedMode === "reviewer" ? "primary" : "ghost", size: "small", w: "full",
                    onPress: view.Handler(() => { Popover.Close(); openSetup("", "reviewer"); })
                }));
                kids.push(ui.button({
                    key: "pm-orch", text: (selectedMode === "orchestrator" ? "✓ " : "") + "Orchestrator + Developer…", variant: selectedMode === "orchestrator" ? "primary" : "ghost", size: "small", w: "full",
                    onPress: view.Handler(() => { Popover.Close(); openSetup("", "orchestrator"); })
                }));
                kids.push(ui.button({
                    key: "pm-orch-rev", text: "Orchestrator + Developer + Reviewer…", variant: "ghost", size: "small", w: "full",
                    onPress: view.Handler(() => { Popover.Close(); openSetup("", "orch-reviewer"); })
                }));
                kids.push(ui.button({
                    key: "pm-team", text: "Multi-Agent Team — next milestone", variant: "ghost", size: "small", w: "full", disabled: true,
                    onPress: view.Handler(() => {})
                }));
                kids.push(ui.text("Multi-Agent Team (parallel isolated work + explicit Apply) is not available yet; it unlocks after the next milestone is reviewed.", { key: "pm-next", size: 11, weight: "regular", lineHeight: 15, color: "text-weak", wrap: true }));
                if (run) {
                    const label = run.status === "completed" ? (run.final && run.final.verified === true ? "Completed · verified" : "Completed · not verified") : run.status.replace(/_/g, " ");
                    kids.push(ui.text("Current run: " + label + (run.stopReason ? " (" + run.stopReason + ")" : ""), { key: "pm-run", size: 11.5, weight: "medium", lineHeight: 16, color: "text-base", wrap: true }));
                    kids.push(ui.button({ key: "pm-open", text: "Open Team panel", variant: "outline", size: "small", w: "full", onPress: view.Handler(() => { Popover.Close(); if (!openDashboard(props && props.sessionId)) { focusRun(); } }) }));
                    if (isActive(run) && !isDriving()) {
                        kids.push(ui.button({ key: "pm-stop", text: "Stop run", variant: "danger", size: "small", w: "full", onPress: view.Handler(() => { Popover.Close(); stopRun(); }) }));
                    }
                    if (run.status === "awaiting_review" && !isDriving()) {
                        kids.push(ui.button({ key: "pm-review-now", text: "Run review", variant: "primary", size: "small", w: "full", onPress: view.Handler(() => { Popover.Close(); requestReviewNow(); }) }));
                    }
                }
                return ui.col({ key: "arch03-pill-menu", w: "full", gap: 8, pad: 2 }, kids);
            });
        }
    });

    maybeResumeOnLoad();
});
