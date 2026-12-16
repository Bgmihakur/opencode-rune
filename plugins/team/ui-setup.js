// Run Setup dialog for Developer + Reviewer (Milestone 2). Model choices, reasoning variants are
// read from the engine model catalog; free models are shown by default and paid models need an
// explicit switch.

const ui = require("@opencode/ui");

const POLICIES = [
    { value: "at_completion", label: "Review at completion" },
    { value: "every_task", label: "Mandatory review after every task" },
    { value: "on_demand", label: "Review on demand" },
    { value: "on_failure", label: "Review only when verification fails" }
];

const TITLE = Object.freeze({ size: 15, weight: "semibold", lineHeight: 21, color: "text-strong" });
const LABEL = Object.freeze({ size: 12, weight: "medium", lineHeight: 17, color: "text-weak" });
const HINT = Object.freeze({ size: 11.5, weight: "regular", lineHeight: 16, color: "text-weak", wrap: true });
const WARN = Object.freeze({ size: 12, weight: "regular", lineHeight: 17, color: "status-warning", wrap: true });
const ERR = Object.freeze({ size: 12, weight: "medium", lineHeight: 17, color: "status-danger", wrap: true });

function modelLabel(m) {
    const provider = m.providerName || m.providerID;
    const tag = m.free ? " · free" : m.paid ? " · paid" : "";
    return m.name + " (" + provider + ")" + tag;
}

function firstFree(models, excludeKey) {
    const f = models.find((m) => m.free && m.enabled !== false && m.key !== excludeKey);
    return f ? f.key : null;
}

function createSetupUi(env) {
    // env: { uiStore, Composer, Dialog, Layout, Toast, Sessions, objectiveEditor, verifyEditor, minutesEditor, modelsChanged, getModels, ensureModels, startRun, changed, isActiveRun, modelName }
    function open(prefill) {
        const run = env.getRun();
        if (run && env.isActive(run)) {
            env.focusRun();
            env.Toast.Info("A team run is already active", "Showing the active run so you can monitor or stop it before starting another.");
            return;
        }
        const text = String(prefill == null ? "" : prefill).trim();
        if (text) env.objectiveEditor.SetText(text);
        const composer = env.Composer && typeof env.Composer.Directory === "function" ? env.Composer.Directory() : "";
        const routed = env.Sessions && typeof env.Sessions.Routed === "function" ? env.Sessions.Routed() : null;
        const workspace = composer || (routed && routed.directory) || "";
        env.ensureModels(false);
        env.Dialog.Open("setup", { workspace, openedAt: Date.now() });
    }

    function render(view, props) {
        const data = props.data || {};
        const workspace = data.workspace || "";
        const models = env.getModels();
        const uiState = env.uiStore.Get() || {};
        const showPaid = uiState.showPaid === true;
        const requireVerify = uiState.requireVerify !== false;
        const composerKey = env.getComposerKey ? env.getComposerKey() : null;
        const composerKnown = composerKey && models.some((m) => m.key === composerKey);
        const preferredDev = composerKnown ? composerKey : null;
        const defaultDev = preferredDev || (models.find((m) => m.free && m.enabled !== false) || models[0] || {}).key || "";
        const defaultRev = firstFree(models, defaultDev) || defaultDev;
        const storedDev = uiState.devModel;
        const storedRev = uiState.revModel;
        const devVal = storedDev && (models.some((m) => m.key === storedDev) || models.length === 0) ? storedDev : defaultDev;
        const revVal = storedRev && (models.some((m) => m.key === storedRev) || models.length === 0) ? storedRev : defaultRev;
        const policyVal = POLICIES.some((p) => p.value === uiState.reviewPolicy) ? uiState.reviewPolicy : "at_completion";
        const version = [
            "setup", data.openedAt || 0, workspace, env.changed.Version(), env.modelsChanged.Version(), env.uiStore.Version(),
            env.objectiveEditor.Version(), env.verifyEditor.Version(), env.minutesEditor.Version()
        ].join(":");
        return view.Memo("arch03-setup", version, () => {
            const objective = env.objectiveEditor.Text().trim();
            const verify = env.verifyEditor.Text().trim();
            const minutesRaw = env.minutesEditor.Text().trim();
            const minutes = Number(minutesRaw);
            const devModel = models.find((m) => m.key === devVal) || null;
            const revModel = models.find((m) => m.key === revVal) || null;
            const errors = [];
            if (!workspace) errors.push("Open a project/session first so the run has a workspace folder.");
            if (!objective) errors.push("Describe the task/objective.");
            if (!devVal || !revVal) errors.push("Choose a model for the developer and the reviewer.");
            if (!models.length) errors.push("Loading the model catalog…");
            if (!(Number.isFinite(minutes) && minutes >= 0.5 && minutes <= 480)) errors.push("Time budget must be between 0.5 and 480 minutes.");
            if (requireVerify && !verify) errors.push("Enter a verification command (for example: python verify.py) or turn off \"Require verification\".");
            const activeRun = env.getRun() && env.isActive(env.getRun());
            if (activeRun) errors.push("A team run is already active. Stop it before starting another.");
            const paidSelected = Boolean((devModel && devModel.paid) || (revModel && revModel.paid));
            const knownCurrent = (m, key) => m || models.length === 0;
            const filterOptions = (currentKey) => models
                .filter((m) => showPaid || m.free || m.key === currentKey)
                .map((m) => ({ value: m.key, label: modelLabel(m) }));
            const devOptions = filterOptions(devVal);
            const revOptions = filterOptions(revVal);
            const canStart = errors.length === 0 && !env.isDriving();

            const setUi = (patch) => env.uiStore.Set({ ...(env.uiStore.Get() || {}), ...patch });
            const onStart = () => {
                if (!canStart) return;
                env.startRun({
                    mode: "reviewer",
                    workspace,
                    objective,
                    verifyCommand: verify,
                    minutes,
                    devModel: devModel ? { providerID: devModel.providerID, id: devModel.id } : null,
                    revModel: revModel ? { providerID: revModel.providerID, id: revModel.id } : null,
                    reviewPolicy: policyVal,
                    requireVerification: requireVerify
                });
            };

            const children = [];
            children.push(ui.text("Developer + Reviewer", TITLE));
            children.push(ui.text("One developer model implements the task in your workspace. An independent, read-only reviewer model inspects the original objective, actual files, diff and trusted verification evidence, requests bounded corrections and must approve the exact revision before completion.", HINT));

            // Workspace + objective
            children.push(ui.col({ key: "setup-ws", w: "full", gap: 4 }, [
                ui.text("Workspace", LABEL),
                ui.text(workspace || "(no workspace folder selected)", { size: 12.5, weight: "regular", lineHeight: 18, color: workspace ? "text-base" : "status-warning", wrap: true, selectable: true, mono: true })
            ]));
            children.push(ui.col({ key: "setup-obj", w: "full", gap: 4 }, [
                ui.text("Objective", LABEL),
                ui.field({ key: "setup-objective", w: "full", label: "Objective", editor: env.objectiveEditor, placeholder: "What should the developer implement? Include requirements and acceptance criteria.", multiline: true, onSubmit: view.Handler(onStart) }),
                ui.text("The reviewer only sees your objective, acceptance criteria, actual changes and verification evidence — never the developer's narrative as evidence.", HINT)
            ]));

            // Models
            const modelKids = [];
            modelKids.push(ui.row({ key: "setup-paid-row", w: "full", align: "center", gap: 8 }, [
                ui.text("Show paid models", { size: 12, weight: "medium", lineHeight: 17, color: "text-base" }),
                ui.spacer(),
                ui.switch({ key: "setup-paid", label: "Show paid models", checked: showPaid, onChange: view.Handler((event) => setUi({ showPaid: event.checked === true })) })
            ]));
            if (!showPaid) modelKids.push(ui.text("Only cost-zero (free) catalog models are shown. Paid models are hidden unless you explicitly enable them.", HINT));
            modelKids.push(ui.col({ key: "setup-dev-model", w: "full", gap: 4 }, [
                ui.text("Developer model (edits the workspace)", LABEL),
                ui.select({ key: "setup-dev-select", w: "full", label: "Developer model", value: devVal, options: devOptions, disabled: !models.length, placeholder: "Choose a model", onChange: view.Handler((event) => setUi({ devModel: event.value })) })
            ]));
            modelKids.push(ui.col({ key: "setup-rev-model", w: "full", gap: 4 }, [
                ui.text("Reviewer model (independent, read-only)", LABEL),
                ui.select({ key: "setup-rev-select", w: "full", label: "Reviewer model", value: revVal, options: revOptions, disabled: !models.length, placeholder: "Choose a model", onChange: view.Handler((event) => setUi({ revModel: event.value })) })
            ]));
            if (devModel && revModel) {
                modelKids.push(ui.text("Developer: " + modelLabel(devModel) + " · Reviewer: " + modelLabel(revModel), HINT));
                if (devVal === revVal) modelKids.push(ui.text("Developer and reviewer use the same model. A different model for the reviewer gives more independent review.", WARN));
                if (paidSelected) modelKids.push(ui.text("A paid model is selected. Real calls may bill your provider account; this is only allowed because you enabled paid models explicitly.", WARN));
            }
            children.push(ui.col({ key: "setup-models", w: "full", gap: 8, pad: 10, radius: 8, fill: "surface-1" }, [ui.text("Models", LABEL), ...modelKids]));

            // Verification + time + policy
            const verifyKids = [];
            verifyKids.push(ui.row({ key: "setup-require-row", w: "full", align: "center", gap: 8 }, [
                ui.text("Require trusted verification to pass", { size: 12, weight: "medium", lineHeight: 17, color: "text-base" }),
                ui.spacer(),
                ui.switch({ key: "setup-require-verify", label: "Require trusted verification to pass", checked: requireVerify, onChange: view.Handler((event) => setUi({ requireVerify: event.checked === true })) })
            ]));
            verifyKids.push(ui.field({ key: "setup-verify", w: "full", label: "Verification command", editor: env.verifyEditor, placeholder: "python verify.py", mono: true, disabled: !requireVerify }));
            verifyKids.push(ui.text("Executed by the coordinator (not the model) in the workspace with secrets stripped from the environment. Reviewer approval is invalid if verification later fails.", HINT));
            children.push(ui.col({ key: "setup-verify-box", w: "full", gap: 6, pad: 10, radius: 8, fill: "surface-1" }, [ui.text("Verification", LABEL), ...verifyKids]));

            children.push(ui.row({ key: "setup-policy-row", w: "full", gap: 10, align: "end", wrap: true }, [
                ui.col({ key: "setup-minutes", gap: 4, minW: 150, grow: 1 }, [
                    ui.text("Time budget (minutes)", LABEL),
                    ui.field({ key: "setup-minutes-field", w: "full", label: "Time budget (minutes)", editor: env.minutesEditor, placeholder: "15", mono: true })
                ]),
                ui.col({ key: "setup-policy", gap: 4, minW: 240, grow: 2 }, [
                    ui.text("Review policy", LABEL),
                    ui.select({ key: "setup-policy-select", w: "full", label: "Review policy", value: policyVal, options: POLICIES, onChange: view.Handler((event) => setUi({ reviewPolicy: event.value })) })
                ])
            ]));

            children.push(ui.col({ key: "setup-disclosure-box", w: "full", gap: 3, pad: 10, radius: 8, fill: "surface-2" }, [
                ui.text("Before you start", LABEL),
                ui.text("This mode edits files directly in your workspace (Solo-style, not isolated). The reviewer is read-only: it cannot edit files, run shell commands, browse the network or spawn agents. Stopping/cancelling interrupts active sessions but does not roll back edits already made. Every run uses real model calls on the selected models.", WARN)
            ]));

            if (errors.length) {
                children.push(ui.col({ key: "setup-errors", w: "full", gap: 2 }, errors.map((e, i) => ui.text("• " + e, { ...ERR, key: "setup-err-" + i }))));
            }
            children.push(ui.row({ key: "setup-buttons", w: "full", gap: 8, justify: "end", pt: 4 }, [
                ui.button({ key: "setup-cancel", text: "Cancel", variant: "ghost", onPress: view.Handler(() => env.Dialog.Close()) }),
                ui.button({ key: "setup-start", text: env.isDriving() ? "Starting…" : "Start run", variant: "primary", disabled: !canStart, onPress: view.Handler(onStart) })
            ]));
            return ui.col({ key: "arch03-setup-root", w: "full", h: "full", gap: 10, scrollY: true, px: 2, pb: 4 }, children);
        });
    }

    return { open, render };
}

module.exports = { createSetupUi, POLICIES, modelLabel };
