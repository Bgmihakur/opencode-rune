// Team configuration: roles, presets, normalization and validation. Pure data + functions.

const { clone, normalizeIdPart, sha256Hex } = require("./util");

const ROLES = {
    orchestrator: { label: "Orchestrator", readOnly: true, category: "orchestration", description: "Plans, delegates, reviews evidence at checkpoints and decides next steps." },
    developer: { label: "Developer", readOnly: false, category: "implementation", description: "Implements assigned work with tools and reports evidence." },
    reviewer: { label: "Reviewer", readOnly: true, category: "review", description: "Independently inspects requirements, changes and evidence; never edits." },
    architect: { label: "Architect", readOnly: true, category: "research", description: "Inspects the repository, defines interfaces and records architectural decisions." },
    researcher: { label: "Researcher", readOnly: true, category: "research", description: "Investigates the codebase or sources and returns findings with evidence." },
    tester: { label: "Tester", readOnly: false, category: "testing", description: "Adds or runs tests and reports objective results." },
    integrator: { label: "Integrator", readOnly: false, category: "integration", description: "Resolves integration conflicts and consolidates changes." },
    critic: { label: "Critic", readOnly: true, category: "review", description: "Challenges assumptions, scope and quality of proposals." },
    custom: { label: "Custom", readOnly: false, category: "implementation", description: "A user-defined role." }
};

const ROLE_IDS = Object.keys(ROLES);
const REVIEW_POLICIES = ["at_completion", "every_task", "at_milestones", "on_demand", "on_failure"];
const REVIEW_POLICY_LABELS = {
    on_demand: "Review on demand",
    at_completion: "Review at completion",
    at_milestones: "Review at milestones",
    every_task: "Mandatory review after every task",
    on_failure: "Review only when verification fails"
};
const SEVERITIES = ["critical", "high", "medium", "low", "suggestion"];
const BLOCKING_DEFAULT = ["critical", "high", "medium"];
const MODES = ["solo", "reviewer", "orchestrator", "team"];
const SANDBOX_EXCLUDES_DEFAULT = [".git", "node_modules", ".venv", "venv", "__pycache__", "target", ".athelia", ".ief", ".rpi"];

function agent(over) {
    const role = over.role || "developer";
    const readOnly = ROLES[role] ? ROLES[role].readOnly : false;
    return {
        id: over.id,
        name: over.name || (ROLES[role] ? ROLES[role].label : role),
        role,
        responsibility: over.responsibility || (ROLES[role] ? ROLES[role].description : ""),
        instructions: over.instructions || "",
        model: over.model || null,
        access: {
            workspace: readOnly ? "read" : (over.workspace || "edit"),
            network: Boolean(over.network),
            approval: over.approval || "inherit"
        },
        budget: { maxCostUsd: 0, maxTokens: 0, maxSteps: over.maxSteps || 16, maxRequests: 0, ...(over.budget || {}) },
        communication: { enabled: true, canBroadcast: false, ...(over.communication || {}) }
    };
}

function policy(over) {
    return {
        maxConcurrentAgents: 3,
        maxTasks: 8,
        maxReviewRounds: 2,
        maxOrchestratorIterations: 4,
        maxReplans: 2,
        maxTaskCorrections: 2,
        maxCommunicationTurns: 8,
        reviewPolicy: "at_completion",
        reviewBarrier: "task",
        blockingSeverities: BLOCKING_DEFAULT.slice(),
        requireVerification: true,
        adaptiveTasks: false,
        teamBudget: { maxCostUsd: 0, maxTokens: 0, maxRequests: 0 },
        ...(over || {})
    };
}

const PRESETS = [
    {
        id: "solo", name: "Solo", description: "The existing single-model Athelia experience. No team calls, no snapshots, no overhead.", preset: "solo",
        agents: [], policy: policy(), verifyCommand: ""
    },
    {
        id: "dev-reviewer", name: "Developer + Reviewer", description: "One developer implements; an independently configured reviewer inspects the real changes and evidence, requests corrections and approves.", preset: "dev-reviewer",
        agents: [
            agent({ id: "developer", role: "developer", name: "Developer", responsibility: "Implements the requested change in the workspace and reports evidence.", maxSteps: 20 }),
            agent({ id: "reviewer", role: "reviewer", name: "Reviewer", responsibility: "Independently reviews requirements, diffs, source and verification evidence; never edits." })
        ],
        policy: policy({ reviewPolicy: "at_completion", maxReviewRounds: 2 }),
        verifyCommand: ""
    },
    {
        id: "orch-dev", name: "Orchestrator + Developer", description: "A read-only orchestrator plans, guards scope and evaluates evidence at checkpoints while a developer implements.", preset: "orch-dev",
        agents: [
            agent({ id: "orchestrator", role: "orchestrator", name: "Orchestrator", responsibility: "Understands the objective, chooses the smallest sound approach, directs the developer and evaluates evidence at checkpoints.", maxSteps: 12 }),
            agent({ id: "developer", role: "developer", name: "Developer", responsibility: "Implements the orchestrator's instructions in the workspace and reports evidence.", maxSteps: 20 })
        ],
        policy: policy({ reviewPolicy: "at_completion", maxReviewRounds: 1, maxOrchestratorIterations: 6 }),
        verifyCommand: ""
    },
    {
        id: "orch-dev-reviewer", name: "Orchestrator + Developer + Reviewer", description: "A read-only orchestrator plans and supervises scope, a developer implements, and an independent read-only reviewer must clear the final revision.", preset: "orch-dev-reviewer",
        agents: [
            agent({ id: "orchestrator", role: "orchestrator", name: "Orchestrator", responsibility: "Understands the objective, chooses the smallest sound approach, directs the developer and evaluates evidence at checkpoints.", maxSteps: 12 }),
            agent({ id: "developer", role: "developer", name: "Developer", responsibility: "Implements the orchestrator's instructions in the workspace and reports evidence.", maxSteps: 20 }),
            agent({ id: "reviewer", role: "reviewer", name: "Reviewer", responsibility: "Independently reviews requirements, diffs, source and verification evidence; never edits." })
        ],
        policy: policy({ reviewPolicy: "at_completion", maxReviewRounds: 2, maxOrchestratorIterations: 8 }),
        verifyCommand: ""
    },
    {
        id: "architecture-team", name: "Architecture Team", description: "Orchestrator, read-only architect, two developers and an independent reviewer.", preset: "architecture-team",
        agents: [
            agent({ id: "orchestrator", role: "orchestrator", name: "Orchestrator", responsibility: "Decomposes work, defines interfaces with the architect and evaluates integration evidence." }),
            agent({ id: "architect", role: "architect", name: "Architect", responsibility: "Inspects existing architecture and defines interface contracts before implementation.", maxSteps: 12 }),
            agent({ id: "developer-a", role: "developer", name: "Developer A", responsibility: "Implements backend or core modules assigned by the orchestrator.", maxSteps: 20 }),
            agent({ id: "developer-b", role: "developer", name: "Developer B", responsibility: "Implements complementary modules or tests assigned by the orchestrator.", maxSteps: 20 }),
            agent({ id: "reviewer", role: "reviewer", name: "Reviewer", responsibility: "Independently reviews integrated changes and verification evidence; never edits." })
        ],
        policy: policy({ reviewPolicy: "at_completion", maxReviewRounds: 2, reviewBarrier: "task" }),
        verifyCommand: ""
    },
    {
        id: "fullstack-team", name: "Full-Stack Team", description: "Orchestrator, frontend and backend developers, tester, integrator and reviewer.", preset: "fullstack-team",
        agents: [
            agent({ id: "orchestrator", role: "orchestrator", name: "Orchestrator", responsibility: "Plans the feature, coordinates interface contracts and evaluates evidence." }),
            agent({ id: "developer-frontend", role: "developer", name: "Frontend Developer", responsibility: "Implements frontend or client-side work.", maxSteps: 20 }),
            agent({ id: "developer-backend", role: "developer", name: "Backend Developer", responsibility: "Implements backend or data work.", maxSteps: 20 }),
            agent({ id: "tester", role: "tester", name: "Tester", responsibility: "Writes and runs tests for the integrated behavior.", maxSteps: 16 }),
            agent({ id: "integrator", role: "integrator", name: "Integrator", responsibility: "Resolves integration conflicts and consolidates changes.", maxSteps: 16 }),
            agent({ id: "reviewer", role: "reviewer", name: "Reviewer", responsibility: "Independently reviews requirements, integrated changes and verification evidence." })
        ],
        policy: policy({ reviewPolicy: "at_completion", maxReviewRounds: 2 }),
        verifyCommand: ""
    },
    {
        id: "debugging-team", name: "Debugging Team", description: "Orchestrator, read-only investigator, developer, tester and reviewer.", preset: "debugging-team",
        agents: [
            agent({ id: "orchestrator", role: "orchestrator", name: "Orchestrator", responsibility: "Frames hypotheses, coordinates investigation and evaluates fixes." }),
            agent({ id: "investigator", role: "researcher", name: "Investigator", responsibility: "Reads code, logs and tests to locate the root cause with evidence.", maxSteps: 14 }),
            agent({ id: "developer", role: "developer", name: "Developer", responsibility: "Implements the smallest correct fix.", maxSteps: 20 }),
            agent({ id: "tester", role: "tester", name: "Tester", responsibility: "Reproduces the bug and verifies the fix with tests.", maxSteps: 14 }),
            agent({ id: "reviewer", role: "reviewer", name: "Reviewer", responsibility: "Independently reviews the fix and evidence." })
        ],
        policy: policy({ reviewPolicy: "at_completion", maxReviewRounds: 2 }),
        verifyCommand: ""
    },
    {
        id: "research-team", name: "Research Team", description: "Orchestrator, two read-only researchers and a critic for analysis without edits.", preset: "research-team",
        agents: [
            agent({ id: "orchestrator", role: "orchestrator", name: "Orchestrator", responsibility: "Frames questions, assigns research and synthesizes evidence-based conclusions." }),
            agent({ id: "researcher-a", role: "researcher", name: "Researcher A", responsibility: "Investigates the first angle and returns evidence-backed findings.", maxSteps: 14 }),
            agent({ id: "researcher-b", role: "researcher", name: "Researcher B", responsibility: "Investigates an independent angle and challenges assumptions.", maxSteps: 14 }),
            agent({ id: "critic", role: "critic", name: "Critic", responsibility: "Challenges evidence quality, contradictions and missing perspectives." })
        ],
        policy: policy({ reviewPolicy: "at_completion", maxReviewRounds: 1, requireVerification: false }),
        verifyCommand: ""
    },
    {
        id: "custom-team", name: "Custom Team", description: "A starting scaffold (orchestrator, developer, reviewer) you can freely customize into any team.", preset: "custom-team",
        agents: [
            agent({ id: "orchestrator", role: "orchestrator", name: "Orchestrator" }),
            agent({ id: "developer", role: "developer", name: "Developer" }),
            agent({ id: "reviewer", role: "reviewer", name: "Reviewer" })
        ],
        policy: policy({ reviewPolicy: "at_completion", maxReviewRounds: 2 }),
        verifyCommand: ""
    }
];

function presetById(id) {
    const found = PRESETS.find((p) => p.id === id);
    return found ? clone(found) : null;
}

function presets() {
    return PRESETS.map((p) => clone(p));
}

function toInt(v, fallback, min, max) {
    const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v;
    if (typeof n !== "number" || !Number.isFinite(n)) return fallback;
    const r = Math.round(n);
    return Math.max(min, Math.min(max, r));
}

function toNum(v, fallback, min) {
    const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v;
    if (typeof n !== "number" || !Number.isFinite(n)) return fallback;
    return Math.max(min, n);
}

function normalizeModel(m) {
    if (!m || typeof m !== "object") return null;
    const providerID = String(m.providerID || "").trim();
    const id = String(m.id || m.modelID || "").trim();
    if (!providerID || !id) return null;
    const out = { providerID, id };
    const variant = m.variant == null ? "" : String(m.variant).trim();
    if (variant && variant !== "default") out.variant = variant;
    return out;
}

function normalizeAgent(raw, index) {
    const role = ROLE_IDS.includes(raw && raw.role) ? raw.role : "custom";
    const meta = ROLES[role];
    const fallbackName = raw && raw.name ? String(raw.name).trim() : meta.label + (role === "custom" ? " " + (index + 1) : "");
    const name = fallbackName || meta.label;
    const baseId = raw && raw.id ? raw.id : normalizeIdPart(role === "developer" ? "developer-" + (index + 1) : role);
    const access = (raw && raw.access) || {};
    const budget = (raw && raw.budget) || {};
    const comm = (raw && raw.communication) || {};
    return {
        id: String(baseId),
        name,
        role,
        responsibility: raw && raw.responsibility != null ? String(raw.responsibility) : meta.description,
        instructions: raw && raw.instructions != null ? String(raw.instructions) : "",
        model: normalizeModel(raw && raw.model),
        access: {
            // Preserve an explicit edit request on a read-only role so validation rejects it visibly
            // instead of silently coercing; preset builders never request edit for read-only roles.
            workspace: access.workspace === "edit" ? "edit" : "read",
            network: Boolean(access.network),
            approval: ["inherit", "ask", "never"].includes(access.approval) ? access.approval : "inherit"
        },
        budget: {
            maxCostUsd: toNum(budget.maxCostUsd, 0, 0),
            maxTokens: toInt(budget.maxTokens, 0, 0, 1e12),
            maxSteps: toInt(budget.maxSteps, 16, 1, 200),
            maxRequests: toInt(budget.maxRequests, 0, 0, 100000)
        },
        communication: {
            enabled: comm.enabled !== false,
            canBroadcast: Boolean(comm.canBroadcast)
        }
    };
}

function normalizeTeam(raw) {
    const src = raw && typeof raw === "object" ? raw : {};
    const incomingPolicy = src.policy && typeof src.policy === "object" ? src.policy : {};
    const teamBudget = incomingPolicy.teamBudget && typeof incomingPolicy.teamBudget === "object" ? incomingPolicy.teamBudget : {};
    const p = {
        maxConcurrentAgents: toInt(incomingPolicy.maxConcurrentAgents, 3, 1, 8),
        maxTasks: toInt(incomingPolicy.maxTasks, 8, 1, 24),
        maxReviewRounds: toInt(incomingPolicy.maxReviewRounds, 2, 0, 5),
        maxOrchestratorIterations: toInt(incomingPolicy.maxOrchestratorIterations, 4, 1, 12),
        maxReplans: toInt(incomingPolicy.maxReplans, 2, 0, 5),
        maxTaskCorrections: toInt(incomingPolicy.maxTaskCorrections, 2, 0, 5),
        maxCommunicationTurns: toInt(incomingPolicy.maxCommunicationTurns, 8, 0, 40),
        reviewPolicy: REVIEW_POLICIES.includes(incomingPolicy.reviewPolicy) ? incomingPolicy.reviewPolicy : "at_completion",
        reviewBarrier: incomingPolicy.reviewBarrier === "global" ? "global" : "task",
        blockingSeverities: Array.isArray(incomingPolicy.blockingSeverities)
            ? incomingPolicy.blockingSeverities.filter((s) => SEVERITIES.includes(s))
            : BLOCKING_DEFAULT.slice(),
        requireVerification: incomingPolicy.requireVerification !== false,
        adaptiveTasks: incomingPolicy.adaptiveTasks === true,
        teamBudget: {
            maxCostUsd: toNum(teamBudget.maxCostUsd, 0, 0),
            maxTokens: toInt(teamBudget.maxTokens, 0, 0, 1e12),
            maxRequests: toInt(teamBudget.maxRequests, 0, 0, 1e6)
        }
    };
    if (p.blockingSeverities.length === 0) p.blockingSeverities = BLOCKING_DEFAULT.slice();
    const agents = Array.isArray(src.agents) ? src.agents.map(normalizeAgent) : [];
    const excludes = Array.isArray(src.sandboxExclude)
        ? src.sandboxExclude.map((s) => String(s).trim()).filter(Boolean)
        : SANDBOX_EXCLUDES_DEFAULT.slice();
    return {
        id: String(src.id || "custom-team"),
        name: String(src.name || "Custom Team"),
        description: String(src.description || ""),
        preset: src.preset ? String(src.preset) : "custom-team",
        builtin: false,
        agents,
        policy: p,
        verifyCommand: String(src.verifyCommand || "").trim(),
        sandboxExclude: excludes,
        acceptanceCriteria: String(src.acceptanceCriteria || "").trim()
    };
}

function validateTeam(team, opts) {
    const mode = opts && opts.mode ? opts.mode : "team";
    const errors = [];
    const err = (code, message, extra) => errors.push({ code, message, ...(extra || {}) });
    if (!team || typeof team !== "object") {
        err("team_invalid", "Team configuration is missing.");
        return errors;
    }
    if (mode === "solo") return errors;
    if (!Array.isArray(team.agents) || team.agents.length === 0) {
        err("team_empty", "Add at least one agent to the team.");
        return errors;
    }
    const seen = new Set();
    const byRole = {};
    for (const a of team.agents) {
        if (!a.id) err("agent_id_missing", "Every agent needs an id.");
        else if (seen.has(a.id)) err("agent_id_duplicate", "Duplicate agent id: " + a.id, { agentId: a.id });
        seen.add(a.id);
        if (!ROLES[a.role]) err("agent_role_invalid", "Unknown role for " + (a.name || a.id) + ": " + a.role, { agentId: a.id });
        else {
            if (!byRole[a.role]) byRole[a.role] = [];
            byRole[a.role].push(a.id);
            if (ROLES[a.role].readOnly && a.access.workspace !== "read") {
                err("agent_access_invalid", a.name + " has the read-only role \"" + a.role + "\" and cannot be given edit access. Change the role or duplicate as a developer/custom role.", { agentId: a.id });
            }
        }
        if (!a.name || !a.name.trim()) err("agent_name_missing", "Every agent needs a name.", { agentId: a.id });
        if (a.access.approval !== "inherit" && a.access.approval !== "ask" && a.access.approval !== "never") {
            err("agent_approval_invalid", "Invalid approval mode for " + (a.name || a.id) + ".", { agentId: a.id });
        }
        if (a.model && (!a.model.providerID || !a.model.id)) {
            err("agent_model_invalid", "Invalid model selection for " + (a.name || a.id) + ".", { agentId: a.id });
        }
    }
    if (mode === "reviewer") {
        if (!byRole.developer || byRole.developer.length === 0) err("mode_developer_missing", "Developer + Reviewer needs a developer agent.");
        if (!byRole.reviewer || byRole.reviewer.length === 0) err("mode_reviewer_missing", "Developer + Reviewer needs an independent reviewer agent.");
        if (byRole.reviewer && byRole.developer && byRole.reviewer.some((r) => byRole.developer.includes(r))) {
            err("mode_roles_overlap", "The developer and reviewer must be different agents.");
        }
    } else if (mode === "orchestrator") {
        if (!byRole.orchestrator || byRole.orchestrator.length === 0) err("mode_orchestrator_missing", "Orchestrator + Developer needs an orchestrator agent.");
        else if (byRole.orchestrator.length > 1) err("mode_orchestrator_ambiguous", "Orchestrator mode needs exactly one orchestrator agent.");
        if (!byRole.developer || byRole.developer.length === 0) err("mode_developer_missing", "Orchestrator + Developer needs a developer agent.");
        else if (byRole.developer.length > 1) err("mode_developer_ambiguous", "Orchestrator mode supports exactly one developer agent in this milestone.");
        if (byRole.orchestrator && byRole.developer && byRole.orchestrator.some((id) => byRole.developer.includes(id))) {
            err("mode_roles_overlap", "The orchestrator and developer must be different agents.");
        }
        if (byRole.reviewer && byRole.reviewer.length > 1) err("mode_reviewer_ambiguous", "Orchestrator mode supports at most one reviewer agent.");
        if (byRole.reviewer && (byRole.developer || []).some((id) => byRole.reviewer.includes(id))) {
            err("mode_roles_overlap", "The reviewer must be independent of the developer.");
        }
        if (byRole.reviewer && (byRole.orchestrator || []).some((id) => byRole.reviewer.includes(id))) {
            err("mode_roles_overlap", "The orchestrator cannot also be the independent reviewer.");
        }
    } else if (mode === "team") {
        if (!byRole.orchestrator || byRole.orchestrator.length === 0) err("mode_orchestrator_missing", "A multi-agent team needs an orchestrator agent.");
        if (team.agents.length < 2) err("mode_team_too_small", "A multi-agent team needs at least two agents.");
        if (team.agents.length > 12) err("mode_team_too_large", "A team is limited to 12 agents.");
    }
    if (!REVIEW_POLICIES.includes(team.policy.reviewPolicy)) err("review_policy_invalid", "Unknown review policy: " + team.policy.reviewPolicy);
    if (team.policy.maxReviewRounds < 0 || team.policy.maxReviewRounds > 5) err("max_rounds_invalid", "Max review rounds must be between 0 and 5.");
    if (team.policy.maxConcurrentAgents < 1 || team.policy.maxConcurrentAgents > 8) err("max_concurrent_invalid", "Max concurrent agents must be between 1 and 8.");
    if (team.policy.maxTasks < 1 || team.policy.maxTasks > 24) err("max_tasks_invalid", "Max tasks must be between 1 and 24.");
    if (team.policy.requireVerification && !String(team.verifyCommand || "").trim()) {
        // This is a warning rather than a hard error: the run completes with verified=false when no command is configured.
    }
    return errors;
}

// Resolves a team + mode + composer model into the immutable snapshot stored on a run.
function resolveRunTeam(rawTeam, opts) {
    const mode = opts && opts.mode ? opts.mode : "team";
    const team = normalizeTeam(rawTeam);
    const composerModel = normalizeModel(opts && opts.composerModel);
    const modelErrors = [];
    for (const a of team.agents) {
        if (!a.model) {
            if (composerModel) a.model = clone(composerModel);
            else modelErrors.push({ code: "agent_model_missing", message: "Choose a model for " + a.name + " (no composer model is available to inherit).", agentId: a.id });
        }
    }
    const errors = validateTeam(team, { mode }).concat(modelErrors);
    const snapshot = clone(team);
    snapshot.snapshotHash = sha256Hex(JSON.stringify(snapshot));
    return { mode, team: snapshot, errors };
}

// Findings marked with these severities block approval when returned by the reviewer.
function isBlockingSeverity(severity, team) {
    const s = String(severity || "").toLowerCase();
    const list = team && team.policy && Array.isArray(team.policy.blockingSeverities) ? team.policy.blockingSeverities : BLOCKING_DEFAULT;
    return list.includes(s);
}

module.exports = {
    ROLES,
    ROLE_IDS,
    REVIEW_POLICIES,
    REVIEW_POLICY_LABELS,
    SEVERITIES,
    BLOCKING_DEFAULT,
    MODES,
    SANDBOX_EXCLUDES_DEFAULT,
    PRESETS,
    presets,
    presetById,
    normalizeModel,
    normalizeAgent,
    normalizeTeam,
    validateTeam,
    resolveRunTeam,
    isBlockingSeverity,
    clone
};
