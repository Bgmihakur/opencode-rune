// Budget controller: coordinator-level turn dispatch reservations + limits, with honest
// enforcement labels. True per-request physical caps are enforced pre-dispatch by the Athelia
// runtime plugin when workspace/task budgets are configured; coordinator polling + interrupt is a
// supplementary best-effort mid-turn stop. See ATH-ELIA-ARCH-03 reports 03-ARCHITECTURAL-DESIGN.md §12.2
// and 04-REVIEWER-IMPLEMENTATION.md (M2).

const { makeId, isoTime } = require("./util");

function limit(v) {
    const n = Number(v);
    return Number.isFinite(n) && n > 0 ? n : 0;
}

function normalizeLimits(teamBudget, agentBudget) {
    const t = teamBudget || {};
    const a = agentBudget || {};
    return {
        team: { maxCostUsd: limit(t.maxCostUsd), maxTokens: limit(t.maxTokens), maxRequests: limit(t.maxRequests) },
        agent: { maxCostUsd: limit(a.maxCostUsd), maxTokens: limit(a.maxTokens), maxRequests: limit(a.maxRequests), maxSteps: limit(a.maxSteps) }
    };
}

function sumReservations(reservations, agentId) {
    const out = { costUsd: 0, requests: 0 };
    for (const r of reservations || []) {
        if (!r) continue;
        if (agentId && r.agentId !== agentId) continue;
        out.costUsd += Number(r.estimatedCostUsd || 0);
        out.requests += Number(r.estimatedRequests || 1);
    }
    return out;
}

function active(run) {
    return run && run.budget && Array.isArray(run.budget.reservations) ? run.budget.reservations.filter((r) => r.kind === "reserved") : [];
}

function unresolved(run) {
    return run && run.budget && Array.isArray(run.budget.reservations) ? run.budget.reservations.filter((r) => r.kind === "unresolved") : [];
}

function committed(run, ledger, agentId) {
    const settled = agentId && ledger.agents[agentId] ? ledger.agents[agentId].usage : ledger.total;
    const activeRes = sumReservations(active(run), agentId);
    const unres = sumReservations(unresolved(run), agentId);
    return {
        costUsd: settled.costUsd + activeRes.costUsd + unres.costUsd,
        tokens: settled.tokens,
        requests: settled.requests + activeRes.requests + unres.requests,
        steps: settled.steps,
        settledCostUsd: settled.costUsd,
        settledTokens: settled.tokens,
        settledRequests: settled.requests,
        activeReservedCostUsd: activeRes.costUsd,
        activeReservedRequests: activeRes.requests,
        unresolvedCostUsd: unres.costUsd,
        unresolvedRequests: unres.requests
    };
}

function firstLimit(limits, c, codePrefix, label) {
    if (limits.maxCostUsd > 0 && c.costUsd >= limits.maxCostUsd) {
        return { code: codePrefix + "_cost_limit", message: label + " cost limit reached ($" + c.costUsd.toFixed(6) + " / $" + limits.maxCostUsd.toFixed(6) + ", including reservations)" };
    }
    if (limits.maxTokens > 0 && c.tokens >= limits.maxTokens) {
        return { code: codePrefix + "_token_limit", message: label + " token limit reached (" + Math.round(c.tokens) + " / " + limits.maxTokens + " tokens)" };
    }
    if (limits.maxRequests > 0 && c.requests >= limits.maxRequests) {
        return { code: codePrefix + "_request_limit", message: label + " request limit reached (" + c.requests + " / " + limits.maxRequests + " request units)" };
    }
    return null;
}

// Gate before dispatching a model turn. A reservation is created only when allowed.
function reserve(run, opts) {
    const ledger = opts.ledger;
    const agentId = opts.agentId || null;
    const agentCfg = run.config && run.config.team ? run.config.team.agents.find((a) => a.id === agentId) : null;
    const limits = normalizeLimits(run.config.team.policy.teamBudget, agentCfg ? agentCfg.budget : null);
    const est = { costUsd: Math.max(0, Number(opts.estimate && opts.estimate.costUsd) || 0), requests: Math.max(1, Number(opts.estimate && opts.estimate.requests) || 1), tokens: Math.max(0, Number(opts.estimate && opts.estimate.tokens) || 0) };

    for (const [scope, lim, l] of [["team", limits.team, "Team"], ["agent", limits.agent, "Agent " + (agentId || "unknown")]]) {
        const c = committed(run, ledger, scope === "agent" ? agentId : null);
        const hit = firstLimit(lim, c, scope, l);
        if (hit) return { ok: false, ...hit, scope, committed: c, limits: lim };
        if (lim.maxSteps > 0 && scope === "agent" && c.steps >= lim.maxSteps) {
            return { ok: false, code: "agent_step_limit", message: l + " step limit reached (" + c.steps + " / " + lim.maxSteps + " steps)", scope, committed: c, limits: lim };
        }
        if (lim.maxCostUsd > 0 && c.costUsd + est.costUsd > lim.maxCostUsd) {
            return { ok: false, code: scope + "_cost_limit", message: l + " cost reservation would exceed the limit ($" + (c.costUsd + est.costUsd).toFixed(6) + " > $" + lim.maxCostUsd.toFixed(6) + ")", scope, committed: c, limits: lim };
        }
        if (lim.maxTokens > 0 && est.tokens > 0 && c.tokens + est.tokens > lim.maxTokens) {
            return { ok: false, code: scope + "_token_limit", message: l + " token reservation would exceed the limit", scope, committed: c, limits: lim };
        }
        if (lim.maxRequests > 0 && c.requests + est.requests > lim.maxRequests) {
            return { ok: false, code: scope + "_request_limit", message: l + " request limit would be exceeded by this turn (" + (c.requests + est.requests) + " > " + lim.maxRequests + ")", scope, committed: c, limits: lim };
        }
    }
    if (!run.budget) run.budget = { reservations: [], unresolved: [] };
    if (!Array.isArray(run.budget.reservations)) run.budget.reservations = [];
    const reservation = {
        reservationId: makeId("rsv"),
        runId: run.runId,
        agentId,
        sessionKey: opts.sessionKey || null,
        purpose: opts.purpose || "turn",
        estimatedCostUsd: est.costUsd,
        estimatedRequests: est.requests,
        estimatedTokens: est.tokens,
        createdAt: isoTime(opts.nowMs),
        kind: "reserved"
    };
    run.budget.reservations.push(reservation);
    return { ok: true, reservation, enforcement: enforcementInfo(run, limits) };
}

function settle(run, reservationId, outcome) {
    const list = run && run.budget && Array.isArray(run.budget.reservations) ? run.budget.reservations : [];
    const r = list.find((x) => x.reservationId === reservationId && x.kind === "reserved");
    if (!r) return null;
    const status = outcome && outcome.status === "unresolved" ? "unresolved" : "settled";
    if (status === "unresolved") {
        r.kind = "unresolved";
        r.unresolvedReason = (outcome && outcome.reason) || "turn ended without settled usage";
        r.resolvedAt = isoTime(outcome && outcome.nowMs);
    } else {
        r.kind = "settled";
        r.settledAt = isoTime(outcome && outcome.nowMs);
        if (outcome && outcome.actual) {
            r.actualRequests = Number(outcome.actual.requests) || 0;
            r.actualCostUsd = Number(outcome.actual.costUsd) || 0;
            r.actualTokens = Number(outcome.actual.tokens) || 0;
        }
    }
    return r;
}

// Reconciles unresolved reservations for a session once actual usage was read from messages.
function reconcile(run, sessionKey) {
    let changed = 0;
    for (const r of run && run.budget && Array.isArray(run.budget.reservations) ? run.budget.reservations : []) {
        if (r.kind === "unresolved" && r.sessionKey === sessionKey) {
            r.kind = "settled";
            r.reconciledFromUsage = true;
            r.resolvedAt = isoTime();
            changed += 1;
        }
    }
    return changed;
}

function enforcementInfo(run, limits) {
    return {
        dispatchGate: "coordinator-hard",
        physicalRequestCap: limits.team.maxRequests > 0 || limits.agent.maxRequests > 0 || limits.team.maxCostUsd > 0 || limits.team.maxTokens > 0 ? "runtime-pre-dispatch-when-policy-configured; coordinator reservation gate otherwise" : "none",
        midTurnMonitoring: "best-effort polling + interrupt",
        note: "Coordinator blocks new turns when settled usage + reservations + unresolved usage reach a limit. A single turn can emit multiple physical model requests inside the engine; configure the Athelia runtime workspace/task budget for pre-dispatch physical request enforcement."
    };
}

// Supplementary mid-turn check: called after refreshing ledger during polling; returns a breach if
// settled usage has already reached/exceeded a limit so the coordinator can interrupt.
function midTurnBreach(run, ledger, agentId) {
    const agentCfg = run.config && run.config.team ? run.config.team.agents.find((a) => a.id === agentId) : null;
    const limits = normalizeLimits(run.config.team.policy.teamBudget, agentCfg ? agentCfg.budget : null);
    for (const [scope, lim, l] of [["team", limits.team, "Team"], ["agent", limits.agent, "Agent " + (agentId || "unknown")]]) {
        const c = committed(run, ledger, scope === "agent" ? agentId : null);
        const hit = firstLimit(lim, c, scope, l);
        if (hit) return { ...hit, scope, committed: c };
        if (scope === "agent" && lim.maxSteps > 0 && c.steps > lim.maxSteps) {
            return { code: "agent_step_limit", message: l + " step limit exceeded (" + c.steps + " / " + lim.maxSteps + ")", scope, committed: c };
        }
    }
    return null;
}

// Explicit exposure summary (C4): separates logical agent turns from physical model requests
// (assistant messages with usage), reports settled, reserved and unresolved/cancelled exposure per
// team and per agent, and computes remaining headroom. Team limits remain turn-boundary limits
// with best-effort mid-turn enforcement (see enforcementInfo) until runtime physical pre-dispatch
// budget policy is configured; they never claim to be a hard provider-level request cap.
function exposure(run, ledger) {
    const team = run.config.team;
    const limits = normalizeLimits(team.policy.teamBudget, null);
    const c = committed(run, ledger, null);
    const perAgent = {};
    for (const a of team.agents || []) {
        const ca = committed(run, ledger, a.id);
        const la = normalizeLimits(team.policy.teamBudget, a.budget || null);
        perAgent[a.id] = {
            logicalTurns: (run.events || []).filter((e) => e.type === "turn.sent" && e.agentId === a.id).length,
            physicalRequests: ca.settledRequests,
            settledRequests: ca.settledRequests, reservedRequests: ca.activeReservedRequests, unresolvedRequests: ca.unresolvedRequests,
            settledCostUsd: ca.settledCostUsd, reservedCostUsd: ca.activeReservedCostUsd, unresolvedCostUsd: ca.unresolvedCostUsd,
            remainingRequests: la.agent.maxRequests > 0 ? Math.max(0, la.agent.maxRequests - ca.requests) : null,
            remainingCostUsd: la.agent.maxCostUsd > 0 ? Math.max(0, la.agent.maxCostUsd - ca.costUsd) : null
        };
    }
    const turnsSent = (run.events || []).filter((e) => e.type === "turn.sent").length;
    return {
        logicalTurns: turnsSent,
        physicalRequests: c.settledRequests,
        settledRequests: c.settledRequests, settledCostUsd: c.settledCostUsd, settledTokens: c.settledTokens,
        reservedRequests: c.activeReservedRequests, reservedCostUsd: c.activeReservedCostUsd,
        unresolvedRequests: c.unresolvedRequests, unresolvedCostUsd: c.unresolvedCostUsd,
        totalExposureRequests: c.requests, totalExposureCostUsd: c.costUsd,
        teamLimits: limits.team,
        remainingRequests: limits.team.maxRequests > 0 ? Math.max(0, limits.team.maxRequests - c.requests) : null,
        remainingCostUsd: limits.team.maxCostUsd > 0 ? Math.max(0, limits.team.maxCostUsd - c.costUsd) : null,
        perAgent,
        enforcement: enforcementInfo(run, limits)
    };
}

module.exports = { normalizeLimits, committed, active, unresolved, reserve, settle, reconcile, midTurnBreach, enforcementInfo, exposure };
