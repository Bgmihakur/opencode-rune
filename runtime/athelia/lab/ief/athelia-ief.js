// Athelia Intelligence Experimentation Laboratory - optional experimental IEF plugin.
//
// This plugin is NOT part of the default Athelia runtime path and is never installed by the
// desktop app. The laboratory installs it into an isolated trial config directory only when an
// experiment explicitly enables one or more experimental IEF components. Every transformation is
// logged to ATHELIA_LAB_IEF_TELEMETRY so experiments can attribute effects and compare modes.
//
// Components (all opt-in, implemented as real OpenCode 2.4.2 plugin-hook transformations):
//   tool_output_compaction  - caps large tool outputs (head/tail with an explicit omission marker)
//                             in tool.execute.after before the model sees them.
//   observation_dedup       - replaces a repeated identical tool output in the same session with a
//                             compact reference to the earlier result.
//   adaptive_effort         - selects reasoning effort per model request (initial vs escalated on
//                             tool failure or after N steps) via session context request options.
//   failure_hint            - injects a concise system reminder after a failed tool call so the
//                             next model request is told which call failed and why (excerpt).
//
// Plain ESM, node builtins only. Configuration comes from ATHELIA_LAB_IEF_CONFIG:
//   {"version":"1","components":[{"id":"tool_output_compaction","params":{"max_chars":1200}}, ...]}

let fs = null;
let crypto = null;
try {
  fs = await import("node:fs");
  crypto = await import("node:crypto");
} catch (err) {
  console.error("[athelia-ief] node import failure", String(err));
}

const VERSION = "0.1.0";
const TELEMETRY = (process.env.ATHELIA_LAB_IEF_TELEMETRY || "").trim();
const CONFIG_PATH = (process.env.ATHELIA_LAB_IEF_CONFIG || "").trim();

function readConfig() {
  let raw = { components: [] };
  if (CONFIG_PATH) {
    try { raw = JSON.parse(fs.readFileSync(CONFIG_PATH, "utf8")); } catch { raw = { components: [] }; }
  }
  const components = [];
  for (const entry of Array.isArray(raw.components) ? raw.components : []) {
    if (typeof entry === "string") components.push({ id: entry, params: {} });
    else if (entry && typeof entry === "object" && entry.id) components.push({ id: String(entry.id), params: entry.params && typeof entry.params === "object" ? entry.params : {} });
  }
  return { components };
}

const CONFIG = readConfig();
const COMPONENTS = new Map(CONFIG.components.map((c) => [c.id, c.params]));

function has(id) { return COMPONENTS.has(id); }
function params(id) { return COMPONENTS.get(id) || {}; }
function sha256(s) {
  if (!crypto) return "no-crypto";
  return crypto.createHash("sha256").update(String(s)).digest("hex");
}
function redact(s) {
  let out = String(s ?? "");
  out = out.replace(/\bsk-[A-Za-z0-9_-]{12,}\b/g, "[REDACTED]");
  out = out.replace(/\boc_sk_[A-Za-z0-9_]+/g, "[REDACTED]");
  out = out.replace(/\bghp_[A-Za-z0-9]{20,}\b/g, "[REDACTED]");
  out = out.replace(/\bgithub_pat_[A-Za-z0-9_]+/g, "[REDACTED]");
  out = out.replace(/\bBearer\s+[A-Za-z0-9._-]{12,}/gi, "[REDACTED]");
  return out;
}
function log(event) {
  if (!TELEMETRY) return;
  try {
    const rec = { ts: Date.now(), v: VERSION, ...event };
    fs.appendFileSync(TELEMETRY, redact(JSON.stringify(rec)) + "\n");
  } catch {}
}
function clip(s, n) {
  s = String(s ?? "");
  return s.length > n ? s.slice(0, n) + `...(truncated ${s.length - n} chars)` : s;
}
function contentText(result) {
  const c = result && result.content;
  if (Array.isArray(c)) return c.map((x) => (x && typeof x.text === "string" ? x.text : (typeof x === "string" ? x : ""))).join("\n");
  if (typeof c === "string") return c;
  return "";
}
function setContent(result, text) {
  return {
    ...result,
    content: [{ type: "text", text }],
    metadata: { ...(result && result.metadata ? result.metadata : {}), ief: { ...((result && result.metadata && result.metadata.ief) || {}), modified: true } },
  };
}
function sessionState(sessionID) {
  const key = String(sessionID || "unknown");
  let st = STATES.get(key);
  if (!st) {
    st = { requestIndex: 0, seenOutputs: new Map(), pendingFailure: null, lastFailure: null };
    STATES.set(key, st);
  }
  return st;
}
const STATES = new Map();

function compactText(text, maxChars) {
  if (text.length <= maxChars) return { text, changed: false };
  const headLen = Math.max(80, Math.floor(maxChars * 0.6));
  const tailLen = Math.max(40, maxChars - headLen);
  const omitted = text.length - headLen - tailLen;
  const marker = `\n...[ief: tool_output_compaction omitted ${omitted} chars (${text.length} -> ${maxChars})]...\n`;
  return { text: text.slice(0, headLen) + marker + text.slice(text.length - tailLen), changed: true };
}

function normalizeFailure(tool, message) {
  const excerpt = clip(redact(message || "tool failed"), 240);
  return { tool: String(tool || "tool"), excerpt, excerptSha256: sha256(excerpt).slice(0, 16) };
}

export default {
  id: "athelia.lab.ief",
  async setup(ctx) {
    log({ event: "ief.ready", components: CONFIG.components.map((c) => c.id), engine: ctx.app && ctx.app.version ? ctx.app.version : null });
    if (!COMPONENTS.size) return;

    const needsToolHook = has("tool_output_compaction") || has("observation_dedup") || has("failure_hint");
    const needsContextHook = has("adaptive_effort") || has("failure_hint") || COMPONENTS.size > 0;

    if (needsToolHook) {
      await ctx.tool.hook("execute.after", (event) => {
        try {
          const st = sessionState(event.sessionID);
          const tool = String(event.tool || "tool");
          const failed = event.status === "error" ||
            (event.status === "completed" && event.result && event.result.metadata && typeof event.result.metadata.exit === "number" && event.result.metadata.exit !== 0);
          if (failed) {
            if (has("failure_hint")) {
              const message = event.error ? (event.error.message || String(event.error)) :
                (event.result && event.result.metadata && `exit code ${event.result.metadata.exit}`) || "tool failed";
              st.pendingFailure = normalizeFailure(tool, message);
              st.lastFailure = { ...st.pendingFailure, callID: event.id || null };
              log({ event: "failure.observed", sessionID: event.sessionID || null, tool, callID: event.id || null, excerptSha256: st.pendingFailure.excerptSha256, excerptChars: st.pendingFailure.excerpt.length });
            }
            return;
          }
          if (event.status !== "completed" || !event.result) return;
          let result = event.result;
          let text = contentText(result);
          if (!text) return;
          let changed = false;

          if (has("observation_dedup")) {
            const p = params("observation_dedup");
            const minChars = Number.isFinite(Number(p.min_chars)) ? Number(p.min_chars) : 400;
            const key = tool + ":" + sha256(text);
            const seen = st.seenOutputs.get(key) || 0;
            if (text.length >= minChars && seen >= 1) {
              const marker = `[ief: observation_dedup elided repeated ${tool} output; identical to an earlier result in this session; chars=${text.length}; sha256=${sha256(text).slice(0, 16)}]`;
              const saved = Math.max(0, text.length - marker.length);
              result = setContent(result, marker);
              text = marker;
              changed = true;
              log({ event: "observation.dedup", sessionID: event.sessionID || null, tool, callID: event.id || null, originalChars: marker.length + saved, elidedChars: saved, outputSha256: sha256(marker).slice(0, 16), occurrences: seen + 1 });
            } else if (text.length >= minChars) {
              st.seenOutputs.set(key, seen + 1);
            }
          }

          if (has("tool_output_compaction") && !changed) {
            const p = params("tool_output_compaction");
            const maxChars = Number.isFinite(Number(p.max_chars)) ? Number(p.max_chars) : 1200;
            const before = text.length;
            const compacted = compactText(text, maxChars);
            if (compacted.changed) {
              result = setContent(result, compacted.text);
              changed = true;
              log({ event: "tool_output.compacted", sessionID: event.sessionID || null, tool, callID: event.id || null, originalChars: before, compactedChars: compacted.text.length, savedChars: before - compacted.text.length, maxChars, clock: Date.now() });
            }
          }

          if (changed) event.result = result;
        } catch (err) {
          log({ event: "ief.error", where: "tool.after", error: clip(redact(err), 300) });
        }
      });
    }

    if (needsContextHook) {
      await ctx.session.hook("context", (event) => {
        try {
          const st = sessionState(event.sessionID);
          st.requestIndex += 1;
          const idx = st.requestIndex;
          const beforeSystemChars = (event.system || []).reduce((n, p) => n + String((p && p.text) || "").length, 0);
          if (has("adaptive_effort")) {
            const p = params("adaptive_effort");
            const initial = p.initial || "low";
            const escalated = p.escalated || "high";
            const escalateAfter = Number.isFinite(Number(p.escalate_after_steps)) ? Number(p.escalate_after_steps) : 1;
            const onFailure = p.on_failure !== false;
            const failed = !!(st.lastFailure && st.pendingFailure);
            let chosen = initial;
            let reason = "initial";
            if ((onFailure && failed) || idx > escalateAfter) {
              chosen = escalated;
              reason = failed ? "tool_failure" : "step_budget";
            }
            event.options = event.options || {};
            event.options.reasoningEffort = chosen;
            log({ event: "adaptive_effort.selected", sessionID: event.sessionID || null, requestIndex: idx, effort: chosen, reason, initial, escalated, lastRequest: idx > 1 });
          }
          if (has("failure_hint") && st.pendingFailure) {
            const hint = st.pendingFailure;
            const text = `IEF failure_hint: The previous ${hint.tool} call failed (${hint.excerpt}). Change the approach before repeating the identical call.`;
            event.system = Array.isArray(event.system) ? event.system : [];
            event.system.push({ type: "text", text });
            log({ event: "failure_hint.injected", sessionID: event.sessionID || null, requestIndex: idx, tool: hint.tool, excerptSha256: hint.excerptSha256, hintChars: text.length });
            st.pendingFailure = null;
          }
          const afterSystemChars = (event.system || []).reduce((n, p) => n + String((p && p.text) || "").length, 0);
          log({
            event: "context.applied", sessionID: event.sessionID || null, requestIndex: idx,
            systemChars: afterSystemChars, systemCharsAdded: Math.max(0, afterSystemChars - beforeSystemChars),
            messageCount: Array.isArray(event.messages) ? event.messages.length : 0,
            components: CONFIG.components.map((c) => c.id),
          });
        } catch (err) {
          log({ event: "ief.error", where: "context", error: clip(redact(err), 300) });
        }
      });
    }
  },
};
