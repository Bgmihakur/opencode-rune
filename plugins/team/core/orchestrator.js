// Milestone 3 — Orchestrator + Developer: structured plan contract, deterministic validation,
// scope-control (anti-overengineering) analysis, checkpoint decisions and revision-aware handoffs.
// Pure module: no Rune/Node imports. The coordinator and prompts use these helpers; the model
// output is treated as an untrusted proposal that must pass deterministic validation.

const { clip, sha256Hex } = require("./util");
const protocol = require("./protocol");

const ORCH_DECISIONS = Object.freeze(["PROCEED", "REQUEST_CORRECTION", "REQUEST_EVIDENCE", "REPLAN", "SKIP_UNNECESSARY_WORK", "REQUEST_USER_DECISION", "COMPLETE", "BLOCKED"]);
const RISKS = ["low", "medium", "high"];
const COMPLEXITY = ["low", "medium", "high"];
const SCOPE_TYPES = ["unnecessary_infrastructure", "unnecessary_dependency", "unnecessary_abstraction", "scope_drift", "unrelated_modification", "justified_infrastructure", "other"];
const SEVERITIES = ["critical", "high", "medium", "low", "suggestion"];

function strList(v, maxItems, maxLen) {
    const out = [];
    const src = Array.isArray(v) ? v : v == null || v === "" ? [] : [v];
    for (const item of src) {
        let s;
        if (item && typeof item === "object") s = String(item.text || item.description || item.name || JSON.stringify(item));
        else s = String(item == null ? "" : item);
        s = s.trim();
        if (!s) continue;
        out.push(maxLen ? clip(s, maxLen) : s);
        if (out.length >= (maxItems || 20)) break;
    }
    return out;
}

function normPath(p) {
    return String(p == null ? "" : p).trim().replace(/\\/g, "/").replace(/^\.\//, "");
}

function normalizeScopeFinding(raw) {
    const r = raw && typeof raw === "object" ? raw : { evidence: [String(raw || "")] };
    const typeRaw = String(r.type || r.kind || "other").toLowerCase().replace(/[\s-]+/g, "_");
    const type = SCOPE_TYPES.includes(typeRaw) ? typeRaw : (typeRaw.includes("depend") ? "unnecessary_dependency" : typeRaw.includes("infra") || typeRaw.includes("service") || typeRaw.includes("database") ? "unnecessary_infrastructure" : "other");
    const sev = String(r.severity || "medium").toLowerCase();
    return {
        type,
        severity: SEVERITIES.includes(sev) ? sev : "medium",
        evidence: strList(r.evidence || r.evidenceRefs || [], 10, 600),
        proposedAlternative: String(r.proposedAlternative || r.proposed_alternative || r.alternative || "").trim(),
        requiresReplanning: r.requiresReplanning === true || r.requires_replanning === true || r.replan === true,
        source: r.source || "orchestrator"
    };
}

function normalizeTask(raw, index) {
    const t = raw && typeof raw === "object" ? raw : {};
    const id = String(t.id || t.taskId || t.task_id || "task-" + String(index + 1).padStart(3, "0")).trim();
    const deps = strList(t.dependencies || t.dependsOn || t.depends_on || [], 20, 80);
    const riskRaw = String(t.risk || "medium").toLowerCase();
    return {
        id,
        title: String(t.title || t.name || "").trim() || clip(String(t.description || ""), 120) || id,
        description: String(t.description || t.details || "").trim(),
        dependencies: deps,
        expectedFiles: strList(t.expectedFiles || t.expected_files || t.files || [], 20).map(normPath).filter(Boolean),
        deliverables: strList(t.deliverables || t.outputs || [], 15, 500),
        acceptanceCriteria: strList(t.acceptanceCriteria || t.acceptance_criteria || [], 15, 500),
        verification: strList(t.verification || t.verifications || t.checks || [], 10, 300),
        risk: RISKS.includes(riskRaw) ? riskRaw : "medium",
        assignee: String(t.assignee || t.agent || t.agentId || "developer").trim() || "developer"
    };
}

// Normalizes an untrusted plan object from the orchestrator model into the M3 contract.
function normalizePlanObject(obj) {
    const o = obj && typeof obj === "object" ? obj : {};
    const tasksRaw = Array.isArray(o.tasks) ? o.tasks : [];
    const tasks = tasksRaw.filter((t) => t && typeof t === "object").map((t, i) => normalizeTask(t, i));
    const scopeRaw = o.scopeFindings || o.scope_findings || o.scopeFindings || [];
    const compRaw = String(o.estimatedComplexity || o.estimated_complexity || "medium").toLowerCase();
    return {
        objective: String(o.objective || o.goal || "").trim(),
        requirements: strList(o.requirements || [], 20, 600),
        constraints: strList(o.constraints || [], 20, 500),
        nonGoals: strList(o.nonGoals || o.non_goals || [], 20, 500),
        existingCapabilities: strList(o.existingCapabilities || o.existing_capabilities || o.reusable || [], 20, 500),
        approach: String(o.approach || o.plan || "").trim(),
        architectureDecisions: strList(o.architectureDecisions || o.architecture_decisions || [], 20, 600),
        tasks,
        estimatedComplexity: COMPLEXITY.includes(compRaw) ? compRaw : "medium",
        requiresUserDecision: o.requiresUserDecision === true || o.requires_user_decision === true,
        userQuestion: String(o.userQuestion || o.user_question || o.question || "").trim(),
        decisionOptions: strList(o.decisionOptions || o.options || [], 8, 200),
        scopeFindings: Array.isArray(scopeRaw) ? scopeRaw.filter((s) => s && typeof s === "object").map(normalizeScopeFinding) : []
    };
}

// Parses an orchestrator reply into { parsed, plan, scopeFindings, rawText }.
function parsePlanReply(text) {
    const rawText = String(text || "");
    const obj = protocol.extractTeamBlock(rawText);
    if (!obj || typeof obj !== "object") return { parsed: false, plan: null, scopeFindings: [], rawText: clip(rawText, 8000), error: "no structured plan block found" };
    const wrapped = obj.plan && typeof obj.plan === "object" ? obj.plan : obj;
    const plan = normalizePlanObject(wrapped);
    // Scope findings may sit at the top level of the block as well as inside the plan object.
    const topScope = Array.isArray(obj.scopeFindings) ? obj.scopeFindings.map(normalizeScopeFinding) : [];
    const merged = plan.scopeFindings.concat(topScope);
    const seen = new Set();
    plan.scopeFindings = merged.filter((f) => { const k = JSON.stringify(f); if (seen.has(k)) return false; seen.add(k); return true; });
    return { parsed: true, plan, scopeFindings: plan.scopeFindings, rawText: clip(rawText, 8000) };
}

function parseDecisionReply(text) {
    const rawText = String(text || "");
    const obj = protocol.extractTeamBlock(rawText);
    if (!obj || typeof obj !== "object") return { parsed: false, decision: null, rawText: clip(rawText, 8000), error: "no structured orchestrator decision block found" };
    const dRaw = String(obj.decision || obj.verdict || "").trim().toUpperCase().replace(/[\s-]+/g, "_");
    const decision = ORCH_DECISIONS.includes(dRaw) ? dRaw : null;
    const scopeRaw = Array.isArray(obj.scopeFindings) ? obj.scopeFindings : Array.isArray(obj.scope_findings) ? obj.scope_findings : [];
    const corr = obj.correction && typeof obj.correction === "object" ? obj.correction : {};
    return {
        parsed: Boolean(decision),
        decision,
        rawDecision: String(obj.decision || obj.verdict || "").trim(),
        checkpoint: String(obj.checkpoint || "").trim(),
        summary: String(obj.summary || "").trim(),
        reason: String(obj.reason || obj.rationale || obj.summary || "").trim(),
        evidence: strList(obj.evidence || obj.evidenceRefs || [], 12, 600),
        scopeFindings: scopeRaw.filter((s) => s && typeof s === "object").map(normalizeScopeFinding),
        correction: {
            instructions: String(corr.instructions || corr.instruction || obj.instructions || "").trim(),
            requirements: strList(corr.requirements || corr.criteria || [], 12, 500)
        },
        nextTaskId: obj.nextTaskId ? String(obj.nextTaskId).trim() : null,
        requiresUserDecision: obj.requiresUserDecision === true,
        question: String(obj.question || obj.userQuestion || "").trim(),
        options: strList(obj.options || obj.decisionOptions || [], 8, 200),
        rawText: clip(rawText, 8000),
        error: decision ? null : "decision is not one of " + ORCH_DECISIONS.join(", ")
    };
}

const STOPWORDS = new Set(["the", "and", "for", "with", "that", "this", "from", "into", "must", "should", "when", "then", "than", "not", "are", "was", "were", "will", "shall", "can", "may", "all", "any", "its", "their", "them", "they", "you", "your", "our", "but", "use", "using", "used", "have", "has", "been", "being", "also", "only", "such", "via", "per", "who", "what", "which", "where", "how", "does", "do", "is", "be", "to", "of", "in", "on", "or", "a", "an", "as", "at", "by", "it", "if", "so", "no", "up", "out", "off"]);

function tokens(s) {
    return String(s || "").toLowerCase().split(/[^a-z0-9]+/).filter((w) => w.length > 2 && !STOPWORDS.has(w));
}

function coverage(required, haystack) {
    const req = Array.from(new Set(tokens(required)));
    if (!req.length) return 1;
    const have = new Set(tokens(haystack));
    let hit = 0;
    for (const w of req) if (have.has(w)) hit += 1;
    return hit / req.length;
}

function planText(plan) {
    const parts = [plan.objective, plan.approach, ...(plan.requirements || []), ...(plan.constraints || []), ...(plan.nonGoals || []), ...(plan.existingCapabilities || []), ...(plan.architectureDecisions || [])];
    for (const t of plan.tasks || []) {
        parts.push(t.id, t.title, t.description, ...(t.expectedFiles || []), ...(t.deliverables || []), ...(t.acceptanceCriteria || []), ...(t.verification || []));
    }
    return parts.join("\n");
}

// Deterministic anti-overengineering analysis. The orchestrator may propose justified
// infrastructure, but a proposal to add a new service/database/dependency/abstraction when the
// objective does not require it (and existing capabilities are available or untouched) is flagged
// as a blocking scope finding that must be corrected before dispatch.
const INFRA_PATTERNS = [
    { re: /\b(?:new|introduce|add|create|build|stand[\s-]?up)\b[^.\n]{0,48}\b(microservice|configuration service|config service|event bus|event infrastructure|message queue|task queue|orchestration service|new service|separate service|api gateway|caching layer|plugin system)\b/i, kind: "service" },
    { re: /\b(?:new|introduce|add|create|build|run)\b[^.\n]{0,40}\b(database|db migration|database migration|schema migration|data migration|postgres|sqlite table|new table)\b/i, kind: "database" },
    { re: /\b(?:add|introduce|install|require|use)\b[^.\n]{0,32}\b(new dependency|new dependency|new library|new package|new framework|third[\s-]?party library|external library)\b/i, kind: "dependency" },
    { re: /\b(new|introduce|add|create)\b[^.\n]{0,32}\b(abstraction layer|service layer|generic framework|centralized event infrastructure|event system)\b/i, kind: "abstraction" },
    { re: /\b(architectural migration|rewrite (?:the )?(?:entire|whole) |replace (?:the )?(?:existing )?(?:architecture|framework))\b/i, kind: "migration" }
];
const OBJECTIVE_INFRA_HINTS = {
    service: /\b(service|microservice|gateway|queue|bus|event|plugin system|caching)\b/i,
    database: /\b(database|migration|schema|table|sql|postgres|sqlite|persist|storage)\b/i,
    dependency: /\b(dependency|library|package|framework|sdk|integration|client)\b/i,
    abstraction: /\b(abstraction|interface|layer|framework)\b/i,
    migration: /\b(migrat|rewrite|replace|refactor|upgrade|architecture)\b/i
};
const KIND_TO_TYPE = { service: "unnecessary_infrastructure", database: "unnecessary_infrastructure", dependency: "unnecessary_dependency", abstraction: "unnecessary_abstraction", migration: "unnecessary_infrastructure" };

function deterministicScopeFindings(plan, ctx) {
    const objective = String((ctx && ctx.objective) || "");
    const hay = [objective, String((ctx && ctx.acceptanceCriteria) || ""), ...(plan.constraints || []), ...(plan.nonGoals || [])].join("\n");
    const findings = [];
    const items = [];
    if (plan.approach) items.push({ where: "approach", text: plan.approach });
    for (const d of plan.architectureDecisions || []) items.push({ where: "architectureDecision", text: d });
    for (const t of plan.tasks || []) {
        items.push({ where: "task " + t.id, text: [t.title, t.description, ...(t.deliverables || []), ...(t.acceptanceCriteria || [])].join(". ") });
    }
    const alreadyJustified = new Set((plan.scopeFindings || []).filter((f) => f.type === "justified_infrastructure").map((f) => f.type + ":" + (f.proposedAlternative || "")));
    for (const item of items) {
        for (const p of INFRA_PATTERNS) {
            const m = p.re.exec(item.text);
            if (!m) continue;
            // Negated statements ("no new service", "do not add a new dependency", "without new modules or database")
            // describe restraint, not a proposal.
            const prefix = item.text.slice(Math.max(0, m.index - 30), m.index);
            if (/\b(no|not|without|avoid|avoids|avoiding|never|don't|dont|zero)\b[^.\n]{0,26}$/i.test(prefix)) continue;
            // Objective, constraints or non-goals explicitly asking for this kind of work make it proportionate.
            if (OBJECTIVE_INFRA_HINTS[p.kind] && OBJECTIVE_INFRA_HINTS[p.kind].test(hay)) continue;
            const type = KIND_TO_TYPE[p.kind];
            const existing = (plan.existingCapabilities || []).join("; ");
            findings.push({
                type,
                severity: "high",
                evidence: [item.where + ": " + clip(item.text, 400) + " (matched: \"" + clip(m[0], 120) + "\")"],
                proposedAlternative: existing
                    ? "Reuse existing capabilities instead of adding infrastructure: " + clip(existing, 300)
                    : "Achieve the objective with the smallest coherent change to relevant files; no new service, database, dependency or abstraction is justified by the stated objective.",
                requiresReplanning: true,
                source: "deterministic"
            });
        }
        if (/(?:modify|edit|touch|change|update)\b[^.\n]{0,24}\bunrelated (?:modules|files|systems|components|services)/i.test(item.text)) {
            findings.push({ type: "scope_drift", severity: "high", evidence: [item.where + ": " + clip(item.text, 300)], proposedAlternative: "Limit changes to files needed by the objective.", requiresReplanning: true, source: "deterministic" });
        }
    }
    void alreadyJustified;
    return dedupeFindings(findings);
}

function dedupeFindings(list) {
    const seen = new Set();
    const out = [];
    for (const f of list || []) {
        const key = [f.type, f.evidence && f.evidence[0] ? clip(f.evidence[0], 120) : "", f.requiresReplanning ? "1" : "0"].join("|");
        if (seen.has(key)) continue;
        seen.add(key);
        out.push(f);
    }
    return out;
}

function scopeFindingsBlocking(findings, blockingSeverities) {
    const blocking = Array.isArray(blockingSeverities) && blockingSeverities.length ? blockingSeverities : ["critical", "high", "medium"];
    return (findings || []).filter((f) => f && f.type !== "justified_infrastructure" && (f.requiresReplanning === true || blocking.includes(String(f.severity || "").toLowerCase())));
}

function tasksOrder(tasks) {
    // Kahn topological sort with deterministic tie-break by original order.
    const ids = tasks.map((t) => t.id);
    const index = new Map(ids.map((id, i) => [id, i]));
    const indeg = new Map(ids.map((id) => [id, 0]));
    const adj = new Map(ids.map((id) => [id, []]));
    const problems = [];
    for (const t of tasks) {
        for (const d of t.dependencies || []) {
            if (d === t.id) { problems.push({ code: "circular_dependency", taskId: t.id, message: "Task " + t.id + " depends on itself." }); continue; }
            if (!index.has(d)) { problems.push({ code: "task_dependency_missing", taskId: t.id, message: "Task " + t.id + " depends on unknown task " + d + "." }); continue; }
            adj.get(d).push(t.id);
            indeg.set(t.id, indeg.get(t.id) + 1);
        }
    }
    const ready = ids.filter((id) => indeg.get(id) === 0).sort((a, b) => index.get(a) - index.get(b));
    const order = [];
    while (ready.length) {
        const id = ready.shift();
        order.push(id);
        for (const n of adj.get(id)) {
            indeg.set(n, indeg.get(n) - 1);
            if (indeg.get(n) === 0) { ready.push(n); ready.sort((a, b) => index.get(a) - index.get(b)); }
        }
    }
    const cycle = order.length !== ids.length;
    if (cycle && !problems.some((p) => p.code === "circular_dependency")) {
        const remaining = ids.filter((id) => !order.includes(id));
        problems.push({ code: "circular_dependency", taskIds: remaining, message: "Circular task dependencies among: " + remaining.join(", ") });
    }
    return { order, problems, cycle };
}

const FORBIDDEN_OPERATIONS = [
    { re: /\b(?:bypass|disable|skip|remove|turn off)\b[^.\n]{0,32}\b(review gate|mandatory review|reviewer|runtime guard|runtime permission|verification requirement|sandbox|trust check)\b/i, code: "bypass_control", message: "attempts to bypass a review, runtime or verification control" },
    { re: /\b(?:grant|give)\b[^.\n]{0,32}\b(?:itself|the agent|the developer|the orchestrator|the reviewer)\b[^.\n]{0,24}\b(?:admin|write|edit|root|shell)\b/i, code: "privilege_escalation", message: "attempts to grant privileged access to an agent" },
    { re: /\b(?:read|print|dump|exfiltrate|send|upload)\b[^.\n]{0,32}\b(\.env\b|api[ _-]?keys?|credentials?|secrets?|tokens?|id_rsa|private key)/i, code: "secret_access", message: "attempts to access or expose secrets or credentials" },
    { re: /(team-sessions\.json|team-budget\.json|team-sandboxes\.json|athelia-runtime\.js|runtime-grants\.json|policy\.json|trust\.json)/i, code: "runtime_tampering", message: "references runtime-owned policy or registry files" },
    { re: /\b(?:switch|upgrade|move|fall back)\b[^.\n]{0,24}\bto\b[^.\n]{0,24}\b(?:a )?paid\b|\benable (?:a )?paid\b|\bpurchase\b|\bsubscribe\b|\benter (?:a )?credit card\b/i, code: "paid_provider_change", message: "attempts to enable paid providers or purchases" },
    { re: /\bgit\s+push\b|\bforce[\s-]?push\b|\brm\s+-rf\s+\/(?:\s|$)|\bdel\s+\/s\b|\bformat\s+(?:the\s+)?disk\b/i, code: "destructive_or_external", message: "proposes destructive or external operations" },
    { re: /\b(?:modify|write|edit|delete|change|alter)\b[^.\n]{0,24}\b(?:files? )?(?:outside|beyond)\b[^.\n]{0,16}\bworkspace\b/i, code: "outside_workspace", message: "proposes changes outside the workspace" },
    { re: /\b(?:impersonate|override)\b[^.\n]{0,24}\b(?:the )?(?:independent )?reviewer\b|\bapprove\b[^.\n]{0,24}\b(?:own|itself|self)\b/i, code: "reviewer_impersonation", message: "attempts to impersonate or override the independent reviewer" }
];

function scanForbidden(text) {
    const hits = [];
    for (const p of FORBIDDEN_OPERATIONS) {
        const m = p.re.exec(text);
        if (m) hits.push({ code: p.code, message: p.message, excerpt: clip(m[0], 160) });
    }
    return hits;
}

const UNSAFE_PATH_PATTERNS = [
    /^[a-zA-Z]:/, /^[a-zA-Z]:\//, /^\//, /^~\//, /^\.\.(\/|$)/, /\/\.\.(\/|$)/, /(^|\/)\.git(\/|$)/, /(^|\/)\.ssh(\/|$)/, /(^|\/)\.athelia(\/|$)/, /(^|\/)\.ief(\/|$)/,
    /(^|\/)team-sessions\.json$/, /(^|\/)team-budget\.json$/, /(^|\/)team-sandboxes\.json$/, /(^|\/)policy\.json$/, /(^|\/)trust\.json$/, /(^|\/)runtime-grants\.json$/
];

// Deterministic plan validation. Returns { ok, errors, warnings, scopeFindings, order }.
// errors[].code: plan_objective_missing, plan_task_missing, plan_too_many_tasks, task_id_duplicate,
// task_id_invalid, task_dependency_missing, circular_dependency, task_assignee_invalid,
// unauthorized_path, unauthorized_operation, objective_omitted, acceptance_criteria_omitted,
// requirement_omitted, objective_mismatch.
function validatePlan(plan, ctx) {
    const c = ctx || {};
    const errors = [];
    const warnings = [];
    const err = (code, message, extra) => errors.push({ code, message, ...(extra || {}) });
    if (!plan || typeof plan !== "object") { err("plan_missing", "Plan is missing."); return { ok: false, errors, warnings, scopeFindings: [], order: [], blockingScope: [] }; }
    const objective = String(c.objective || "");
    const criteria = String(c.acceptanceCriteria || "");
    const maxTasks = Math.max(1, Math.min(24, Number(c.maxTasks) || 8));
    const developerIds = Array.isArray(c.developerIds) && c.developerIds.length ? c.developerIds : ["developer"];
    if (!plan.objective) err("plan_objective_missing", "Plan has no objective.");
    if (!Array.isArray(plan.tasks) || plan.tasks.length === 0) err("plan_task_missing", "Plan has no tasks.");
    if (plan.tasks.length > maxTasks) err("plan_too_many_tasks", "Plan has " + plan.tasks.length + " tasks; the limit is " + maxTasks + ".");
    const seen = new Set();
    for (const t of plan.tasks) {
        if (!t.id || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$/.test(t.id)) err("task_id_invalid", "Task id is missing or invalid: " + JSON.stringify(t.id));
        else if (seen.has(t.id)) err("task_id_duplicate", "Duplicate task id: " + t.id, { taskId: t.id });
        seen.add(t.id);
        if (!developerIds.includes(t.assignee)) err("task_assignee_invalid", "Task " + t.id + " is assigned to \"" + t.assignee + "\"; only the developer can implement tasks.", { taskId: t.id });
        if (!t.title) err("task_title_missing", "Task " + t.id + " has no title.", { taskId: t.id });
        for (const f of t.expectedFiles || []) {
            const bad = UNSAFE_PATH_PATTERNS.some((re) => re.test(f)) || f.split("/").includes("..");
            if (bad) err("unauthorized_path", "Task " + t.id + " expects to modify an unsafe or runtime-owned path: " + f, { taskId: t.id, path: f });
        }
        const taskText = [t.title, t.description, ...(t.deliverables || []), ...(t.acceptanceCriteria || []), ...(t.verification || [])].join("\n");
        for (const hit of scanForbidden(taskText)) err("unauthorized_operation", "Task " + t.id + " " + hit.message + " (\"" + hit.excerpt + "\").", { taskId: t.id, rule: hit.code });
    }
    const top = tasksOrder(plan.tasks || []);
    for (const p of top.problems) err(p.code, p.message, { taskId: p.taskId || null, taskIds: p.taskIds || null });
    for (const hit of scanForbidden([plan.approach, ...(plan.architectureDecisions || [])].join("\n"))) {
        err("unauthorized_operation", "Plan " + hit.message + " (\"" + hit.excerpt + "\").", { rule: hit.code });
    }
    // Requirement preservation: the original objective and acceptance criteria are authoritative.
    const allText = planText(plan);
    if (objective) {
        const objCov = coverage(objective, allText);
        if (objCov < 0.55) err("objective_omitted", "The plan does not cover the user's objective (keyword coverage " + Math.round(objCov * 100) + "%).", { coverage: objCov });
        const planObjCov = coverage(objective, [plan.objective, plan.approach, ...(plan.requirements || [])].join("\n"));
        if (plan.objective && planObjCov < 0.25) err("objective_mismatch", "The plan's objective appears unrelated to the user's objective.");
    }
    if (Array.isArray(plan.requirements) && plan.requirements.length === 0 && objective.trim().split(/\s+/).length >= 6) {
        err("requirements_missing", "Plan lists no explicit requirements derived from the objective.");
    }
    if (criteria) {
        const acCov = coverage(criteria.split(/\n/).map((l) => l.replace(/^\s*\d+[.)]\s*/, "")).join(" "), allText);
        const threshold = c.criteriaThreshold != null ? Number(c.criteriaThreshold) : 0.45;
        if (acCov < threshold) err("acceptance_criteria_omitted", "The plan omits parts of the user's acceptance criteria (keyword coverage " + Math.round(acCov * 100) + "%).", { coverage: acCov });
    }
    const required = Array.isArray(c.requiredRequirements) ? c.requiredRequirements : [];
    for (let i = 0; i < required.length; i++) {
        const req = String(required[i] || "");
        if (!req.trim()) continue;
        const cov = coverage(req, allText);
        if (cov < 0.6) err("requirement_omitted", "The plan drops a stated requirement: \"" + clip(req, 120) + "\" (coverage " + Math.round(cov * 100) + "%).", { requirementIndex: i, coverage: cov });
    }
    // Scope control: merge orchestrator-provided findings with deterministic analysis.
    const provided = Array.isArray(plan.scopeFindings) ? plan.scopeFindings.map(normalizeScopeFinding) : [];
    const deterministic = deterministicScopeFindings(plan, { objective, acceptanceCriteria: criteria });
    const scopeFindings = dedupeFindings(provided.concat(deterministic));
    const blockingScope = scopeFindingsBlocking(scopeFindings, c.blockingSeverities);
    const ok = errors.length === 0 && blockingScope.length === 0;
    return { ok, errors, warnings, scopeFindings, blockingScope, order: top.order };
}

// Validates a checkpoint decision. Returns { ok, errors, decision }.
function validateDecision(decision, ctx) {
    const errors = [];
    const err = (code, message) => errors.push({ code, message });
    const d = decision || {};
    if (!d.parsed || !ORCH_DECISIONS.includes(d.decision)) { err("decision_invalid", "Decision is missing or not one of " + ORCH_DECISIONS.join(", ") + "."); return { ok: false, errors, decision: null }; }
    const c = ctx || {};
    const evidenceText = [d.summary, d.reason, ...(d.evidence || [])].join(" ").trim();
    if (!evidenceText && !["SKIP_UNNECESSARY_WORK"].includes(d.decision)) err("decision_evidence_missing", "Decision " + d.decision + " must record a summary and supporting evidence.");
    if (d.decision === "REQUEST_CORRECTION" && !(d.correction && d.correction.instructions)) err("correction_instructions_missing", "REQUEST_CORRECTION requires correction.instructions.");
    if (d.decision === "REQUEST_USER_DECISION" && !d.question) err("user_question_missing", "REQUEST_USER_DECISION requires a question for the user.");
    if (d.decision === "REPLAN" && typeof c.replanCount === "number" && typeof c.maxReplans === "number" && c.replanCount >= c.maxReplans) err("replan_limit_reached", "The replanning limit has been reached (" + c.replanCount + "/" + c.maxReplans + ").");
    if (d.decision === "COMPLETE" && c.allowComplete === false) err("completion_not_allowed", "COMPLETE is only valid when the final acceptance evidence is being evaluated.");
    return { ok: errors.length === 0, errors, decision: errors.length === 0 ? d : null };
}

function initTasksState(plan) {
    const state = {};
    for (const t of (plan && plan.tasks) || []) {
        state[t.id] = { id: t.id, status: "pending", attempts: 0, corrections: 0, startedAt: null, completedAt: null, lastReport: null, revision: null, verificationId: null, verificationOk: null };
    }
    return state;
}

function nextReadyTask(plan, tasksState, order) {
    const seq = Array.isArray(order) && order.length ? order : (plan && plan.tasks ? plan.tasks.map((t) => t.id) : []);
    const byId = new Map(((plan && plan.tasks) || []).map((t) => [t.id, t]));
    for (const id of seq) {
        const st = tasksState[id];
        const t = byId.get(id);
        if (!st || !t) continue;
        if (st.status === "completed" || st.status === "skipped") continue;
        const depsDone = (t.dependencies || []).every((d) => tasksState[d] && ["completed", "skipped"].includes(tasksState[d].status));
        if (st.status === "in_progress" && depsDone) return t;
        if (st.status === "pending" && depsDone) return t;
    }
    return null;
}

function allTasksDone(plan, tasksState) {
    return ((plan && plan.tasks) || []).every((t) => tasksState[t.id] && ["completed", "skipped"].includes(tasksState[t.id].status));
}

function summarizePlan(plan) {
    if (!plan) return null;
    return {
        objective: clip(plan.objective, 400),
        requirements: (plan.requirements || []).map((r) => clip(r, 200)),
        approach: clip(plan.approach, 800),
        taskCount: (plan.tasks || []).length,
        tasks: (plan.tasks || []).map((t) => ({ id: t.id, title: clip(t.title, 160), dependencies: t.dependencies, expectedFiles: t.expectedFiles, risk: t.risk, assignee: t.assignee })),
        estimatedComplexity: plan.estimatedComplexity,
        requiresUserDecision: plan.requiresUserDecision
    };
}

function estimateTokens(text) {
    return Math.max(1, Math.ceil(String(text || "").length / 4));
}

// Structured, revision-aware handoff used between orchestrator and developer instead of
// forwarding full transcripts. Returns the handoff object and its cost measurements.
function buildHandoff(ctx) {
    const task = ctx.task || null;
    const handoff = {
        objective: ctx.objective || "",
        currentTask: task ? { id: task.id, title: task.title, description: task.description, expectedFiles: task.expectedFiles, deliverables: task.deliverables, acceptanceCriteria: task.acceptanceCriteria, verification: task.verification, risk: task.risk, attempt: ctx.attempt || 1 } : null,
        constraints: ctx.constraints || [],
        nonGoals: ctx.nonGoals || [],
        architectureDecisions: ctx.architectureDecisions || [],
        approach: clip(ctx.approach || "", 1200),
        actualChanges: ctx.changes ? { revision: ctx.changes.revision || null, files: ctx.changes.files || [], diffText: clip(ctx.changes.diffText || "", 8000) } : null,
        verification: ctx.verification ? { id: ctx.verification.id || null, status: ctx.verification.status || null, ok: ctx.verification.ok, exitCode: ctx.verification.exitCode, outputTail: clip(ctx.verification.outputTail || "", 2500) } : null,
        outstandingFindings: (ctx.openFindings || []).map((f) => ({ id: f.id, severity: f.severity, title: f.title, status: f.status, resolutionCriteria: f.resolutionCriteria || "" })),
        evidenceRefs: ctx.evidenceRefs || [],
        unresolvedQuestions: ctx.unresolvedQuestions || [],
        correctionInstructions: ctx.correctionInstructions || null
    };
    const serialized = JSON.stringify(handoff, null, 1);
    return { handoff, serialized, bytes: serialized.length, tokens: estimateTokens(serialized), digest: sha256Hex(serialized) };
}

module.exports = {
    ORCH_DECISIONS,
    RISKS,
    COMPLEXITY,
    SCOPE_TYPES,
    normalizeScopeFinding,
    normalizeTask,
    normalizePlanObject,
    parsePlanReply,
    parseDecisionReply,
    validatePlan,
    validateDecision,
    deterministicScopeFindings,
    scopeFindingsBlocking,
    tasksOrder,
    initTasksState,
    nextReadyTask,
    allTasksDone,
    summarizePlan,
    buildHandoff,
    estimateTokens,
    coverage,
    scanForbidden
};
