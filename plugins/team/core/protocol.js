// Structured output protocol for agents. Models are asked to finish with a fenced
// ```athelia-team JSON block; parsing is tolerant of surrounding prose and plain JSON fences,
// while never inventing content, findings, messages or approvals.

const { clip, firstLine } = require("./util");

const TAG = "athelia-team";

const REVIEW_OUTCOMES = Object.freeze({
    APPROVED: "APPROVED",
    APPROVED_WITH_NON_BLOCKING_FINDINGS: "APPROVED_WITH_NON_BLOCKING_FINDINGS",
    CHANGES_REQUIRED: "CHANGES_REQUIRED",
    INSUFFICIENT_EVIDENCE: "INSUFFICIENT_EVIDENCE",
    BLOCKED: "BLOCKED",
    NEEDS_HUMAN_DECISION: "NEEDS_HUMAN_DECISION",
    MALFORMED: "MALFORMED"
});

const APPROVAL_OUTCOMES = new Set([REVIEW_OUTCOMES.APPROVED, REVIEW_OUTCOMES.APPROVED_WITH_NON_BLOCKING_FINDINGS]);

function fencedCandidates(text) {
    const s = String(text || "");
    const out = [];
    const re = /```([A-Za-z0-9_-]*)[ \t]*\r?\n([\s\S]*?)```/g;
    let m;
    while ((m = re.exec(s)) !== null) {
        out.push({ lang: String(m[1] || "").toLowerCase(), body: m[2], index: m.index });
    }
    return out;
}

function tryParseObject(s) {
    const t = String(s || "").trim();
    if (!t || t[0] !== "{") return null;
    try {
        const v = JSON.parse(t);
        return v && typeof v === "object" && !Array.isArray(v) ? v : null;
    } catch {
        return null;
    }
}

function objectCandidates(text) {
    const s = String(text || "");
    const out = [];
    // Scan balanced objects (respecting strings), newest last. Bounded to avoid pathological input.
    const starts = [];
    for (let i = 0; i < s.length; i++) if (s[i] === "{") starts.push(i);
    for (let k = Math.max(0, starts.length - 12); k < starts.length; k++) {
        const start = starts[k];
        let depth = 0, inStr = false, esc = false;
        for (let i = start; i < s.length; i++) {
            const c = s[i];
            if (inStr) {
                if (esc) esc = false;
                else if (c === "\\") esc = true;
                else if (c === '"') inStr = false;
                continue;
            }
            if (c === '"') inStr = true;
            else if (c === "{") depth++;
            else if (c === "}") {
                depth--;
                if (depth === 0) {
                    const parsed = tryParseObject(s.slice(start, i + 1));
                    if (parsed) out.push(parsed);
                    break;
                }
            }
        }
    }
    return out;
}

// Returns the last JSON object tagged athelia-team (preferred) or the last parseable JSON object.
function extractTeamBlock(text) {
    const candidates = fencedCandidates(text);
    for (let i = candidates.length - 1; i >= 0; i--) {
        if (candidates[i].lang !== TAG) continue;
        const obj = tryParseObject(candidates[i].body);
        if (obj) return obj;
    }
    for (let i = candidates.length - 1; i >= 0; i--) {
        const c = candidates[i];
        if (c.lang !== "" && c.lang !== "json" && c.lang !== "jsonc") continue;
        const obj = tryParseObject(c.body);
        if (obj) return obj;
    }
    const whole = tryParseObject(String(text || "").trim());
    if (whole) return whole;
    const objects = objectCandidates(text);
    if (!objects.length) return null;
    const TEAM_KEYS = ["verdict", "outcome", "decision", "findings", "tasks", "summary", "status", "requests", "resolutions", "messages", "interfaces", "goal"];
    let best = null;
    let bestLen = -1;
    for (const o of objects) {
        const hasTeamKey = TEAM_KEYS.some((k) => Object.prototype.hasOwnProperty.call(o, k));
        if (!hasTeamKey) continue;
        const len = JSON.stringify(o).length;
        if (len > bestLen) { best = o; bestLen = len; }
    }
    if (best) return best;
    // Last object that is not nested inside another object in the list (fallback that avoids returning
    // an inner finding/tool object when surrounding prose holds a single untagged JSON object).
    return objects[0];
}

function formatBlock(obj) {
    return "```" + TAG + "\n" + JSON.stringify(obj, null, 2) + "\n```";
}

function strList(v, maxItems) {
    const raw = Array.isArray(v) ? v : v == null || v === "" ? [] : [v];
    const out = [];
    for (const item of raw) {
        const s = typeof item === "string" ? item.trim() : item && typeof item === "object" ? String(item.path || item.file || item.url || item.ref || "").trim() : "";
        if (s && !out.includes(s)) out.push(s.length > 400 ? s.slice(0, 400) : s);
        if (maxItems && out.length >= maxItems) break;
    }
    return out;
}

function normalizeVerdict(v) {
    const s = String(v == null ? "" : v).trim().toLowerCase().replace(/[\s-]+/g, "_");
    if (["approve", "approved", "pass", "passed", "lgtm"].includes(s)) return REVIEW_OUTCOMES.APPROVED;
    if (["approve_with_findings", "approved_with_findings", "approved_with_non_blocking_findings", "approve_with_non_blocking_findings", "approved_with_nits"].includes(s)) return REVIEW_OUTCOMES.APPROVED_WITH_NON_BLOCKING_FINDINGS;
    if (["request_changes", "changes_required", "change_required", "revise", "revision_required", "reject", "rejected", "needs_changes"].includes(s)) return REVIEW_OUTCOMES.CHANGES_REQUIRED;
    if (["insufficient_evidence", "insufficient", "needs_evidence", "more_evidence"].includes(s)) return REVIEW_OUTCOMES.INSUFFICIENT_EVIDENCE;
    if (["blocked", "cannot_review", "unavailable"].includes(s)) return REVIEW_OUTCOMES.BLOCKED;
    if (["needs_human_decision", "needs_human", "human_decision", "escalate", "escalated"].includes(s)) return REVIEW_OUTCOMES.NEEDS_HUMAN_DECISION;
    return REVIEW_OUTCOMES.MALFORMED;
}

function normalizeSeverity(v) {
    const s = String(v == null ? "" : v).trim().toLowerCase();
    if (["critical", "crit", "blocker", "p0"].includes(s)) return "critical";
    if (["high", "major", "p1"].includes(s)) return "high";
    if (["medium", "moderate", "p2"].includes(s)) return "medium";
    if (["low", "minor", "p3"].includes(s)) return "low";
    if (["suggestion", "nit", "info", "suggest"].includes(s)) return "suggestion";
    return s || "medium";
}

function normalizeResolutionStatus(v) {
    const s = String(v == null ? "" : v).trim().toLowerCase().replace(/[\s-]+/g, "_");
    if (["verified", "fixed", "resolved", "cleared", "approved", "corrected"].includes(s)) return "verified";
    if (["withdrawn", "withdraw", "retracted", "dismissed", "invalid", "not_a_defect"].includes(s)) return "withdrawn";
    if (["upheld", "still_open", "unresolved", "not_fixed", "persists", "stands", "confirmed"].includes(s)) return "upheld";
    if (["partial", "partially_fixed"].includes(s)) return "partial";
    return s || "";
}

// Normalizes a reviewer's raw text (or parsed object) into a review result.
function normalizeReview(input, opts) {
    const options = opts || {};
    const blockingSeverities = Array.isArray(options.blockingSeverities) ? options.blockingSeverities : ["critical", "high", "medium"];
    const existingIds = Array.isArray(options.existingFindingIds) ? options.existingFindingIds : [];
    const rawText = typeof input === "string" ? input : input == null ? "" : JSON.stringify(input);
    const obj = typeof input === "string" ? extractTeamBlock(input) : input && typeof input === "object" ? input : null;
    if (!obj || typeof obj !== "object") {
        return {
            parsed: false, outcome: REVIEW_OUTCOMES.MALFORMED, verdictRaw: null, summary: "", findings: [],
            resolutions: [], verificationRequests: [], gateNotes: ["Reviewer output contained no parseable structured block."], rawText: clip(rawText, 8000)
        };
    }
    const verdictRaw = obj.verdict != null ? obj.verdict : obj.outcome != null ? obj.outcome : obj.decision;
    let outcome = normalizeVerdict(verdictRaw);
    const gateNotes = [];
    if (outcome === REVIEW_OUTCOMES.MALFORMED) gateNotes.push("Reviewer verdict is missing or not recognized.");

    const rawFindings = Array.isArray(obj.findings) ? obj.findings : [];
    const findings = [];
    const used = new Set();
    let auto = 0;
    for (const rf of rawFindings) {
        if (!rf || typeof rf !== "object") continue;
        let id = rf.id != null ? String(rf.id).trim() : "";
        if (!id) {
            do {
                auto += 1;
                id = "F" + auto;
            } while (used.has(id) || existingIds.includes(id));
        }
        if (used.has(id)) {
            auto += 1;
            id = id + "-" + auto;
        }
        used.add(id);
        const severity = normalizeSeverity(rf.severity);
        const files = strList(rf.files != null ? rf.files : rf.file, 12);
        const evidence = typeof rf.evidence === "string" ? rf.evidence.trim() : rf.evidence != null ? clip(JSON.stringify(rf.evidence), 1500) : "";
        const title = String(rf.title || rf.summary || "").trim() || firstLine(rf.explanation || "Finding", 120);
        const requirement = String(rf.requirement || rf.requirementId || "").trim();
        const explanation = String(rf.explanation || rf.details || "").trim();
        const recommendation = String(rf.recommendation || rf.correction || "").trim();
        const resolutionCriteria = String(rf.resolutionCriteria || rf.resolution_criteria || rf.verification || "").trim();
        const protocolDeficiency = severity !== "suggestion" && (!evidence || files.length === 0);
        findings.push({
            id, severity, title, requirement, files, evidence, explanation, recommendation, resolutionCriteria,
            status: typeof rf.status === "string" ? rf.status.trim().toLowerCase() : "open",
            blocking: blockingSeverities.includes(severity),
            protocolDeficiency,
            round: options.round != null ? options.round : null,
            source: "reviewer",
            rawStatus: rf.status != null ? String(rf.status) : ""
        });
    }

    const rawResolutions = Array.isArray(obj.resolutions) ? obj.resolutions : Array.isArray(obj.findingResolutions) ? obj.findingResolutions : [];
    const resolutions = [];
    for (const rr of rawResolutions) {
        if (!rr || typeof rr !== "object") continue;
        const fid = String(rr.findingId || rr.id || "").trim();
        if (!fid) continue;
        resolutions.push({
            findingId: fid,
            status: normalizeResolutionStatus(rr.status || rr.decision || rr.resolution),
            explanation: String(rr.explanation || rr.reason || "").trim()
        });
    }

    const rawRequests = Array.isArray(obj.verificationRequests) ? obj.verificationRequests : Array.isArray(obj.verification_requests) ? obj.verification_requests : [];
    const verificationRequests = [];
    for (const vr of rawRequests) {
        if (vr == null) continue;
        if (typeof vr === "string") verificationRequests.push({ reason: clip(vr, 500) });
        else if (typeof vr === "object") verificationRequests.push({ reason: clip(String(vr.reason || vr.description || "Reviewer requested verification"), 500), command: vr.command ? clip(String(vr.command), 500) : undefined });
    }

    const blockingFindings = findings.filter((f) => f.blocking && f.status !== "withdrawn");
    const deficient = findings.filter((f) => f.protocolDeficiency);
    if (APPROVAL_OUTCOMES.has(outcome)) {
        if (blockingFindings.length > 0) {
            gateNotes.push("Reviewer returned an approval verdict together with blocking findings; treated as CHANGES_REQUIRED.");
            outcome = REVIEW_OUTCOMES.CHANGES_REQUIRED;
        } else if (deficient.length > 0) {
            gateNotes.push("Reviewer findings lack required evidence or file references; treated as INSUFFICIENT_EVIDENCE.");
            outcome = REVIEW_OUTCOMES.INSUFFICIENT_EVIDENCE;
        }
    }
    if (outcome === REVIEW_OUTCOMES.APPROVED_WITH_NON_BLOCKING_FINDINGS && blockingFindings.length > 0) {
        outcome = REVIEW_OUTCOMES.CHANGES_REQUIRED;
    }

    return {
        parsed: true,
        outcome,
        verdictRaw: verdictRaw != null ? String(verdictRaw) : null,
        summary: String(obj.summary || obj.reason || "").trim(),
        findings,
        resolutions,
        verificationRequests,
        gateNotes,
        rawText: clip(rawText, 8000),
        reviewedRevision: obj.reviewedRevision || obj.revision || null
    };
}

function isApproval(outcome) {
    return APPROVAL_OUTCOMES.has(outcome);
}

function normalizeTaskReport(text) {
    const rawText = String(text || "");
    const obj = extractTeamBlock(rawText);
    if (!obj) {
        const summary = rawText.trim();
        return { structured: false, summary: clip(summary, 4000), status: "done", files: [], testsRun: [], messages: [], responses: [], notes: [], rawText: clip(rawText, 8000) };
    }
    const status = ["done", "blocked", "needs_input", "failed"].includes(String(obj.status || "").toLowerCase()) ? String(obj.status).toLowerCase() : "done";
    return {
        structured: true,
        summary: String(obj.summary || "").trim(),
        status,
        files: strList(obj.files_changed || obj.filesChanged || obj.files, 30),
        testsRun: strList(obj.tests_run || obj.testsRun || obj.tests, 20),
        messages: Array.isArray(obj.messages) ? obj.messages.filter((m) => m && typeof m === "object") : [],
        responses: Array.isArray(obj.requests || obj.responses) ? obj.requests || obj.responses : [],
        notes: strList(obj.notes, 10),
        rawText: clip(rawText, 8000)
    };
}

function normalizeDeveloperResponses(report, openFindingIds) {
    const ids = new Set(Array.isArray(openFindingIds) ? openFindingIds : []);
    const out = [];
    const raw = report && Array.isArray(report.responses) ? report.responses : [];
    for (const r of raw) {
        if (!r || typeof r !== "object") continue;
        const findingId = String(r.findingId || r.id || "").trim();
        if (!findingId || !ids.has(findingId)) continue;
        const actionRaw = String(r.action || r.response || "").toLowerCase();
        const action = ["accept", "correct", "corrected", "fix", "fixed", "dispute", "disputed", "reject", "counter"].includes(actionRaw)
            ? (["dispute", "disputed", "reject", "counter"].includes(actionRaw) ? "dispute" : "accept")
            : "accept";
        out.push({
            findingId,
            action,
            explanation: String(r.explanation || r.reason || "").trim(),
            evidence: typeof r.evidence === "string" ? r.evidence.trim() : r.evidence != null ? clip(JSON.stringify(r.evidence), 1500) : ""
        });
    }
    return out;
}

// M3 helpers kept here so all structured contracts live in one module.
function normalizePlan(text) {
    const obj = extractTeamBlock(String(text || ""));
    if (!obj) return { parsed: false, tasks: [], interfaces: [], decisions: [], rawText: clip(String(text || ""), 8000) };
    const tasks = Array.isArray(obj.tasks) ? obj.tasks.filter((t) => t && typeof t === "object") : [];
    const interfaces = Array.isArray(obj.interfaces) ? obj.interfaces.filter((i) => i && typeof i === "object") : [];
    const decisions = Array.isArray(obj.decisions) ? obj.decisions.filter((d) => d && typeof d === "object") : [];
    return {
        parsed: tasks.length > 0,
        goal: String(obj.goal || "").trim(),
        approach: String(obj.approach || "").trim(),
        architectureImpact: Boolean(obj.architecture_impact || obj.architectureImpact),
        scopeGuard: String(obj.scope_guard || obj.scopeGuard || "").trim(),
        tasks, interfaces, decisions, rawText: clip(String(text || ""), 8000)
    };
}

function normalizeOrchestratorDecision(text) {
    const obj = extractTeamBlock(String(text || ""));
    if (!obj) return { parsed: false, decision: "malformed", reason: "", instructions: "", rawText: clip(String(text || ""), 8000) };
    const raw = String(obj.decision || obj.verdict || "").toLowerCase();
    const decision = ["continue", "revise", "complete", "escalate"].includes(raw) ? raw : "malformed";
    return {
        parsed: decision !== "malformed",
        decision,
        reason: String(obj.reason || obj.summary || "").trim(),
        instructions: String(obj.instructions || obj.next_step || obj.next || "").trim(),
        acceptanceCheck: String(obj.acceptance_check || obj.acceptanceCheck || "").trim(),
        rawText: clip(String(text || ""), 8000)
    };
}

module.exports = {
    TAG,
    REVIEW_OUTCOMES,
    APPROVAL_OUTCOMES,
    extractTeamBlock,
    formatBlock,
    normalizeReview,
    isApproval,
    normalizeTaskReport,
    normalizeDeveloperResponses,
    normalizePlan,
    normalizeOrchestratorDecision,
    normalizeSeverity
};
