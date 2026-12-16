// Usage aggregation from real engine messages. Idempotent: recomputing from messages never
// double-counts; failed attempts are an outcome dimension, not an extra spend category.

const { clone } = require("./util");

const CATEGORIES = ["orchestration", "implementation", "review", "research", "testing", "communication", "integration"];

function emptyUsage() {
    return { costUsd: 0, tokens: 0, input: 0, output: 0, reasoning: 0, cacheRead: 0, cacheWrite: 0, requests: 0, steps: 0 };
}

function num(v) {
    const n = Number(v);
    return Number.isFinite(n) && n > 0 ? n : 0;
}

function addUsage(target, u) {
    target.costUsd += num(u.costUsd);
    target.tokens += num(u.tokens);
    target.input += num(u.input);
    target.output += num(u.output);
    target.reasoning += num(u.reasoning);
    target.cacheRead += num(u.cacheRead);
    target.cacheWrite += num(u.cacheWrite);
    target.requests += num(u.requests);
    target.steps += num(u.steps);
    return target;
}

function usageFromMessages(messages) {
    const u = emptyUsage();
    const seen = new Set();
    for (const m of Array.isArray(messages) ? messages : []) {
        if (!m || m.type !== "assistant") continue;
        if (m.id) {
            if (seen.has(m.id)) continue;
            seen.add(m.id);
        }
        const tok = m.tokens && typeof m.tokens === "object" ? m.tokens : {};
        const cache = tok.cache && typeof tok.cache === "object" ? tok.cache : {};
        u.requests += 1;
        u.steps += 1;
        u.costUsd += num(m.cost);
        u.input += num(tok.input);
        u.output += num(tok.output);
        u.reasoning += num(tok.reasoning);
        u.cacheRead += num(cache.read);
        u.cacheWrite += num(cache.write);
    }
    u.tokens = u.input + u.output + u.reasoning + u.cacheRead + u.cacheWrite;
    return u;
}

// Builds totals from run.sessions[].usage (each refreshed from messages by the session adapter).
function buildLedger(run) {
    const total = emptyUsage();
    const categories = {};
    for (const c of CATEGORIES) categories[c] = emptyUsage();
    const agents = {};
    const sessions = {};
    const failed = [];
    const rows = run && run.sessions ? Object.keys(run.sessions) : [];
    for (const key of rows) {
        const s = run.sessions[key];
        const u = s && s.usage ? s.usage : emptyUsage();
        const cat = CATEGORIES.includes(s && s.category) ? s.category : "implementation";
        addUsage(total, u);
        addUsage(categories[cat], u);
        sessions[key] = { agentId: s.agentId || null, category: cat, sessionId: s.sessionId || null, usage: clone(u), status: s.status || null };
        if (s.agentId) {
            if (!agents[s.agentId]) agents[s.agentId] = { usage: emptyUsage(), sessions: [] };
            addUsage(agents[s.agentId].usage, u);
            agents[s.agentId].sessions.push(key);
        }
        if (s.status === "failed" || s.status === "interrupted" || s.error) {
            failed.push({ sessionKey: key, agentId: s.agentId || null, category: cat, status: s.status || "failed", usage: clone(u), error: s.error || null });
        }
    }
    return {
        total,
        categories,
        agents,
        sessions,
        outcomes: { failedSessions: failed, failedAttempts: failed.length, failedCostUsd: failed.reduce((n, f) => n + num(f.usage.costUsd), 0), failedTokens: failed.reduce((n, f) => n + num(f.usage.tokens), 0), failedRequests: failed.reduce((n, f) => n + num(f.usage.requests), 0) },
        enforcementNote: "Total spend is counted once under its activity category; failed attempts are reported separately as outcomes and are not added again to the total."
    };
}

function formatUsageShort(u) {
    const x = u || emptyUsage();
    return "$" + x.costUsd.toFixed(4) + " · " + Math.round(x.tokens) + " tok · " + x.requests + " req";
}

module.exports = { CATEGORIES, emptyUsage, addUsage, usageFromMessages, buildLedger, formatUsageShort };
