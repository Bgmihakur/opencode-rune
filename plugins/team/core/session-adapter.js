// Agent session adapter: wraps the OpenCode v2 REST API and normalizes messages. One engine
// session per participating agent/task. Pure relative to an injected `request(method, path, body)`
// transport (Rune Server.RequestAsync or Node fetch in tests).

const { clip, makeId } = require("./util");
const { usageFromMessages } = require("./ledger");

class SessionError extends Error {
    constructor(message, code, status) {
        super(message);
        this.name = "SessionError";
        this.code = code || "session_error";
        this.status = status || 0;
    }
}

function unwrap(json) {
    if (json && typeof json === "object" && Object.prototype.hasOwnProperty.call(json, "data")) return json.data;
    return json;
}

function rolePermissionRules(agent) {
    const access = agent && agent.access ? agent.access : { workspace: "edit", network: false, approval: "inherit" };
    const network = Boolean(access.network);
    if (access.workspace !== "edit") {
        // Explicit read-only allowlist: default deny blocks edits, shell, subagents, custom/MCP tools.
        const rules = [
            { action: "*", resource: "*", effect: "deny" },
            { action: "read", resource: "*", effect: "allow" },
            { action: "glob", resource: "*", effect: "allow" },
            { action: "grep", resource: "*", effect: "allow" },
            { action: "list", resource: "*", effect: "allow" }
        ];
        if (network) {
            rules.push({ action: "webfetch", resource: "*", effect: "allow" });
            rules.push({ action: "websearch", resource: "*", effect: "allow" });
        }
        return rules;
    }
    const rules = [
        { action: "*", resource: "*", effect: "allow" },
        { action: "subagent", resource: "*", effect: "deny" },
        { action: "task", resource: "*", effect: "deny" },
        { action: "browser", resource: "*", effect: "deny" }
    ];
    if (!network) {
        rules.push({ action: "webfetch", resource: "*", effect: "deny" });
        rules.push({ action: "websearch", resource: "*", effect: "deny" });
    }
    if (access.approval === "ask") {
        rules.push({ action: "edit", resource: "*", effect: "ask" });
        rules.push({ action: "shell", resource: "*", effect: "ask" });
    } else if (access.approval === "never") {
        rules.push({ action: "edit", resource: "*", effect: "allow" });
        rules.push({ action: "shell", resource: "*", effect: "allow" });
    }
    return rules;
}

function engineAgentFor(agent) {
    return agent && agent.access && agent.access.workspace === "edit" ? "build" : "plan";
}

function simplifyMessages(rawDesc) {
    const list = Array.isArray(rawDesc) ? rawDesc : [];
    const out = [];
    for (const m of list) {
        if (!m || typeof m !== "object") continue;
        const created = m.time && typeof m.time.created === "number" ? m.time.created : 0;
        if (m.type === "assistant") {
            const content = Array.isArray(m.content) ? m.content : [];
            const texts = [];
            const toolCalls = [];
            for (const p of content) {
                if (!p || typeof p !== "object") continue;
                if (p.type === "text" && typeof p.text === "string") texts.push(p.text);
                else if (p.type === "tool") {
                    const st = p.state && typeof p.state === "object" ? p.state.status || p.state.kind || p.state.type || "" : "";
                    toolCalls.push({ name: p.name || "tool", status: String(st || (p.executed ? "completed" : "unknown")) });
                }
            }
            out.push({
                id: m.id || "", type: "assistant", created,
                text: texts.join("\n").trim(),
                toolCalls,
                tokens: m.tokens || null,
                cost: Number(m.cost) || 0,
                finish: m.finish || null,
                error: m.error && typeof m.error === "object" ? { type: m.error.type || null, message: m.error.message || String(m.error), status: m.error.status || null } : m.error ? { type: null, message: String(m.error), status: null } : null,
                model: m.model || null,
                agent: m.agent || null
            });
        } else if (m.type === "idle") {
            out.push({
                id: m.id || "", type: "idle", created, outcome: m.outcome || "unknown",
                error: m.error && typeof m.error === "object" ? { type: m.error.type || null, message: m.error.message || String(m.error), status: m.error.status || null } : m.error ? { type: null, message: String(m.error), status: null } : null
            });
        } else if (m.type === "user") {
            out.push({ id: m.id || "", type: "user", created, text: String(m.text || (m.payload && m.payload.text) || "") });
        } else {
            out.push({ id: m.id || "", type: String(m.type || "other"), created, text: "" });
        }
    }
    return out.sort((a, b) => (a.created || 0) - (b.created || 0));
}

class OpenCodeClient {
    constructor(request) {
        if (typeof request !== "function") throw new Error("OpenCodeClient requires a request function");
        this.request = request;
    }

    async api(method, path, body, opts) {
        let res;
        try {
            res = await this.request(method, path, body, opts);
        } catch (err) {
            return { ok: false, status: 0, data: null, error: String(err && err.message ? err.message : err), transport: true };
        }
        if (!res || typeof res !== "object") return { ok: false, status: 0, data: null, error: "empty transport response", transport: true };
        const status = Number(res.status) || (res.ok ? 200 : 0);
        const ok = res.ok === true || (status >= 200 && status < 300);
        let json = res.json !== undefined ? res.json : null;
        if (json == null && typeof res.text === "string" && res.text.trim()) {
            try { json = JSON.parse(res.text); } catch { json = null; }
        }
        if (ok) return { ok: true, status, data: unwrap(json), raw: json };
        let message = res.error || null;
        if (!message && json && typeof json === "object") {
            message = json.message || json.error_description || (json.error && (json.error.message || json.error)) || (json.data && json.data.message) || null;
            if (message && typeof message === "object") message = message.message || JSON.stringify(message);
        }
        if (!message && typeof res.text === "string" && res.text.trim()) message = clip(res.text.trim(), 500);
        return { ok: false, status, data: null, raw: json, text: typeof res.text === "string" ? res.text : "", error: String(message || "request failed with HTTP " + status) };
    }

    async createSession(spec) {
        const body = {
            title: spec.title,
            agent: spec.agent,
            model: spec.model && spec.model.variant ? { providerID: spec.model.providerID, id: spec.model.id, variant: spec.model.variant } : { providerID: spec.model.providerID, id: spec.model.id },
            location: { directory: spec.directory }
        };
        if (spec.metadata) body.metadata = spec.metadata;
        if (Array.isArray(spec.permissions)) body.permissions = spec.permissions;
        const res = await this.api("POST", "/api/session", body);
        if (!res.ok) throw new SessionError("Could not create session: " + res.error, "create_failed", res.status);
        const s = res.data;
        if (!s || !s.id) throw new SessionError("Session create response contained no id", "create_bad_response", res.status);
        return s;
    }

    async prompt(sessionId, text) {
        const res = await this.api("POST", "/api/session/" + encodeURIComponent(sessionId) + "/prompt", { text });
        if (!res.ok) throw new SessionError("Could not send prompt: " + res.error, "prompt_failed", res.status);
        return res.data || {};
    }

    async interrupt(sessionId) {
        return this.api("POST", "/api/session/" + encodeURIComponent(sessionId) + "/interrupt", {});
    }

    async messages(sessionId) {
        const res = await this.api("GET", "/api/session/" + encodeURIComponent(sessionId) + "/message?order=desc");
        if (!res.ok) throw new SessionError("Could not read messages: " + res.error, "messages_failed", res.status);
        const data = res.data;
        return Array.isArray(data) ? data : Array.isArray(data && data.items) ? data.items : [];
    }

    async sessionInfo(sessionId) {
        const res = await this.api("GET", "/api/session/" + encodeURIComponent(sessionId));
        if (!res.ok) throw new SessionError("Could not read session: " + res.error, "info_failed", res.status);
        return res.data || {};
    }

    async diff(sessionId) {
        const res = await this.api("GET", "/api/session/" + encodeURIComponent(sessionId) + "/diff");
        if (!res.ok) return [];
        const data = res.data;
        return Array.isArray(data) ? data : [];
    }

    async activeSessions() {
        const res = await this.api("GET", "/api/session/active");
        if (!res.ok) throw new SessionError("Could not list active sessions: " + res.error, "active_failed", res.status);
        const data = res.data;
        const list = Array.isArray(data) ? data : Array.isArray(data && data.sessions) ? data.sessions : Array.isArray(data && data.ids) ? data.ids : [];
        return list.map((x) => (typeof x === "string" ? x : x && (x.id || x.sessionID || x.sessionId))).filter(Boolean);
    }

    async listModels() {
        const res = await this.api("GET", "/api/model");
        if (!res.ok) return [];
        const data = res.data;
        return Array.isArray(data) ? data : [];
    }

    async listAgents() {
        const res = await this.api("GET", "/api/agent");
        if (!res.ok) return [];
        const data = res.data;
        return Array.isArray(data) ? data : [];
    }
}

class AgentSessionAdapter {
    constructor(client, opts) {
        this.client = client;
        this.opts = opts || {};
    }

    async createAgentSession(spec) {
        const cfg = spec.agentConfig;
        const permissions = Array.isArray(spec.permissions) ? spec.permissions : rolePermissionRules(cfg);
        const s = await this.client.createSession({
            title: spec.title,
            agent: spec.engineAgent || engineAgentFor(cfg),
            model: spec.model,
            directory: spec.directory,
            permissions,
            metadata: spec.metadata
        });
        return s;
    }

    async send(sessionId, text) {
        return this.client.prompt(sessionId, text);
    }

    async interrupt(sessionId) {
        return this.client.interrupt(sessionId);
    }

    // Reads messages and reports what happened for a turn. Idempotent: uses beforeIds + promptAt.
    async inspectTurn(sessionId, turn) {
        const raw = await this.client.messages(sessionId);
        const msgs = simplifyMessages(raw);
        const allUsage = usageFromMessages(raw);
        const before = new Set(Array.isArray(turn && turn.beforeIds) ? turn.beforeIds : []);
        const promptAt = Number(turn && turn.promptAt) || 0;
        const newIdle = msgs.find((m) => m.type === "idle" && m.created >= promptAt - 2000 && !before.has(m.id));
        const turnAssistant = msgs.filter((m) => m.type === "assistant" && m.created >= promptAt - 2000 && !before.has(m.id));
        const lastAssistant = turnAssistant.length ? turnAssistant[turnAssistant.length - 1] : null;
        const text = turnAssistant.map((m) => m.text).filter(Boolean).join("\n\n").trim();
        return {
            rawCount: raw.length,
            messages: msgs,
            allUsage,
            idle: newIdle || null,
            outcome: newIdle ? newIdle.outcome : null,
            idleError: newIdle ? newIdle.error : null,
            assistantMessages: turnAssistant,
            assistantSteps: turnAssistant.length,
            lastAssistant: lastAssistant,
            text,
            toolCalls: turnAssistant.flatMap((m) => m.toolCalls || [])
        };
    }

    static snapshotBeforeIds(rawDesc) {
        return (Array.isArray(rawDesc) ? rawDesc : []).map((m) => m && m.id).filter(Boolean).slice(0, 200);
    }
}

module.exports = { OpenCodeClient, AgentSessionAdapter, SessionError, rolePermissionRules, engineAgentFor, simplifyMessages, unwrap };
