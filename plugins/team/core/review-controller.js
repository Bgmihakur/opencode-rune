// Review controller: Mandatory Review Gate, finding lifecycle, dispute handling and
// revision-bound approval validation. Pure logic relative to the run state.

const { normalizeReview, isApproval, REVIEW_OUTCOMES } = require("./protocol");
const { sha256Hex, isoTime } = require("./util");
const { isBlockingSeverity } = require("./team-config");

function reviewerAgent(run) {
    return run && run.config && run.config.team ? run.config.team.agents.find((a) => a.role === "reviewer") || null : null;
}

function blockingFindings(run) {
    const sev = run && run.config && run.config.team ? run.config.team.policy.blockingSeverities : ["critical", "high", "medium"];
    return (run.findings || []).filter((f) => ["open", "disputed", "upheld", "unresolved"].includes(f.status) && sev.includes(f.severity));
}

function unresolvedDisputes(run) {
    return (run.findings || []).filter((f) => f.status === "disputed" || f.status === "upheld" || f.status === "unresolved");
}

// Whether a review is required for the given trigger under the configured review policy.
function reviewRequired(run, trigger) {
    const team = run.config.team;
    const policy = team.policy.reviewPolicy;
    if (!reviewerAgent(run)) return { required: false, reason: "no reviewer configured" };
    if (trigger === "manual") return { required: true, reason: "manual review requested" };
    if (policy === "on_demand") return { required: false, reason: "review policy is on demand" };
    if (policy === "on_failure") {
        if (trigger === "verification_failure" || trigger === "blocked") return { required: true, reason: "review on failure: " + trigger };
        // Once a reviewer has requested changes, the correction must be cleared by the reviewer even
        // if deterministic verification now passes.
        const reviews = run.reviews || [];
        const last = reviews.length ? reviews[reviews.length - 1] : null;
        const engaged = (last && !isApproval(last.outcome)) || blockingFindings(run).length > 0 || unresolvedDisputes(run).length > 0;
        if (engaged) return { required: true, reason: "review on failure: reviewer already engaged and clearance is outstanding" };
        return { required: false, reason: "review policy is on failure only and verification has not failed" };
    }
    if (trigger === "completion" || trigger === "verification_failure" || trigger === "blocked") {
        return { required: true, reason: "review policy " + policy + " requires reviewer clearance" };
    }
    return { required: true, reason: "review policy " + policy };
}

function nextFindingId(run) {
    run.counters = run.counters || {};
    let n = Number(run.counters.finding) || 0;
    const existing = new Set((run.findings || []).map((f) => f.id));
    do {
        n += 1;
        run.counters.finding = n;
    } while (existing.has("F" + n));
    return "F" + n;
}

function normalizeForContext(run, rawText, round, review) {
    const existing = (run.findings || []).map((f) => f.id);
    return normalizeReview(rawText, { blockingSeverities: run.config.team.policy.blockingSeverities, existingFindingIds: existing, round });
}

function sameFindingContent(a, b) {
    return String(a.title || "").trim().toLowerCase() === String(b.title || "").trim().toLowerCase() &&
        (a.files || []).join("|") === (b.files || []).join("|");
}

// Merges a normalized review into run state. Returns { review, outcome, gateNotes, unresolved, approvals }.
function applyReview(run, normalized, meta) {
    const round = meta.round;
    const nowMs = meta.nowMs || Date.now();
    const team = run.config.team;
    const byId = {};
    for (const f of run.findings || []) byId[f.id] = f;
    const resolutions = normalized.resolutions || [];
    const resById = {};
    for (const r of resolutions) resById[r.findingId] = r;

    // 1) Apply explicit resolutions to existing findings.
    const newlyReviewedIds = [];
    for (const r of resolutions) {
        const f = byId[r.findingId];
        if (!f) continue;
        f.lastSeenRound = round;
        f.revisedAtRevision = meta.revision || null;
        if (r.status === "verified") {
            f.status = "verified";
            f.resolvedInRound = round;
            f.resolutionNote = r.explanation || "Reviewer verified the correction on this revision.";
        } else if (r.status === "withdrawn") {
            f.status = "withdrawn";
            f.resolvedInRound = round;
            f.resolutionNote = r.explanation || "Reviewer withdrew the finding.";
        } else if (r.status === "upheld") {
            f.status = f.disputed ? "upheld" : "open";
            f.resolutionNote = r.explanation || "Reviewer upheld the finding.";
            newlyReviewedIds.push(f.id);
        } else {
            // not_fixed / partial / unknown -> still open
            f.status = "open";
            f.resolutionNote = r.explanation || "Reviewer reported the finding is not fully resolved.";
            newlyReviewedIds.push(f.id);
        }
        f.resolution = { status: r.status, explanation: r.explanation || "", round, revision: meta.revision || null, ts: isoTime(nowMs) };
    }

    // 2) Merge current-round findings (new issues or repeats). Reused ids with different content get new ids.
    const newOnes = [];
    let outcome = normalized.outcome;
    const gateNotes = (normalized.gateNotes || []).slice();
    for (const nf of normalized.findings) {
        let existing = byId[nf.id];
        if (existing && !sameFindingContent(existing, nf)) {
            const nid = nextFindingId(run);
            nf.id = nid;
            existing = null;
        }
        if (existing) {
            existing.lastSeenRound = round;
            existing.revision = meta.revision || null;
            existing.evidence = nf.evidence || existing.evidence;
            existing.explanation = nf.explanation || existing.explanation;
            existing.recommendation = nf.recommendation || existing.recommendation;
            existing.resolutionCriteria = nf.resolutionCriteria || existing.resolutionCriteria;
            existing.requirement = nf.requirement || existing.requirement;
            existing.severity = nf.severity || existing.severity;
            existing.blocking = isBlockingSeverity(existing.severity, team);
            if (resById[existing.id]) {
                // Resolution already determined above; if resolution says verified but reviewer listed it open, open wins.
                if (resById[existing.id].status === "verified" && existing.blocking) {
                    existing.status = "open";
                    gateNotes.push("Reviewer listed " + existing.id + " as a resolution=verified and also as an open finding; treated as open.");
                }
            } else if (existing.status === "disputed") {
                existing.status = "upheld";
                gateNotes.push("Disputed finding " + existing.id + " was listed again without a withdrawal; treated as upheld.");
            } else if (existing.status === "verified" || existing.status === "withdrawn") {
                // Reviewer says it's still present -> reopen.
                existing.status = "open";
            }
        } else {
            if (!nf.id || byId[nf.id]) nf.id = nextFindingId(run);
            const rec = {
                id: nf.id,
                severity: nf.severity,
                title: nf.title,
                requirement: nf.requirement || "",
                files: nf.files || [],
                evidence: nf.evidence || "",
                explanation: nf.explanation || "",
                recommendation: nf.recommendation || "",
                resolutionCriteria: nf.resolutionCriteria || "",
                status: "open",
                blocking: isBlockingSeverity(nf.severity, team),
                protocolDeficiency: Boolean(nf.protocolDeficiency),
                source: "reviewer",
                firstSeenRound: round,
                lastSeenRound: round,
                revision: meta.revision || null,
                createdAt: isoTime(nowMs)
            };
            run.findings.push(rec);
            byId[rec.id] = rec;
            newOnes.push(rec);
        }
    }
    for (const rec of newOnes) newlyReviewedIds.push(rec.id);

    // 3) Approval sanity gates.
    const blockingCurrent = () => (run.findings || []).filter((f) => f.blocking && ["open", "disputed", "upheld", "unresolved"].includes(f.status));
    if (outcome === REVIEW_OUTCOMES.APPROVED || outcome === REVIEW_OUTCOMES.APPROVED_WITH_NON_BLOCKING_FINDINGS) {
        const disputes = (run.findings || []).filter((f) => f.disputed && ["disputed", "upheld", "unresolved"].includes(f.status));
        if (blockingCurrent().length > 0) {
            outcome = REVIEW_OUTCOMES.CHANGES_REQUIRED;
            gateNotes.push("Blocking findings remain open; approval gate converted the review to CHANGES_REQUIRED.");
        }
        const missingEvidence = (run.findings || []).filter((f) => f.protocolDeficiency && ["open", "disputed", "upheld"].includes(f.status));
        if (missingEvidence.length > 0 && (outcome === REVIEW_OUTCOMES.APPROVED || outcome === REVIEW_OUTCOMES.APPROVED_WITH_NON_BLOCKING_FINDINGS)) {
            outcome = REVIEW_OUTCOMES.INSUFFICIENT_EVIDENCE;
            gateNotes.push("Open findings lack required evidence files: " + missingEvidence.map((f) => f.id).join(", "));
        }
        // An unresolved dispute takes precedence over request-changes: a human/orchestrator must decide.
        if (disputes.length > 0) {
            outcome = REVIEW_OUTCOMES.NEEDS_HUMAN_DECISION;
            gateNotes.push("Reviewer approval cannot clear disputed findings without an explicit resolution: " + disputes.map((f) => f.id).join(", "));
        }
        if (outcome === REVIEW_OUTCOMES.APPROVED || outcome === REVIEW_OUTCOMES.APPROVED_WITH_NON_BLOCKING_FINDINGS) {
            // Explicit approval of this exact revision clears prior non-disputed open findings not re-listed.
            for (const f of run.findings || []) {
                if (f.status === "open" && !newlyReviewedIds.includes(f.id) && !f.protocolDeficiency) {
                    f.status = "verified";
                    f.resolvedInRound = round;
                    f.resolutionNote = "Cleared by the reviewer's explicit approval of revision " + (meta.revision || "unknown") + ".";
                    f.resolution = { status: "verified", explanation: f.resolutionNote, round, revision: meta.revision || null, ts: isoTime(nowMs), clearedByApproval: true };
                }
            }
        }
    }
    // Disputed findings still disputed after the round (no resolution) remain disputed; reviewer request_changes
    // is fine with that. A dispute that was upheld is marked upheld + unresolved.
    for (const f of run.findings || []) {
        if (f.status === "upheld") f.unresolved = true;
        if (f.status === "disputed" && round >= run.config.team.policy.maxReviewRounds && round > 0) {
            // Leave as disputed; the coordinator turns exhausted rounds into an explicit unresolved state.
        }
    }

    const review = {
        id: "rev_" + round + "_" + (run.reviews.length + 1),
        round,
        ts: isoTime(nowMs),
        sessionKey: meta.sessionKey || null,
        outcome,
        parsedOutcome: normalized.outcome,
        verdictRaw: normalized.verdictRaw || null,
        summary: normalized.summary || "",
        gateNotes,
        reviewedRevision: meta.revision || null,
        verificationFingerprint: meta.verificationFingerprint || null,
        requirementsRevision: meta.requirementsRevision || null,
        findingIds: (normalized.findings || []).map((f) => f.id),
        resolutionIds: resolutions.map((r) => r.findingId),
        verificationRequests: normalized.verificationRequests || [],
        rawText: normalized.rawText || "",
        malformed: outcome === REVIEW_OUTCOMES.MALFORMED
    };
    run.reviews.push(review);
    return { review, outcome, gateNotes, unresolved: unresolvedDisputes(run), blockingOpen: blockingCurrent(), approvals: isApproval(outcome) };
}

function applyDeveloperResponses(run, responses, round) {
    const nowMs = Date.now();
    for (const r of responses || []) {
        const f = (run.findings || []).find((x) => x.id === r.findingId);
        if (!f) continue;
        f.developerResponse = { action: r.action, explanation: r.explanation || "", evidence: r.evidence || "", round, ts: isoTime(nowMs) };
        if (r.action === "dispute") {
            if (f.status === "open") f.status = "disputed";
            f.disputed = true;
        } else {
            // Developer accepted/corrected; the reviewer decides whether it is actually fixed.
            f.disputed = false;
        }
    }
    return run.findings || [];
}

// Computes the revision bound to an approval: current workspace manifest + verification fingerprint.
function computeRevision(manifestDigest, verificationFingerprint) {
    return sha256Hex(String(manifestDigest || "no-manifest") + "|" + String(verificationFingerprint || "no-verification"));
}

// Validates the latest approval against the current revision and deterministic verification.
function validateApproval(run, currentRevision, latestVerification, opts) {
    const reasons = [];
    const approvals = (run.reviews || []).filter((r) => isApproval(r.outcome));
    const last = approvals.length ? approvals[approvals.length - 1] : null;
    if (!last) reasons.push("no_review_approval");
    else if (last.reviewedRevision !== currentRevision) reasons.push("revision_changed_after_review");
    const reqRev = run.requirementsRevision || null;
    if (last && reqRev && last.requirementsRevision && last.requirementsRevision !== reqRev) reasons.push("requirements_changed_after_review");
    const blocking = blockingFindings(run);
    if (blocking.length) reasons.push("blocking_findings_open:" + blocking.map((f) => f.id).join(","));
    const disputes = unresolvedDisputes(run);
    if (disputes.length) reasons.push("unresolved_disagreement:" + disputes.map((f) => f.id).join(","));
    const verifyRequired = run.config.team.policy.requireVerification && Boolean(run.config.team.verifyCommand);
    if (verifyRequired && (!latestVerification || latestVerification.skipped || latestVerification.ok !== true)) {
        reasons.push("verification_not_passed");
    }
    if (!approvals.length && run.config.team.policy.reviewPolicy === "on_failure") {
        // No review approval needed when verification passed under on_failure policy.
        if (latestVerification && latestVerification.ok === true) return { valid: false, notRequired: true, reasons: ["review_not_required_by_policy"], lastApproval: null };
    }
    const valid = reasons.length === 0;
    if (!valid) {
        // The latest approval is invalidated by ANY failed validation reason (changed revision,
        // failed/missing verification, open blocking finding, unresolved dispute). Earlier approvals
        // already invalidated stay invalidated.
        if (last && !last.invalidated) {
            last.invalidated = true;
            last.invalidatedAt = isoTime(opts && opts.nowMs);
            last.invalidationReasons = reasons;
        }
        for (const a of approvals) {
            if (a.reviewedRevision !== currentRevision && !a.invalidated) {
                a.invalidated = true;
                a.invalidatedAt = isoTime(opts && opts.nowMs);
                a.invalidationReasons = reasons;
            }
        }
    }
    return { valid, notRequired: false, reasons, lastApproval: last, currentRevision, blocking };
}

module.exports = {
    reviewerAgent,
    blockingFindings,
    unresolvedDisputes,
    reviewRequired,
    normalizeForContext,
    applyReview,
    applyDeveloperResponses,
    computeRevision,
    validateApproval,
    nextFindingId
};
