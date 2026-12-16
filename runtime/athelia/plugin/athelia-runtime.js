// Athelia Session & Task Runtime (Phase 2 harness engineering) — OpenCode server plugin.
//
// Responsibilities (ATH-ELIA-ARCH-01):
//   P0.2 durable execution journal, operation identities, revision-aware file mutations,
//        crash reconciliation, duplicate side-effect prevention, pending-approval restoration
//   P0.3 workspace capability boundary (trust / read-only / outside-workspace), exact and
//        revocable approvals, shell env secret redaction, shell deny patterns, honest
//        limitation notes (no OS-level sandbox in this build)
//   P0.4 cancellation: owned shell subprocess-tree termination, no retry after cancellation,
//        repeated identical failure circuit breaker, bounded shell timeouts
//   P0.5 independent verification gate (Verified / Completed / Unverified / Failed /
//        Interrupted / Blocked) executed by the runtime, never by the model
//   P0.6 provider-independent usage ledger, per-task budgets (requests / cost / tokens),
//        ambiguous-charge recording, hard budget refusal at the next model request
//
// This plugin never changes prompts, context, reasoning settings, tools or providers: IEF
// experiments stay outside the default execution path. Configuration lives in
// $ATHELIA_RUNTIME_DIR/policy.json (+ trust.json / runtime-grants.json); see README.md.

let fs = null, path = null, crypto = null, cp = null, os = null;
try {
  fs = await import("node:fs");
  path = await import("node:path");
  crypto = await import("node:crypto");
  cp = await import("node:child_process");
  os = await import("node:os");
} catch (err) {
  console.error("[athelia-runtime] node import failure", String(err));
}

const VERSION = "0.2.0";
const WIN = process.platform === "win32";
const RT_DIR = (() => {
  const env = process.env.ATHELIA_RUNTIME_DIR;
  if (env && env.trim()) return env.trim();
  const home = os && typeof os.homedir === "function" ? os.homedir() : "";
  if (path && home) return path.join(home, ".athelia", "runtime");
  const tmp = os ? os.tmpdir() : ".";
  return path ? path.join(tmp, "athelia-runtime") : tmp;
})();
const JOURNAL = path ? path.join(RT_DIR, "journal.jsonl") : "journal.jsonl";
const RECOVERY = path ? path.join(RT_DIR, "recovery.json") : "recovery.json";
const STATE = path ? path.join(RT_DIR, "state.json") : "state.json";
const CANCEL_VERIFY = path ? path.join(RT_DIR, "cancel-verification") : "cancel-verification";
const POLICY = path ? path.join(RT_DIR, "policy.json") : "policy.json";
const TRUST = path ? path.join(RT_DIR, "trust.json") : "trust.json";
const TEAM_SESSIONS = path ? path.join(RT_DIR, "team-sessions.json") : "team-sessions.json";
const TEAM_RETIRED = path ? path.join(RT_DIR, "team-retired-sessions.json") : "team-retired-sessions.json";
const RUNTIME_GRANTS = path ? path.join(RT_DIR, "runtime-grants.json") : "runtime-grants.json";

const FILE_TOOLS = new Set(["edit", "write", "patch", "multiedit", "apply_patch", "notebook_edit"]);
const SHELL_TOOLS = new Set(["shell", "bash"]);
const MUTATING_TOOLS = new Set([...FILE_TOOLS, ...SHELL_TOOLS, "execute", "codemode"]);
const READ_ONLY_TOOLS = new Set(["read", "glob", "grep", "question", "skill"]);
const NETWORK_ACTIONS = new Set(["webfetch", "websearch", "generate_image"]);
const MUTATING_ACTIONS = new Set(["edit", "shell", "execute"]);
const BUILTIN_SECRET_KEYS = new Set([
  "OPENCODE_API_KEY", "OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD", "ATHELIA_RUNTIME_DIR",
]);
const BUILTIN_DENY_SHELL = [
  { id: "builtin:rm-rf-root", re: /\brm\s+-rf\s+[\\/](\s|$)/i },
  { id: "builtin:git-push-force", re: /\bgit\s+push\b[^\n]*(\s--force\b|\s-f\b)/i },
  { id: "builtin:pipe-to-shell", re: /\b(curl|wget|iwr|irm)\b[^\n|]*\|\s*(sh|bash|zsh|pwsh|powershell)\b/i },
];

// ---------------------------------------------------------------------------------------------
// Generic helpers
// ---------------------------------------------------------------------------------------------
function nowMs() { return Date.now(); }
function sha256(s) { return crypto.createHash("sha256").update(String(s)).digest("hex"); }
function clip(s, max) {
  s = typeof s === "string" ? s : (() => { try { return JSON.stringify(s); } catch { return String(s); } })();
  return s.length > max ? s.slice(0, max) + `…(+${s.length - max})` : s;
}
function stableStringify(v) {
  if (v === null || typeof v !== "object") return JSON.stringify(v);
  if (Array.isArray(v)) return "[" + v.map(stableStringify).join(",") + "]";
  const keys = Object.keys(v).sort();
  return "{" + keys.map((k) => JSON.stringify(k) + ":" + stableStringify(v[k])).join(",") + "}";
}
function jsonHash(v) { return sha256(stableStringify(v)); }
function stripWinPrefix(p) { return p && p.startsWith("\\\\?\\") ? p.slice(4) : p; }
function normPath(p) {
  let s = String(p || "").replace(/\\/g, "/");
  if (WIN) s = s.toLowerCase();
  if (s.length > 1 && s.endsWith("/")) s = s.slice(0, -1);
  return s;
}
function isInside(root, target) {
  const r = normPath(root), t = normPath(target);
  return t === r || t.startsWith(r + "/");
}
function realOrResolved(p) {
  let resolved = path.resolve(p);
  try { return stripWinPrefix(fs.realpathSync.native ? fs.realpathSync.native(resolved) : fs.realpathSync(resolved)); } catch {}
  const tail = [];
  let cur = resolved;
  for (let i = 0; i < 64; i++) {
    const parent = path.dirname(cur);
    if (parent === cur) break;
    tail.push(path.basename(cur));
    cur = parent;
    try {
      const real = stripWinPrefix(fs.realpathSync.native ? fs.realpathSync.native(cur) : fs.realpathSync(cur));
      return path.join(real, ...tail.reverse());
    } catch {}
  }
  return resolved;
}
const REDACT_PATTERNS = [
  /\bsk-[A-Za-z0-9_-]{12,}\b/g,
  /\boc_sk_[A-Za-z0-9_]+/g,
  /\bghp_[A-Za-z0-9]{20,}\b/g,
  /\bgithub_pat_[A-Za-z0-9_]+/g,
  /\bBearer\s+[A-Za-z0-9._-]{12,}/gi,
];
let SECRET_ENV_VALUES = null;
function secretEnvValues() {
  if (SECRET_ENV_VALUES) return SECRET_ENV_VALUES;
  SECRET_ENV_VALUES = [];
  try {
    for (const [k, v] of Object.entries(process.env || {})) {
      if (typeof v === "string" && v.length >= 6 && isSensitiveEnvKey(k, [])) SECRET_ENV_VALUES.push(v);
    }
  } catch {}
  return SECRET_ENV_VALUES;
}
function redactString(value) {
  let out = String(value);
  for (const secret of secretEnvValues()) {
    if (secret && out.includes(secret)) out = out.split(secret).join("[REDACTED]");
  }
  for (const re of REDACT_PATTERNS) out = out.replace(re, "[REDACTED]");
  return out;
}
function redactValue(value, depth = 0) {
  if (depth > 6) return value;
  if (typeof value === "string") return redactString(value);
  if (Array.isArray(value)) return value.map((v) => redactValue(v, depth + 1));
  if (value && typeof value === "object") {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      if (typeof v === "string" && /(password|secret|api_?key|authorization|credential)/i.test(k) && !/(tokens|keys|values)$/i.test(k)) {
        out[k] = v ? "[REDACTED]" : v;
      } else {
        out[k] = redactValue(v, depth + 1);
      }
    }
    return out;
  }
  return value;
}
function readJsonFile(file, fallback) {
  try { return JSON.parse(fs.readFileSync(file, "utf8")); } catch { return fallback; }
}
function writeJsonAtomic(file, value) {
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const tmp = `${file}.${process.pid}.${Math.random().toString(36).slice(2)}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(value, null, 2) + "\n", "utf8");
    fs.renameSync(tmp, file);
    return true;
  } catch (err) {
    console.error("[athelia-runtime] write failed", file, String(err));
    return false;
  }
}
function fileState(p) {
  try {
    const st = fs.statSync(p);
    if (!st.isFile()) return { exists: true, isFile: false, hash: null, size: st.size };
    const data = fs.readFileSync(p);
    return { exists: true, isFile: true, hash: sha256(data), size: data.length };
  } catch {
    return { exists: false, isFile: false, hash: null, size: 0 };
  }
}

// ---------------------------------------------------------------------------------------------
// Journal
// ---------------------------------------------------------------------------------------------
class Journal {
  constructor() {
    fs.mkdirSync(RT_DIR, { recursive: true });
    this.broken = false;
    this.lastError = null;
    this.failures = 0;
    this.entries = [];
    if (fs.existsSync(JOURNAL)) {
      for (const line of fs.readFileSync(JOURNAL, "utf8").split(/\r?\n/)) {
        if (!line.trim()) continue;
        try { this.entries.push(JSON.parse(line)); } catch {}
      }
    }
    this.ops = new Map();       // opId -> { started, terminal, tool, sessionID, ... }
    this.tasks = new Map();     // taskID -> { started, finished, sessionID, state? }
    this.openSteps = new Map(); // assistantMessageID -> { sessionID, taskID, model, ts }
    this.pendingApprovals = new Map(); // requestID -> approval record
    this.activeTaskBySession = new Map();
    this.queuedTasks = new Map(); // sessionID -> [task]
    this.lastTaskBySession = new Map();
    this.failureCounts = new Map(); // key -> count
    this.recoveredBlocked = new Set(); // fingerprint
    this.recoveredOps = [];
    this.recoverySummary = null;
    this.index();
  }
  index() {
    for (const e of this.entries) {
      const ev = e.event;
      if (ev === "op.started") {
        this.ops.set(e.opId, { ...e, terminal: null });
      } else if (ev === "op.completed" || ev === "op.failed" || ev === "op.blocked" || ev === "op.recovered_applied" || ev === "op.recovered_not_applied" || ev === "op.recovered_unknown") {
        const op = this.ops.get(e.opId);
        if (op) { op.terminal = e; op.terminalEvent = ev; }
        if (ev === "op.recovered_applied" || ev === "op.recovered_unknown") this.recoveredBlocked.add(e.fingerprint);
      } else if (ev === "task.started") {
        this.tasks.set(e.taskID, { ...e, finished: null });
        this.lastTaskBySession.set(e.sessionID, e.taskID);
      } else if (ev === "task.finished") {
        const t = this.tasks.get(e.taskID);
        if (t) { t.finished = e; if (t.sessionID === e.sessionID) this.lastTaskBySession.set(e.sessionID, e.taskID); }
      } else if (ev === "usage.step_started") {
        this.openSteps.set(e.assistantMessageID, e);
      } else if (ev === "usage.step") {
        this.openSteps.delete(e.assistantMessageID);
      } else if (ev === "usage.ambiguous") {
        if (e.assistantMessageID) this.openSteps.delete(e.assistantMessageID);
      } else if (ev === "approval.asked") {
        this.pendingApprovals.set(e.requestID, e);
      } else if (ev === "approval.replied") {
        this.pendingApprovals.delete(e.requestID);
      }
    }
    for (const e of this.entries) {
      if (e.event === "grant.created") this.recoveredBlocked.delete(""); // grants do not touch fingerprints
      if (e.event === "failure.breaker_reset") this.failureCounts.delete(e.key);
    }
    for (const t of this.tasks.values()) {
      if (!t.finished) this.recoveredBlocked.add("__active_task__" + t.taskID);
    }
    // Determine the latest unfinished task per session (for crash recovery + resumed execution).
    for (const t of this.tasks.values()) {
      if (!t.finished) {
        this.activeTaskBySession.set(t.sessionID, t.taskID);
      }
    }
  }
  fail(message) {
    this.broken = true;
    this.lastError = message;
    this.failures += 1;
    console.error("[athelia-runtime] journal write failed:", message);
  }
  write(e) {
    // All persisted runtime records pass through redaction (env secret values + token patterns).
    const rec = redactValue({ ts: nowMs(), v: VERSION, ...e });
    // Test-only fault injection for durability tests: simulate disk full / interrupted write /
    // access denied exactly when the runtime tries to record a side-effecting operation.
    const fault = (typeof process !== "undefined" && process.env && process.env.ATHELIA_RUNTIME_FAULT) || "";
    if (!this.broken && e.event === "op.started" && fault.startsWith("journal_fail:")) {
      const mode = fault.slice("journal_fail:".length);
      const line = JSON.stringify(rec) + "\n";
      if (mode === "interrupted_write") {
        try {
          const fd = fs.openSync(JOURNAL, "a");
          try { fs.writeSync(fd, line.slice(0, Math.max(8, Math.floor(line.length / 2)))); } finally { fs.closeSync(fd); }
        } catch {}
        this.fail("EIO: interrupted journal write (injected)");
      } else if (mode === "disk_full") {
        this.fail("ENOSPC: no space left on device (injected)");
      } else {
        this.fail("EACCES: permission denied (injected)");
      }
      return null;
    }
    if (this.broken) {
      console.error("[athelia-runtime] journal unavailable; refusing to record", e.event);
      return null;
    }
    let fd;
    try {
      fd = fs.openSync(JOURNAL, "a");
      fs.writeSync(fd, JSON.stringify(rec) + "\n");
      fs.fsyncSync(fd);
      fs.closeSync(fd);
      fd = undefined;
    } catch (err) {
      try { if (fd !== undefined) fs.closeSync(fd); } catch {}
      this.fail(String(err && err.message ? err.message : err));
      return null;
    }
    this.entries.push(rec);
    return rec;
  }
}

// ---------------------------------------------------------------------------------------------
// Policy
// ---------------------------------------------------------------------------------------------
function loadPolicyDoc() { return readJsonFile(POLICY, null) || {}; }
function loadRuntimeGrants() {
  const v = readJsonFile(RUNTIME_GRANTS, null);
  return v && Array.isArray(v.grants) ? v.grants : [];
}
function loadTrustList() {
  const v = readJsonFile(TRUST, null);
  if (v && Array.isArray(v.trusted)) return v.trusted.map((x) => normPath(realOrResolved(x)));
  if (Array.isArray(v)) return v.map((x) => normPath(realOrResolved(x)));
  return [];
}

// ATH-ELIA-ARCH-03: team-managed session policies (runtime-owned registry written by the trusted
// coordinator adapter, keyed by session id). Reviewer/read-only entries use an explicit tool
// allowlist that also covers custom tools and MCP tools (default deny). Malformed entries fail
// closed (deny every tool for that session id); expired entries are ignored. Agents cannot write
// this file: it lives in the runtime directory outside the workspace.
const TEAM_READ_ONLY_TOOLS = new Set(["read", "glob", "grep", "list"]);
const TEAM_NETWORK_TOOLS = new Set(["webfetch", "websearch", "browser"]);
const teamRetiredSeen = new Set();
function loadRetiredTeamSessions() {
  if (!TEAM_RETIRED || !fs.existsSync(TEAM_RETIRED)) return {};
  try {
    const doc = JSON.parse(fs.readFileSync(TEAM_RETIRED, "utf8"));
    return doc && typeof doc === "object" && doc.sessions && typeof doc.sessions === "object" && !Array.isArray(doc.sessions) ? doc.sessions : {};
  } catch { return {}; }
}
// Remembers every session that was ever governed by a read-only team policy so that removing or
// expiring its registry entry (or losing the registry file) can never silently restore ordinary
// privileges. The marker only ever tightens: retired sessions default-deny every tool.
function rememberRetiredTeamSession(sessionID, info) {
  if (!sessionID || !TEAM_RETIRED) return;
  if (teamRetiredSeen.has(sessionID)) return;
  try {
    const sessions = loadRetiredTeamSessions();
    if (sessions[sessionID]) { teamRetiredSeen.add(sessionID); return; }
    sessions[sessionID] = { runId: info && info.runId ? String(info.runId) : null, role: info && info.role ? String(info.role) : "reviewer", retiredAt: new Date().toISOString() };
    const doc = { sessions };
    const tmp = TEAM_RETIRED + "." + process.pid + "." + Math.random().toString(36).slice(2) + ".tmp";
    fs.writeFileSync(tmp, JSON.stringify(doc, null, 2), "utf8");
    try { fs.renameSync(tmp, TEAM_RETIRED); } catch { try { fs.unlinkSync(TEAM_RETIRED); } catch { /* ignore */ } fs.renameSync(tmp, TEAM_RETIRED); }
    teamRetiredSeen.add(sessionID);
  } catch { /* best-effort persistence; in-memory set still applies for this process */ }
}
function deniedTeamPolicy(role, extra) {
  return { invalid: true, readOnly: true, allowNetworkTools: false, allowedTools: [], role: role || "invalid", ...(extra || {}) };
}
function loadTeamSessionPolicy(sessionID) {
  if (!sessionID) return null;
  let doc = null;
  let registryMalformed = false;
  if (TEAM_SESSIONS && fs.existsSync(TEAM_SESSIONS)) {
    try { doc = JSON.parse(fs.readFileSync(TEAM_SESSIONS, "utf8")); } catch { registryMalformed = true; }
    if (!registryMalformed) {
      if (!doc || typeof doc !== "object" || !doc.sessions || typeof doc.sessions !== "object" || Array.isArray(doc.sessions)) registryMalformed = true;
    }
    if (registryMalformed) return deniedTeamPolicy("invalid", { registryInvalid: true });
  }
  const sessions = doc ? doc.sessions : {};
  if (Object.prototype.hasOwnProperty.call(sessions, sessionID)) {
    const e = sessions[sessionID];
    if (!e || typeof e !== "object" || Array.isArray(e)) return deniedTeamPolicy("invalid", { entryInvalid: true });
    const exp = Number(e.expiresAt || 0);
    const expired = Number.isFinite(exp) && exp > 0 && exp < nowMs();
    if (e.readOnly === true || e.role === "reviewer" || e.role === "orchestrator") rememberRetiredTeamSession(sessionID, { runId: e.runId, role: e.role });
    if (expired) {
      // Expired privileged delegation fails closed: the identity stays recognizable and every tool is denied.
      return deniedTeamPolicy(typeof e.role === "string" ? e.role : "custom", { expired: true, runId: typeof e.runId === "string" ? e.runId : null });
    }
    const allowed = Array.isArray(e.allowedTools) && e.allowedTools.every((x) => typeof x === "string") ? e.allowedTools.slice(0, 64) : null;
    return {
      runId: typeof e.runId === "string" ? e.runId : null,
      role: typeof e.role === "string" ? e.role : "custom",
      readOnly: e.readOnly === true,
      allowNetworkTools: e.allowNetworkTools === true,
      allowedTools: allowed,
    };
  }
  // Not in the active registry: if this session was ever read-only, it stays denied (fail closed) —
  // registry loss or cleanup must never turn a restricted reviewer/orchestrator into an ordinary session.
  if (!registryMalformed) {
    const retired = loadRetiredTeamSessions();
    if (Object.prototype.hasOwnProperty.call(retired, sessionID)) {
      return deniedTeamPolicy(retired[sessionID] && retired[sessionID].role ? retired[sessionID].role : "reviewer", { retired: true });
    }
  }
  return null;
}
function teamToolAllowed(teamPolicy, tool) {
  if (!teamPolicy || !teamPolicy.readOnly) return true;
  if (teamPolicy.invalid) return false;
  const name = String(tool || "");
  if (TEAM_NETWORK_TOOLS.has(name)) return teamPolicy.allowNetworkTools && (!teamPolicy.allowedTools || teamPolicy.allowedTools.includes(name));
  if (Array.isArray(teamPolicy.allowedTools)) return teamPolicy.allowedTools.includes(name);
  return TEAM_READ_ONLY_TOOLS.has(name);
}
function workspacePolicyFor(dir) {
  const doc = loadPolicyDoc();
  const baseDir = realOrResolved(dir || process.cwd());
  const workspaces = doc.workspaces && typeof doc.workspaces === "object" ? doc.workspaces : {};
  let best = null, bestLen = -1;
  for (const [key, entry] of Object.entries(workspaces)) {
    const raw = (entry && (entry.canonical || entry.root)) || key;
    if (!raw) continue;
    const canon = realOrResolved(raw);
    if (isInside(canon, baseDir) && normPath(canon).length > bestLen) {
      best = { ...entry, canonical: canon, key };
      bestLen = normPath(canon).length;
    }
  }
  const defaults = doc.defaults && typeof doc.defaults === "object" ? doc.defaults : {};
  if (!best) {
    best = { canonical: baseDir, key: baseDir, defaultPolicy: true };
  }
  // One authoritative trust decision: when the desktop wrote trust.json it is the sole
  // authority (so a desktop Revoke overrides any static policy entry). Without trust.json
  // (headless/operator harness) the workspace policy entry's `trusted` flag applies.
  const trustList = loadTrustList();
  const hasTrustFile = fs.existsSync(TRUST);
  const trusted = hasTrustFile ? trustList.includes(normPath(best.canonical)) : best.trusted === true;
  const trustSource = hasTrustFile ? "desktop-trust.json" : best.trusted === true ? "policy.json" : "default-untrusted";
  // Every persistent grant is bound to canonical workspace identity, action, exact resources
  // and the applicable policy identity (requireApproval set).
  const requireApproval = Array.isArray(best.requireApproval) ? best.requireApproval : (Array.isArray(defaults.requireApproval) ? defaults.requireApproval : ["shell"]);
  const policyIdentity = sha256(stableStringify({ workspace: normPath(best.canonical), requireApproval: [...requireApproval].sort() }));
  const wsGrants = (Array.isArray(best.grants) ? best.grants : [])
    .filter((g) => g && typeof g === "object")
    .map((g) => ({ ...g, workspace: g.workspace || best.canonical, policyIdentity: g.policyIdentity || policyIdentity }));
  const docGrants = (Array.isArray(doc.grants) ? doc.grants : []).filter((g) => g && typeof g === "object");
  const runtimeGrants = loadRuntimeGrants().filter((g) => {
    if (!g || typeof g !== "object") return false;
    if (typeof g.workspace !== "string" || normPath(realOrResolved(g.workspace)) !== normPath(best.canonical)) return false;
    // Grants created under a different policy identity (e.g. approval policy changed) are inert.
    if (g.policyIdentity && g.policyIdentity !== policyIdentity) return false;
    return true;
  });
  const grants = [...docGrants, ...wsGrants, ...runtimeGrants];
  const policy = {
    canonical: best.canonical,
    displayRoot: best.canonical,
    defaultPolicy: !!best.defaultPolicy,
    trusted,
    trustSource,
    readOnly: best.readOnly === true || defaults.readOnly === true,
    allowNetworkTools: best.allowNetworkTools === true || defaults.allowNetworkTools === true,
    allowOutsideWorkspace: best.allowOutsideWorkspace === true || defaults.allowOutsideWorkspace === true,
    allowReplayAfterRecovery: best.allowReplayAfterRecovery === true || defaults.allowReplayAfterRecovery === true,
    requireApproval,
    policyIdentity,
    grants,
    denyShellPatterns: [...(Array.isArray(defaults.denyShellPatterns) ? defaults.denyShellPatterns : []), ...(Array.isArray(best.denyShellPatterns) ? best.denyShellPatterns : [])],
    stripEnvPatterns: [...(Array.isArray(defaults.stripEnvPatterns) ? defaults.stripEnvPatterns : []), ...(Array.isArray(best.stripEnvPatterns) ? best.stripEnvPatterns : [])],
    shellTimeoutMs: Number(best.shellTimeoutMs || defaults.shellTimeoutMs || 120000),
    maxFailureRepeats: Number(best.maxFailureRepeats ?? defaults.maxFailureRepeats ?? 3),
    maxModelRetries: Number(best.maxModelRetries ?? defaults.maxModelRetries ?? 2),
    budget: { ...(defaults.budget || {}), ...(best.budget || {}) },
    verify: best.verify || defaults.verify || null,
    telemetry: (best.telemetry && typeof best.telemetry === "object") ? best.telemetry : ((defaults.telemetry && typeof defaults.telemetry === "object") ? defaults.telemetry : null),
    isolation: {
      osSandbox: false,
      disclosure: "No OS-level sandbox in this build: file-tool paths are canonicalized and contained to the workspace, shell commands require exact approval and run with host-user filesystem/network authority.",
    },
  };
  return policy;
}

// ---------------------------------------------------------------------------------------------
// Secret redaction helpers
// ---------------------------------------------------------------------------------------------
function matchesAnyPattern(name, patterns) {
  for (const p of patterns) {
    if (typeof p !== "string" || !p) continue;
    if (p.startsWith("/") && p.lastIndexOf("/") > 0) {
      const end = p.lastIndexOf("/");
      try { if (new RegExp(p.slice(1, end), p.slice(end + 1)).test(name)) return true; } catch {}
    } else if (p.includes("*")) {
      const re = new RegExp("^" + p.split("*").map((x) => x.replace(/[.+?^${}()|[\]\\]/g, "\\$&")).join(".*") + "$", "i");
      if (re.test(name)) return true;
    } else if (name.toLowerCase() === p.toLowerCase()) return true;
  }
  return false;
}
function isSensitiveEnvKey(key, extraPatterns) {
  if (BUILTIN_SECRET_KEYS.has(key)) return true;
  if (matchesAnyPattern(key, extraPatterns || [])) return true;
  if (/(^|_)(API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIALS?|PRIVATE_KEY)$/i.test(key)) return true;
  return false;
}
function sanitizedEnv(env, extraPatterns) {
  const out = {};
  const removed = [];
  for (const [k, v] of Object.entries(env || {})) {
    if (isSensitiveEnvKey(k, extraPatterns)) { removed.push(k); continue; }
    out[k] = v;
  }
  return { env: out, removed };
}

// ---------------------------------------------------------------------------------------------
// Approvals
// ---------------------------------------------------------------------------------------------
function sameResources(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) if (String(a[i]) !== String(b[i])) return false;
  return true;
}
function findGrant(policy, action, resources) {
  const now = nowMs();
  const canon = normPath(policy.canonical);
  for (const g of policy.grants || []) {
    if (!g || g.revoked === true) continue;
    // Explicit workspace binding is mandatory: a grant from another repository never applies.
    if (typeof g.workspace !== "string" || !g.workspace.trim()) continue;
    if (normPath(realOrResolved(g.workspace)) !== canon) continue;
    // Policy identity binding: grants become inert if the applicable approval policy changes.
    if (!g.policyIdentity || g.policyIdentity !== policy.policyIdentity) continue;
    if (g.action !== action) continue;
    if (g.expiresAt && Number(g.expiresAt) <= now) continue;
    if (typeof g.remaining === "number" && g.remaining <= 0) continue;
    if (!sameResources(g.resources, resources)) continue;
    return g;
  }
  return null;
}
function consumeGrant(grant) {
  if (!grant || typeof grant.remaining !== "number") return;
  try {
    const doc = readJsonFile(POLICY, null);
    if (doc && Array.isArray(doc.grants)) {
      const g = doc.grants.find((x) => x && x.id === grant.id);
      if (g && typeof g.remaining === "number") {
        g.remaining = Math.max(0, g.remaining - 1);
        writeJsonAtomic(POLICY, doc);
      }
    }
    const rt = readJsonFile(RUNTIME_GRANTS, null);
    if (rt && Array.isArray(rt.grants)) {
      const g = rt.grants.find((x) => x && x.id === grant.id);
      if (g && typeof g.remaining === "number") {
        g.remaining = Math.max(0, g.remaining - 1);
        writeJsonAtomic(RUNTIME_GRANTS, rt);
      }
    }
  } catch {}
}
function addRuntimeGrant(action, resources, source, workspace, policyIdentity) {
  if (typeof workspace !== "string" || !workspace.trim() || !policyIdentity) return null;
  const doc = readJsonFile(RUNTIME_GRANTS, null) || { grants: [] };
  if (!Array.isArray(doc.grants)) doc.grants = [];
  const canon = normPath(realOrResolved(workspace));
  const existing = doc.grants.find((g) => g && g.revoked !== true && g.action === action && sameResources(g.resources, resources) && g.policyIdentity === policyIdentity && typeof g.workspace === "string" && normPath(realOrResolved(g.workspace)) === canon);
  if (existing) return existing;
  const grant = {
    id: "grant_" + nowMs().toString(36) + "_" + Math.random().toString(36).slice(2, 8),
    workspace: realOrResolved(workspace), policyIdentity, action, resources: [...resources], remaining: null, revoked: false,
    createdAt: nowMs(), source: source || "user-always", binding: "workspace+policy+action+exact-resources",
  };
  doc.grants.push(grant);
  writeJsonAtomic(RUNTIME_GRANTS, doc);
  return grant;
}

// ---------------------------------------------------------------------------------------------
// Shell deny patterns
// ---------------------------------------------------------------------------------------------
function shellDenyMatch(command, policy) {
  const cmd = String(command || "");
  for (const b of BUILTIN_DENY_SHELL) if (b.re.test(cmd)) return b.id;
  for (const p of policy.denyShellPatterns || []) {
    if (typeof p !== "string" || !p) continue;
    if (p.startsWith("/") && p.lastIndexOf("/") > 0) {
      const end = p.lastIndexOf("/");
      try { if (new RegExp(p.slice(1, end), p.slice(end + 1)).test(cmd)) return p; } catch {}
    } else if (cmd.toLowerCase().includes(p.toLowerCase())) return p;
  }
  return null;
}

// ---------------------------------------------------------------------------------------------
// Process watcher (descendant tracking for owned shell subprocess trees)
// ---------------------------------------------------------------------------------------------
const PS_WATCH = `
$ErrorActionPreference = 'SilentlyContinue'
while ($true) {
  try {
    $procs = Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId) $($_.ParentProcessId)" }
    [Console]::Out.WriteLine("@@SNAP@@")
    [Console]::Out.WriteLine(($procs -join "|"))
    [Console]::Out.Flush()
  } catch {}
  Start-Sleep -Milliseconds 250
}
`;
class ProcessWatcher {
  constructor(log) {
    this.log = log;
    this.child = null;
    this.buf = "";
    this.ppid = new Map(); // pid -> ppid
    this.snapshotAt = 0;
    this.enabled = WIN;
  }
  start() {
    if (!this.enabled || this.child) return;
    try {
      fs.writeFileSync(path.join(RT_DIR, "process_watch.ps1"), PS_WATCH, "utf8");
      this.child = cp.spawn("powershell", ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", path.join(RT_DIR, "process_watch.ps1")], { stdio: ["ignore", "pipe", "ignore"], windowsHide: true });
      this.child.stdout.on("data", (d) => this.onData(d.toString("utf8")));
      this.child.on("error", (err) => { console.error("[athelia-runtime] process watcher error", String(err)); this.child = null; });
      this.child.on("exit", () => { this.child = null; });
      this.child.unref?.();
    } catch (err) { console.error("[athelia-runtime] process watcher failed", String(err)); this.enabled = false; }
  }
  onData(chunk) {
    this.buf += chunk;
    for (;;) {
      const idx = this.buf.indexOf("@@SNAP@@");
      if (idx < 0) {
        if (this.buf.length > 65536) this.buf = this.buf.slice(-4096);
        break;
      }
      // Skip the rest of the marker line (CR/LF) and locate the payload line.
      let pos = idx + 8;
      while (pos < this.buf.length && (this.buf[pos] === "\r" || this.buf[pos] === "\n")) pos++;
      const nl = this.buf.indexOf("\n", pos);
      if (nl < 0) {
        if (idx > 0) this.buf = this.buf.slice(idx);
        break;
      }
      const payload = this.buf.slice(pos, nl).trim();
      this.buf = this.buf.slice(nl + 1);
      const map = new Map();
      for (const part of payload.split("|")) {
        const [pid, ppid] = part.trim().split(/\s+/).map(Number);
        if (Number.isFinite(pid) && Number.isFinite(ppid)) map.set(pid, ppid);
      }
      this.ppid = map;
      this.snapshotAt = nowMs();
    }
  }
  alive(pid) { return this.ppid.has(pid); }
  descendants(rootPid) {
    const children = new Map();
    for (const [pid, ppid] of this.ppid) {
      if (!children.has(ppid)) children.set(ppid, []);
      children.get(ppid).push(pid);
    }
    const out = [];
    const queue = [...(children.get(rootPid) || [])];
    const seen = new Set(queue);
    while (queue.length) {
      const p = queue.shift();
      out.push(p);
      for (const c of children.get(p) || []) if (!seen.has(c)) { seen.add(c); queue.push(c); }
    }
    return out;
  }
  killTree(rootPid) {
    if (!rootPid) return [];
    const targets = [...new Set([...this.descendants(rootPid).reverse(), rootPid])];
    const killed = [];
    for (const pid of targets) {
      if (pid === process.pid) continue;
      try { process.kill(pid, "SIGKILL"); killed.push(pid); } catch {}
    }
    return killed;
  }
  stop() { try { this.child?.kill(); } catch {} this.child = null; }
}

// ---------------------------------------------------------------------------------------------
// Runtime
// ---------------------------------------------------------------------------------------------
function createRuntime(ctx) {
  const journal = new Journal();
  const watcher = new ProcessWatcher(journal);
  const activeShells = new Map(); // shellID -> {pid, sessionID, callID, command, startedAt}
  const opByCall = new Map();     // sessionID:callID -> opId
  const blockedTaskFlags = new Map(); // taskID -> { blocked:boolean, reasons:[] }
  const ambiguousRecorded = new Set();
  const activeVerifications = new Map(); // taskID -> {taskID, sessionID, child, pid, cancelled, timedOut, ...}
  const openReservations = new Map();    // reservationId -> {reservationId, sessionID, taskID, estimatedCostUsd, requestIndex, createdAt}
  const sessionReservations = new Map(); // sessionID -> [reservationId] FIFO
  const retryReservation = new Map();    // sessionID -> reservationId reused by a provider retry
  const unresolvedReservations = [];     // {reservationId, taskID, sessionID, estimatedCostUsd, reason}
  let runtimeDir = RT_DIR;
  let faultArmed = process.env.ATHELIA_RUNTIME_FAULT || "";

  function cancelVerification(entry, reason) {
    if (!entry || entry.cancelled) return;
    entry.cancelled = true;
    entry.cancelReason = reason || "cancelled";
    try { if (entry.pid) watcher.killTree(entry.pid); } catch {}
    try { entry.child?.kill(); } catch {}
  }

  function writeState(extra) {
    const tasks = {};
    for (const t of journal.tasks.values()) {
      const ver = [...journal.entries].reverse().find((e) => e.event === "verification.completed" && e.taskID === t.taskID);
      tasks[t.taskID] = {
        sessionID: t.sessionID,
        state: t.finished?.state || (t.finalizing ? "finalizing" : "running"),
        startedAt: t.ts,
        finishedAt: t.finished?.ts || null,
        executionState: ver?.executionState || t.finished?.executionState || null,
        verification: ver ? {
          state: ver.state, passed: !!ver.passed,
          executionCompleted: ver.executionCompleted ?? (ver.executionState === "succeeded"),
          checksPassed: !!ver.checksPassed,
          acceptanceSatisfied: !!ver.acceptanceSatisfied,
          acceptanceCriteria: ver.acceptanceCriteria || null,
          ran: !!(ver.verification && ver.verification.ran),
          skipped: !!(ver.verification && ver.verification.skipped),
          skipReason: ver.verification?.skipReason || null,
          cancelled: !!(ver.verification && ver.verification.cancelled),
          cancelReason: ver.verification?.cancelReason || null,
          exitCode: ver.verification?.exitCode ?? null,
        } : null,
        evidenceSummary: t.finished?.evidenceSummary || null,
        usage: taskUsage(t.taskID),
      };
    }
    const pol = policyFor();
    writeJsonAtomic(STATE, {
      version: VERSION, pid: process.pid, updatedAt: nowMs(), runtimeDir,
      journal: { ok: !journal.broken, error: journal.lastError || null, failures: journal.failures || 0 },
      policy: {
        canonical: pol.canonical, trusted: pol.trusted, trustSource: pol.trustSource || null,
        readOnly: pol.readOnly, requireApproval: pol.requireApproval || [],
        budget: pol.budget || {}, verifyConfigured: !!(pol.verify && Array.isArray(pol.verify.command) && pol.verify.command.length),
        isolation: pol.isolation || null,
      },
      activeTaskBySession: Object.fromEntries(journal.activeTaskBySession),
      lastTaskBySession: Object.fromEntries(journal.lastTaskBySession),
      tasks,
      activeShells: [...activeShells.values()].map((s) => ({ pid: s.pid, sessionID: s.sessionID, shellID: s.shellID })),
      openReservations: [...openReservations.values()].map((r) => ({ ...r })),
      unresolvedReservations: unresolvedReservations.map((r) => ({ ...r })),
      activeVerification: [...activeVerifications.values()].map((v) => ({ taskID: v.taskID, sessionID: v.sessionID, pid: v.pid || null })),
      recoveredBlocked: [...journal.recoveredBlocked].filter((x) => !x.startsWith("__")),
      ...(extra || {}),
    });
  }
  function currentTask(sessionID) {
    const id = journal.activeTaskBySession.get(sessionID) || journal.lastTaskBySession.get(sessionID);
    return id ? journal.tasks.get(id) : null;
  }
  function ensureTask(sessionID, origin) {
    let task = currentTask(sessionID);
    if (task && !task.finished && !task.finalizing) return task;
    if (task && task.finalizing) {
      // A previous task is still verifying; a new prompt admitted in the meantime is queued.
      const q = journal.queuedTasks.get(sessionID) || [];
      const idx = q.findIndex((t) => t && !t.finished && !t.finalizing);
      if (idx >= 0) {
        const [next] = q.splice(idx, 1);
        journal.queuedTasks.set(sessionID, q);
        journal.activeTaskBySession.set(sessionID, next.taskID);
        return next;
      }
      return null;
    }
    const taskID = `task_${nowMs().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
    const ev = journal.write({ event: "task.started", taskID, sessionID, origin: origin || "synthetic", workspace: baseDir() });
    if (!ev) {
      // Do not fabricate an in-memory task when the durable record could not be written.
      writeState();
      return null;
    }
    task = { ...ev, finished: null };
    journal.tasks.set(taskID, task);
    journal.activeTaskBySession.set(sessionID, taskID);
    journal.lastTaskBySession.set(sessionID, taskID);
    return task;
  }
  function taskFlags(taskID) {
    if (!blockedTaskFlags.has(taskID)) blockedTaskFlags.set(taskID, { blocked: false, reasons: [] });
    return blockedTaskFlags.get(taskID);
  }
  function markBlocked(sessionID, reason) {
    const task = ensureTask(sessionID, "synthetic");
    if (!task) return;
    const f = taskFlags(task.taskID);
    if (!f.blocked) { f.blocked = true; }
    if (reason && !f.reasons.includes(reason)) f.reasons.push(reason);
  }
  function baseDir() {
    try { return realOrResolved(ctx.location?.directory || ctx.location?.project?.canonical || process.cwd()); } catch { return process.cwd(); }
  }
  function policyFor() { return workspacePolicyFor(baseDir()); }

  // ---- Recovery (P0.2) ---------------------------------------------------------------------
  async function recover() {
    watcher.start();
    const policy = policyFor();
    const inFlight = [];
    for (const op of journal.ops.values()) {
      if (!op.terminal) inFlight.push(op);
    }
    let applied = 0, notApplied = 0, unknown = 0;
    for (const op of inFlight) {
      const fp = op.fingerprint || `${op.sessionID}|${op.tool}|${op.argsHash}`;
      let classification = "unknown";
      const details = [];
      if (Array.isArray(op.fileStates) && op.fileStates.length) {
        let allPlanned = true, allPre = true;
        for (const fsnap of op.fileStates) {
          const cur = fileState(fsnap.path);
          details.push({ path: fsnap.path, before: fsnap.preHash, planned: fsnap.plannedPostHash, current: cur.hash });
          if (!(cur.exists === fsnap.preExists && cur.hash === fsnap.preHash)) allPre = false;
          if (!(cur.exists === true && cur.hash === fsnap.plannedPostHash)) allPlanned = false;
        }
        if (allPlanned && !allPre) classification = "applied";
        else if (allPre) classification = "not_applied";
        else classification = "unknown";
      } else if (FILE_TOOLS.has(op.tool)) {
        classification = "unknown";
      } else {
        // Shell (or other side-effecting tool) cannot be decided from filesystem state.
        classification = "unknown";
      }
      const event = classification === "applied" ? "op.recovered_applied" : classification === "not_applied" ? "op.recovered_not_applied" : "op.recovered_unknown";
      const rec = journal.write({
        event, opId: op.opId, sessionID: op.sessionID, taskID: op.taskID, tool: op.tool, fingerprint: fp,
        classification, detail: clip(details, 1200),
        note: classification === "applied"
          ? "Operation was in flight when the previous runtime process stopped; workspace files already match the planned post-state. Replay is blocked to prevent duplicate side effects."
          : classification === "not_applied"
            ? "Operation was in flight when the previous runtime process stopped; workspace files still match the recorded pre-state. Outcome is recorded as not applied."
            : "Operation was in flight when the previous runtime process stopped and its outcome cannot be proven from workspace state. Replay is blocked; human review required.",
      });
      const stored = journal.ops.get(op.opId);
      if (stored) { stored.terminal = rec; stored.terminalEvent = event; }
      if (classification !== "not_applied") journal.recoveredBlocked.add(fp);
      journal.recoveredOps.push({ opId: op.opId, tool: op.tool, classification, event });
      if (classification === "applied") applied++;
      else if (classification === "not_applied") notApplied++;
      else unknown++;
    }
    // Open model steps => ambiguous provider charge.
    let ambiguous = 0;
    for (const st of [...journal.openSteps.values()]) {
      journal.write({ event: "usage.ambiguous", assistantMessageID: st.assistantMessageID, sessionID: st.sessionID, taskID: st.taskID, model: st.model || null, reason: "process_restarted", reconciliation: "pending" });
      journal.openSteps.delete(st.assistantMessageID);
      ambiguous++;
    }
    // Model requests that were reserved before dispatch but never settled => unresolved charges.
    const settledReservationIds = new Set();
    const unresolvedReservationIds = new Set();
    for (const e of journal.entries) {
      if (e.event === "budget.reservation_settled") settledReservationIds.add(e.reservationId);
      if (e.event === "budget.reservation_unresolved") unresolvedReservationIds.add(e.reservationId);
    }
    const recoveredUnresolved = [];
    for (const e of journal.entries) {
      if (e.event !== "budget.reservation_created") continue;
      if (settledReservationIds.has(e.reservationId) || unresolvedReservationIds.has(e.reservationId)) continue;
      if (recoveredUnresolved.some((r) => r.reservationId === e.reservationId)) continue;
      const rec = { reservationId: e.reservationId, sessionID: e.sessionID, taskID: e.taskID, estimatedCostUsd: e.estimatedCostUsd, reason: "process_restarted", reconciliation: "pending" };
      recoveredUnresolved.push(rec);
      unresolvedReservationIds.add(e.reservationId);
      journal.write({ event: "budget.reservation_unresolved", ...rec });
    }
    journal.unresolvedOnRecovery = recoveredUnresolved;
    // Unfinished tasks => interrupted by process restart, no longer running.
    let interruptedTasks = 0;
    for (const t of journal.tasks.values()) {
      if (t.finished) continue;
      const reason = "process_restarted";
      journal.write({ event: "task.finished", taskID: t.taskID, sessionID: t.sessionID, state: "interrupted", executionState: "interrupted", reason, recovered: true });
      const stored = journal.tasks.get(t.taskID);
      if (stored) stored.finished = { event: "task.finished", state: "interrupted" };
      journal.activeTaskBySession.delete(t.sessionID);
      interruptedTasks++;
    }
    // Pending approvals: query engine for sessions that asked/received approvals.
    const approvalSessions = new Set();
    for (const e of journal.entries) if (e.event === "approval.asked" || e.event === "approval.required") approvalSessions.add(e.sessionID);
    const pending = [];
    const enginePendingIDs = new Set();
    for (const sid of approvalSessions) {
      if (!sid || !ctx.permission?.list) continue;
      try {
        const res = await ctx.permission.list({ sessionID: sid });
        const list = res?.data || res || [];
        for (const item of Array.isArray(list) ? list : []) {
          const rid = item.id || item.requestID;
          if (rid) enginePendingIDs.add(rid);
          const record = { requestID: rid, sessionID: sid, action: item.action, resources: item.resources || [], source: item.source || null, restored: true };
          pending.push(record);
          if (record.requestID) journal.pendingApprovals.set(record.requestID, record);
        }
      } catch (err) { /* session may not exist on this server */ }
    }
    // Pending approvals the journal knew about but the engine no longer retains after restart.
    const lostPending = [];
    for (const [rid, p] of [...journal.pendingApprovals.entries()]) {
      if (p.restored) continue;
      if (enginePendingIDs.has(rid)) continue;
      const record = {
        requestID: rid, sessionID: p.sessionID, action: p.action, resources: p.resources || [], source: p.source || null,
        engineRetained: false,
        note: "Pending approval was recorded by the runtime before shutdown but is no longer pending in the engine after restart; the tool call did not run and will be re-evaluated (and re-asked) if the model retries it.",
      };
      lostPending.push(record);
      journal.write({ event: "approval.orphaned", ...record });
      journal.pendingApprovals.delete(rid);
    }
    const summary = {
      version: VERSION, recoveredAt: nowMs(), workspace: policy.canonical, defaultPolicy: policy.defaultPolicy,
      inFlightOps: inFlight.map((o) => ({ opId: o.opId, tool: o.tool, sessionID: o.sessionID, classification: journal.recoveredOps.find((r) => r.opId === o.opId)?.classification || "none" })),
      applied, notApplied, unknown, interruptedTasks, ambiguousCharges: ambiguous, unresolvedCharges: recoveredUnresolved.length, unresolvedReservations: recoveredUnresolved,
      pendingApprovals: pending, lostPendingApprovals: lostPending,
      blockedFingerprints: [...journal.recoveredBlocked].filter((x) => !x.startsWith("__")),
      policy: { trusted: policy.trusted, trustSource: policy.trustSource, readOnly: policy.readOnly, allowNetworkTools: policy.allowNetworkTools, allowOutsideWorkspace: policy.allowOutsideWorkspace, requireApproval: policy.requireApproval, budget: policy.budget, isolation: policy.isolation },
    };
    journal.recoverySummary = summary;
    journal.write({ event: "recovery.completed", ...summary, inFlightOps: summary.inFlightOps });
    writeJsonAtomic(RECOVERY, summary);
    journal.write({ event: "runtime.start", version: VERSION, pid: process.pid, workspace: policy.canonical, runtimeDir, trusted: policy.trusted, readOnly: policy.readOnly });
    writeState();
    return summary;
  }

  // ---- File planning (revision-aware mutations) ---------------------------------------------
  function resolveToolPath(raw) {
    if (!raw || typeof raw !== "string") return null;
    const base = baseDir();
    const abs = path.isAbsolute(raw) ? raw : path.join(base, raw);
    return realOrResolved(abs);
  }
  function toolPaths(tool, input) {
    const out = [];
    const add = (p) => { const r = resolveToolPath(p); if (r && !out.includes(r)) out.push(r); };
    if (typeof input?.path === "string") add(input.path);
    if (typeof input?.filePath === "string") add(input.filePath);
    if (typeof input?.file === "string") add(input.file);
    if (typeof input?.filepath === "string") add(input.filepath);
    if (Array.isArray(input?.files)) {
      for (const f of input.files) {
        if (typeof f === "string") add(f);
        else if (f && typeof f === "object") add(f.path || f.file || f.filePath);
      }
    }
    return out;
  }
  function plannedEditHash(original, oldString, newString, replaceAll) {
    // The engine's edit tool normalizes line endings; mirror its outcome so crash recovery
    // can tell "already applied" from "not applied / externally changed".
    const fileHasCrlf = original.includes(Buffer.from("\r\n"));
    const pairs = [];
    if (fileHasCrlf) pairs.push([oldString.replace(/\r?\n/g, "\r\n"), newString.replace(/\r?\n/g, "\r\n")]);
    pairs.push([oldString, newString]);
    pairs.push([oldString.replace(/\r\n/g, "\n"), newString.replace(/\r\n/g, "\n")]);
    for (const [o, n] of pairs) {
      const oldBuf = Buffer.from(o, "utf8");
      const newBuf = Buffer.from(n, "utf8");
      const idx = original.indexOf(oldBuf);
      if (idx < 0) continue;
      let next;
      if (replaceAll === true) next = Buffer.from(original.toString("utf8").split(o).join(n), "utf8");
      else next = Buffer.concat([original.subarray(0, idx), newBuf, original.subarray(idx + oldBuf.length)]);
      return sha256(next);
    }
    return null;
  }
  function planFileMutation(tool, input, paths) {
    const states = [];
    for (const p of paths) {
      const pre = fileState(p);
      const entry = { path: p, preExists: pre.exists, preHash: pre.hash, plannedPostHash: null, plannedPostExists: true };
      try {
        if (tool === "write" && typeof input?.content === "string" && normPath(p) === normPath(resolveToolPath(input.path || input.filePath || input.file))) {
          entry.plannedPostHash = sha256(Buffer.from(input.content, "utf8"));
        } else if (tool === "edit" && typeof input?.oldString === "string" && typeof input?.newString === "string" && pre.exists) {
          const original = fs.readFileSync(p);
          entry.plannedPostHash = plannedEditHash(original, input.oldString, input.newString, input.replaceAll === true);
        }
      } catch {}
      states.push(entry);
    }
    return states;
  }

  // ---- Verification (P0.5) -----------------------------------------------------------------
  // Independent verification respects execution policy: it never runs for a blocked task, an
  // untrusted workspace or a read-only workspace, and a blocked task always remains blocked.
  // The verifier is an async child process tracked for cancellation (engine interrupt event,
  // runtime control file `cancel-verification`, or timeout -> owned tree killed).
  async function runVerification(task, execState, policy, extra) {
    const verify = policy.verify;
    const taskID = task?.taskID || null;
    const sessionID = task?.sessionID || null;
    const ops = [...journal.ops.values()].filter((o) => o.taskID === taskID);
    const appliedOps = ops.filter((o) => o.terminalEvent === "op.completed");
    const changedFiles = [...new Set(appliedOps.flatMap((o) => (o.fileStates || []).map((f) => f.path)))];
    const blocked = !!extra?.blocked;
    const hasVerify = !!(verify && Array.isArray(verify.command) && verify.command.length);
    let verification = { ran: false, passed: false, exitCode: null, durationMs: 0, command: null, outputTail: "", checks: [], skipped: false, skipReason: null, cancelled: false, cancelReason: null };
    let state;
    if (execState === "interrupted") {
      state = "interrupted";
    } else if (blocked) {
      // Never upgrade a blocked task with a passing verifier; do not execute repository checks.
      state = "blocked";
      if (hasVerify) {
        verification.skipped = true;
        verification.skipReason = "task_blocked";
        journal.write({ event: "verification.skipped", taskID, sessionID, reason: "task_blocked" });
      }
    } else if (execState === "failed") {
      state = "failed";
    } else if (hasVerify && !policy.trusted) {
      verification.skipped = true;
      verification.skipReason = "workspace_untrusted";
      journal.write({ event: "verification.skipped", taskID, sessionID, reason: "workspace_untrusted" });
      state = "unverified";
    } else if (hasVerify && policy.readOnly) {
      verification.skipped = true;
      verification.skipReason = "workspace_read_only";
      journal.write({ event: "verification.skipped", taskID, sessionID, reason: "workspace_read_only" });
      state = "unverified";
    } else if (hasVerify && execState === "succeeded") {
      const cmd = verify.command.map(String);
      const timeout = Number(verify.timeoutMs || 60000);
      const { env: cleanEnv } = sanitizedEnv(process.env, policy.stripEnvPatterns);
      const started = nowMs();
      journal.write({ event: "verification.started", taskID, sessionID, command: cmd, cwd: baseDir(), timeoutMs: timeout });
      let child;
      let spawnError = null;
      try {
        child = cp.spawn(cmd[0], cmd.slice(1), { cwd: baseDir(), env: cleanEnv, windowsHide: true, stdio: ["ignore", "pipe", "pipe"] });
      } catch (err) {
        spawnError = String(err && err.message ? err.message : err);
      }
      if (!child) {
        verification = { ran: true, passed: false, exitCode: null, timedOut: false, cancelled: false, cancelReason: null, durationMs: nowMs() - started, command: cmd, outputTail: "", spawnError, skipped: false, skipReason: null, checks: [{ name: "verify_command", kind: "independent_test_run", passed: false, exitCode: null, timedOut: false, cancelled: false }] };
        state = "unverified";
      } else {
        let out = "", errOut = "";
        const entry = { taskID, sessionID, child, pid: child.pid || null, cancelled: false, cancelReason: null, timedOut: false, spawnError: null, finished: false };
        activeVerifications.set(taskID, entry);
        writeState();
        child.stdout?.on("data", (d) => { out += d.toString("utf8"); if (out.length > 131072) out = out.slice(-65536); });
        child.stderr?.on("data", (d) => { errOut += d.toString("utf8"); if (errOut.length > 131072) errOut = errOut.slice(-65536); });
        const timer = setTimeout(() => {
          if (entry.finished) return;
          entry.timedOut = true;
          try { if (entry.pid) watcher.killTree(entry.pid); } catch {}
          try { child.kill(); } catch {}
        }, timeout);
        const res = await new Promise((resolve) => {
          let settled = false;
          const done = (r) => { if (settled) return; settled = true; resolve(r); };
          child.on("error", (err) => { entry.spawnError = String(err && err.message ? err.message : err); done({ code: null, signal: null }); });
          child.on("close", (code, signal) => { done({ code: typeof code === "number" ? code : null, signal: signal || null }); });
        });
        clearTimeout(timer);
        entry.finished = true;
        activeVerifications.delete(taskID);
        const durationMs = nowMs() - started;
        const combined = `${out}${errOut}`;
        const timedOut = entry.timedOut;
        const cancelled = entry.cancelled;
        const exitCode = res.code;
        const spawnErr = entry.spawnError || null;
        const passed = !timedOut && !cancelled && !spawnErr && exitCode === 0;
        verification = {
          ran: true, passed, exitCode, signal: res.signal, timedOut, cancelled, cancelReason: entry.cancelReason,
          durationMs, command: cmd, outputTail: combined.slice(-2000), spawnError: spawnErr, skipped: false, skipReason: null,
          checks: [{ name: "verify_command", kind: "independent_test_run", passed, exitCode, timedOut, cancelled }],
        };
        if (cancelled) {
          journal.write({ event: "verification.cancelled", taskID, sessionID, reason: entry.cancelReason || "cancelled", durationMs, exitCode });
          state = "interrupted";
        } else if (passed) {
          state = "verified";
        } else if (timedOut || spawnErr) {
          state = "unverified";
        } else {
          state = "failed";
        }
      }
    } else if (hasVerify) {
      state = "unverified";
    } else {
      state = "completed";
    }
    const record = {
      event: "verification.completed", taskID, sessionID, state, executionState: execState,
      // Explicit distinction: execution finished, independent checks passed, acceptance satisfied.
      executionCompleted: execState === "succeeded",
      checksPassed: verification.ran && verification.passed,
      acceptanceSatisfied: state === "verified",
      acceptanceCriteria: verification.ran
        ? "independent verification command exited 0 after execution completed"
        : state === "blocked" ? "not accepted: blocked by runtime policy" : state === "completed" ? "not independently verified: no verification configured" : state === "interrupted" ? "not accepted: interrupted" : state === "failed" ? "not accepted: execution or checks failed" : "not accepted: verification could not be established",
      passed: state === "verified", verification, evidence: {
        appliedOps: appliedOps.map((o) => ({ opId: o.opId, tool: o.tool, paths: (o.fileStates || []).map((f) => f.path), preHash: (o.fileStates || []).map((f) => f.preHash), postHash: (o.fileStates || []).map((f) => f.postHash) })),
        changedFiles, blocked, blockedReasons: extra?.reasons || [], policyTrusted: policy.trusted, policyReadOnly: policy.readOnly,
      },
      limitations: policy.isolation.disclosure,
    };
    journal.write(record);
    const fin = journal.write({
      event: "task.finished", taskID, sessionID, state, executionState: execState, blocked,
      reason: state === "interrupted" ? (verification.cancelReason || extra?.reason || "interrupted") : undefined,
      evidenceSummary: { changedFiles, verifyExit: verification.exitCode, verifyRan: verification.ran, verifySkipped: verification.skipped, skipReason: verification.skipReason },
    });
    if (task) task.finished = fin || { event: "task.finished", state, unpersisted: true };
    if (sessionID && journal.activeTaskBySession.get(sessionID) === taskID) {
      journal.activeTaskBySession.delete(sessionID);
      const q = journal.queuedTasks.get(sessionID) || [];
      if (q.length) {
        const next = q.shift();
        journal.queuedTasks.set(sessionID, q);
        journal.activeTaskBySession.set(sessionID, next.taskID);
      }
    }
    writeState();
    return record;
  }
  function finishTask(sessionID, execState, reason) {
    const task = currentTask(sessionID);
    const policy = policyFor();
    if (!task) {
      // Execution occurred without a prompt hook (synthetic / resumed): still record it.
      const t = ensureTask(sessionID, "synthetic");
      return t ? finalize(t, execState, reason, policy) : null;
    }
    if (task.finished || task.finalizing) {
      return null;
    }
    return finalize(task, execState, reason, policy);
  }
  function finalize(task, execState, reason, policy) {
    if (!task || !task.taskID || task.finished || task.finalizing) return null;
    if (journal.broken) {
      writeState();
      return null;
    }
    task.finalizing = true;
    const flags = taskFlags(task.taskID);
    // Reservations that never settled (failed/interrupted execution or an abandoned retry)
    // become unresolved charges pending reconciliation.
    if (execState !== "succeeded") {
      releaseReservationsUnresolved(task.sessionID, "execution_" + execState);
    } else {
      // Any leftover reservation at successful settle is recorded as unresolved rather than lost.
      releaseReservationsUnresolved(task.sessionID, "unsettled_at_completion");
    }
    if (execState === "interrupted" && reason) {
      journal.write({ event: "task.interrupt_reason", taskID: task.taskID, sessionID: task.sessionID, reason });
    }
    writeState();
    return runVerification(task, execState, policy, { blocked: flags.blocked, reasons: flags.reasons, reason })
      .catch((err) => { journal.write({ event: "runtime.error", where: "verification", error: String(err) }); })
      .finally(() => { task.finalizing = false; writeState(); });
  }

  // ---- Budget reservation helpers (P0.6) ---------------------------------------------------
  function estimateReserveUsd(taskID, policy) {
    const b = policy.budget || {};
    if (typeof b.reservePerRequestUsd === "number" && b.reservePerRequestUsd >= 0) return b.reservePerRequestUsd;
    const u = taskUsage(taskID);
    if (u.steps > 0 && u.costUsd > 0) return u.costUsd / u.steps;
    return 0.01;
  }
  function unresolvedCostForTask(taskID) {
    let sum = 0;
    for (const r of unresolvedReservations) if (r.taskID === taskID) sum += Number(r.estimatedCostUsd || 0);
    for (const e of journal.entries) {
      if (e.event === "budget.reservation_unresolved" && e.taskID === taskID && !unresolvedReservations.some((r) => r.reservationId === e.reservationId)) {
        sum += Number(e.estimatedCostUsd || 0);
      }
    }
    return sum;
  }
  function releaseReservationsUnresolved(sessionID, reason) {
    const ids = [...(sessionReservations.get(sessionID) || [])];
    sessionReservations.delete(sessionID);
    for (const rid of ids) {
      const r = openReservations.get(rid);
      if (!r) continue;
      openReservations.delete(rid);
      const rec = { reservationId: rid, sessionID: r.sessionID, taskID: r.taskID, estimatedCostUsd: r.estimatedCostUsd, reason, reconciliation: "pending" };
      unresolvedReservations.push(rec);
      journal.write({ event: "budget.reservation_unresolved", ...rec });
    }
  }

  // ---- Tool classification / policy checks -------------------------------------------------
  function mutatingActionFor(action) { return MUTATING_ACTIONS.has(action); }
  function approvalNeeded(policy, action) { return Array.isArray(policy.requireApproval) && policy.requireApproval.includes(action); }

  function checkFileBoundary(policy, tool, input) {
    if (!FILE_TOOLS.has(tool) && tool !== "read") return null;
    const paths = toolPaths(tool, input);
    for (const p of paths) {
      if (!isInside(policy.canonical, p)) {
        return { message: `Workspace boundary: ${tool} target "${p}" is outside workspace "${policy.canonical}".`, path: p };
      }
    }
    return null;
  }

  // ---- Hook: prompt admission (task creation) ----------------------------------------------
  function onPrompt(e) {
    const sessionID = e.sessionID;
    const taskID = e.messageID || `task_${nowMs().toString(36)}`;
    const text = String(e.prompt?.text || "");
    // If a task is already active, queue the new task.
    if (journal.tasks.has(taskID)) return;
    const ev = journal.write({
      event: "task.started", taskID, sessionID, origin: "prompt", promptHash: sha256(text), promptChars: text.length, workspace: baseDir(),
      budget: policyFor().budget || {},
    });
    if (!ev) {
      writeState();
      return;
    }
    const task = { ...ev, finished: null };
    journal.tasks.set(taskID, task);
    const active = journal.activeTaskBySession.get(sessionID);
    const activeTask = active ? journal.tasks.get(active) : null;
    if (activeTask && (!activeTask.finished || activeTask.finalizing) && active !== taskID) {
      if (!journal.queuedTasks.has(sessionID)) journal.queuedTasks.set(sessionID, []);
      journal.queuedTasks.get(sessionID).push(task);
      journal.write({ event: "task.queued", taskID, sessionID, behind: active });
    } else {
      journal.activeTaskBySession.set(sessionID, taskID);
    }
    journal.lastTaskBySession.set(sessionID, taskID);
    writeState();
  }

  // ---- Hook: permission evaluation (P0.3) --------------------------------------------------
  async function onPermissionEvaluate(e) {
    try {
      const policy = policyFor();
      const action = String(e.action || "");
      const resources = Array.isArray(e.resources) ? e.resources.map(String) : [];
      const effectIn = e.effect;
      const before = { action, resources, effect: e.effect, message: e.message, sessionID: e.sessionID };
      const setDeny = (reason, code) => {
        e.effect = "deny";
        e.message = reason;
        journal.write({ event: "policy.denied", code: code || "policy", sessionID: e.sessionID, action, resources, reason, source: e.source || null });
        markBlocked(e.sessionID, `${code || "policy"}:${action}`);
      };
      // 0) Team-managed session policy (ATH-ELIA-ARCH-03): read-only allowlist, default deny.
      const teamPolicy = loadTeamSessionPolicy(e.sessionID);
      if (teamPolicy && teamPolicy.readOnly) {
        if (teamPolicy.invalid) {
          setDeny("Team session policy is malformed; read-only default deny applied.", "team_policy_invalid");
          return;
        }
        const actionAllowed = Array.isArray(teamPolicy.allowedTools) ? teamPolicy.allowedTools.includes(action) : TEAM_READ_ONLY_TOOLS.has(action);
        const netAllowed = TEAM_NETWORK_TOOLS.has(action) && teamPolicy.allowNetworkTools && (!Array.isArray(teamPolicy.allowedTools) || teamPolicy.allowedTools.includes(action));
        if (!actionAllowed && !netAllowed) {
          setDeny(`Team session ${teamPolicy.role} is read-only: runtime denied ${action}.`, "team_read_only");
          return;
        }
      }
      // Fail closed when durable recording is unavailable: no new mutating/network actions.
      if (journal.broken && (MUTATING_ACTIONS.has(action) || NETWORK_ACTIONS.has(action) || action === "external_directory")) {
        e.effect = "deny";
        e.message = `Athelia runtime journal unavailable (${journal.lastError || "disk write failed"}); ${action} is blocked.`;
        markBlocked(e.sessionID, "journal_unavailable:" + action);
        return;
      }
      // 1) Workspace trust gate: untrusted workspaces are preview-only.
      if (!policy.trusted) {
        const readOnlyActions = new Set(["read", "glob", "grep", "question"]);
        if (!readOnlyActions.has(action)) {
          setDeny(`Workspace is untrusted (preview only): runtime denied ${action}. Trust the workspace before allowing changes.`, "untrusted");
          return;
        }
      }
      // 2) Read-only workspace: no edits or shell.
      if (policy.readOnly && (action === "edit" || action === "shell" || action === "execute")) {
        setDeny(`Workspace is read-only: runtime denied ${action}.`, "read_only");
        return;
      }
      // 3) Workspace boundary for external paths.
      if (action === "external_directory" && !policy.allowOutsideWorkspace) {
        setDeny(`Workspace boundary: external directory access denied (${resources.join(", ")}).`, "outside_workspace");
        return;
      }
      if ((action === "edit" || action === "read") && !policy.allowOutsideWorkspace) {
        for (const r of resources) {
          // Resources may be relative to the location or canonical external absolute paths.
          let abs;
          if (path.isAbsolute(r)) abs = realOrResolved(r);
          else abs = realOrResolved(path.join(baseDir(), r));
          if (!isInside(policy.canonical, abs)) {
            setDeny(`Workspace boundary: ${action} resource "${r}" resolves outside workspace "${policy.canonical}".`, "outside_workspace");
            return;
          }
        }
      }
      // 4) Network tools.
      if (NETWORK_ACTIONS.has(action) && !policy.allowNetworkTools) {
        setDeny(`Network access is disabled by workspace policy: runtime denied ${action}.`, "network");
        return;
      }
      // 5) Shell deny patterns.
      if (action === "shell") {
        for (const r of resources) {
          const hit = shellDenyMatch(r, policy);
          if (hit) { setDeny(`Shell command blocked by runtime policy (${hit}).`, "shell_deny"); return; }
        }
      }
      // 6) Exact, revocable approvals for actions in requireApproval.
      if (approvalNeeded(policy, action) && (effectIn === "allow" || effectIn === "ask")) {
        const grant = findGrant(policy, action, resources);
        if (grant) {
          e.effect = "allow";
          e.message = undefined;
          if (typeof grant.remaining === "number") {
            consumeGrant(grant);
            journal.write({ event: "grant.used", grantId: grant.id, workspace: policy.canonical, action, resources, remainingAfter: Math.max(0, grant.remaining - 1), sessionID: e.sessionID, source: e.source || null });
          } else {
            journal.write({ event: "grant.used", grantId: grant.id, workspace: policy.canonical, action, resources, remainingAfter: null, sessionID: e.sessionID, source: e.source || null });
          }
        } else {
          e.effect = "ask";
          e.message = `Athelia runtime: exact approval required for ${action}: ${resources.join(" ")}`;
          journal.write({ event: "approval.required", sessionID: e.sessionID, action, resources, source: e.source || null, previousEffect: effectIn });
        }
      }
      if (effectIn !== e.effect || mutatingActionFor(action) || NETWORK_ACTIONS.has(action)) {
        journal.write({ event: "approval.evaluated", sessionID: e.sessionID, action, resources: clip(resources, 600), effectIn, effectOut: e.effect, message: e.message || null, source: e.source || null, trusted: policy.trusted, readOnly: policy.readOnly });
      }
    } catch (err) {
      // Never fail open on runtime errors for mutating actions.
      try {
        if (MUTATING_ACTIONS.has(String(e.action || "")) || NETWORK_ACTIONS.has(String(e.action || ""))) {
          e.effect = "deny";
          e.message = `Athelia runtime policy evaluation error: ${String(err)}`;
          journal.write({ event: "policy.error", sessionID: e.sessionID, action: e.action, resources: e.resources, error: String(err) });
        }
      } catch {}
    }
  }

  // ---- Hook: tool execute.before (P0.2/P0.3/P0.4) -----------------------------------------
  function classifyToolName(tool) {
    if (FILE_TOOLS.has(tool)) return (tool === "edit" || tool === "write" || tool === "patch" || tool === "multiedit" || tool === "apply_patch" || tool === "notebook_edit") ? "file_mutation" : "file_read";
    if (SHELL_TOOLS.has(tool)) return "shell";
    if (tool === "read") return "file_read";
    if (tool === "grep" || tool === "glob") return "search";
    if (tool === "webfetch" || tool === "websearch") return "network";
    return "other";
  }
  function relToolPaths(policy, paths) {
    const out = [];
    for (const p of paths || []) {
      try {
        const rel = path.relative(policy.canonical, p).replace(/\\/g, "/");
        if (!rel.startsWith("..") && !path.isAbsolute(rel)) out.push(rel);
        else out.push("[outside-workspace]");
      } catch { out.push("[unknown]"); }
    }
    return [...new Set(out)];
  }
  async function onToolBefore(e) {
    const tool = String(e.tool || "");
    const rawInput = e.input && typeof e.input === "object" ? e.input : {};
    const sessionID = e.sessionID || "unknown";
    const callID = e.id || `call_${nowMs()}`;
    const opId = `${sessionID}:${callID}`;
    const argsHash = jsonHash(rawInput);
    const fingerprint = `${sessionID}|${tool}|${argsHash}`;
    const policy = policyFor();
    const task = ensureTask(sessionID, "synthetic");
    const taskID = task?.taskID || null;
    const t0 = nowMs();
    const paths = (FILE_TOOLS.has(tool) || tool === "read" || tool === "grep" || tool === "glob") && tool !== "patch" ? toolPaths(tool, rawInput) : [];
    let rawInputText = "";
    try { rawInputText = stableStringify(rawInput); } catch { rawInputText = ""; }
    const inputBytes = rawInputText ? Buffer.byteLength(rawInputText, "utf8") : 0;
    const inputChars = rawInputText.length;
    const toolClass = classifyToolName(tool);
    const filesAccessed = relToolPaths(policy, paths);
    if (journal.broken && (MUTATING_TOOLS.has(tool) || tool === "webfetch" || tool === "websearch")) {
      throw new Error(`Athelia runtime journal unavailable (${journal.lastError || "disk write failed"}); refusing to execute ${tool} without a durable execution record.`);
    }
    const block = (code, message, extra) => {
      journal.write({ event: "op.blocked", opId, tool, sessionID, taskID, callID, argsHash, fingerprint, code, message, input: clip(rawInput, 1500), inputBytes, inputChars, toolClass, filesAccessed, permissionInterruption: true, ...(extra || {}) });
      markBlocked(sessionID, code);
      const fkey = `${taskID}|${tool}|${argsHash}`;
      journal.failureCounts.set(fkey, (journal.failureCounts.get(fkey) || 0) + 1);
      // Throwing rejects the tool call; the engine reports the message to the model and never executes it.
      throw new Error(message);
    };
    // 0) Team-managed read-only session policy (ATH-ELIA-ARCH-03): explicit tool allowlist that
    // covers every tool route, including custom/MCP tools (unknown names are denied).
    const teamPolicy = loadTeamSessionPolicy(sessionID);
    if (teamPolicy && teamPolicy.readOnly && !teamToolAllowed(teamPolicy, tool)) {
      block("team_read_only", `Team session is read-only: runtime blocked ${tool}.`, { teamRole: teamPolicy.role || null });
    }
    // 1) Duplicate invocation of the same tool call id.
    const existing = journal.ops.get(opId);
    if (existing && existing.terminal) {
      block("duplicate_call", `Runtime blocked duplicate execution of tool call ${callID} (already recorded as ${existing.terminalEvent}).`);
    }
    // 2) Recovered side-effect protection (P0.2).
    if (!policy.allowReplayAfterRecovery && journal.recoveredBlocked.has(fingerprint)) {
      journal.write({ event: "op.blocked", opId, tool, sessionID, taskID, callID, argsHash, fingerprint, code: "duplicate_side_effect", message: "Recovered operation fingerprint blocked" });
      markBlocked(sessionID, "duplicate_side_effect");
      throw new Error("Runtime blocked a likely duplicate side effect: an interrupted operation with the same tool and arguments was recovered as applied or unknown-outcome. Review the workspace and start a new task instead of replaying it.");
    }
    // 3) Repeated identical failure circuit breaker (P0.4).
    const fkey = `${taskID}|${tool}|${argsHash}`;
    const failures = journal.failureCounts.get(fkey) || 0;
    if (policy.maxFailureRepeats > 0 && failures >= policy.maxFailureRepeats) {
      journal.write({ event: "failure.breaker_open", taskID, sessionID, tool, argsHash, failures, code: "repeated_failure" });
      block("repeated_failure", `Runtime circuit breaker: this exact ${tool} operation already failed ${failures} times in this task; automatic retries are stopped.`);
    }
    // 4) Trust / read-only / network gating at the execution boundary (P0.3).
    if (!policy.trusted) {
      if (!READ_ONLY_TOOLS.has(tool)) {
        block("untrusted", `Workspace is untrusted (preview only): runtime blocked ${tool}. Trust the workspace before running changes.`);
      }
    }
    if (policy.readOnly && MUTATING_TOOLS.has(tool)) {
      block("read_only", `Workspace is read-only: runtime blocked ${tool}.`);
    }
    if ((tool === "webfetch" || tool === "websearch") && !policy.allowNetworkTools) {
      block("network", `Network access is disabled by workspace policy: runtime blocked ${tool}.`);
    }
    // 5) File boundary (canonical paths incl. symlink/junction targets).
    const boundary = checkFileBoundary(policy, tool, rawInput);
    if (boundary) block("outside_workspace", boundary.message, { target: boundary.path });
    // 6) Shell deny patterns.
    if (SHELL_TOOLS.has(tool)) {
      const hit = shellDenyMatch(rawInput.command, policy);
      if (hit) block("shell_deny", `Shell command blocked by runtime policy (${hit}): ${clip(rawInput.command, 200)}`);
    }
    // 7) Task budget gate before side effects.
    if (budgetExceeded(task, policy)) {
      journal.write({ event: "budget.exceeded", taskID, sessionID, tool, stage: "tool_before", budget: policy.budget || {}, used: taskUsage(taskID) });
      block("budget", "Runtime budget exhausted for this task; further tool operations are blocked.");
    }
    // 8) Journal op.started BEFORE execution (write-ahead), with pre-image and planned post-state.
    const fileStates = FILE_TOOLS.has(tool) && tool !== "patch" ? planFileMutation(tool, rawInput, paths) : [];
    const started = journal.write({
      event: "op.started", opId, tool, sessionID, taskID, callID, messageID: e.messageID || null, agent: e.agent || null,
      argsHash, fingerprint, workspace: policy.canonical, trusted: policy.trusted, readOnly: policy.readOnly,
      toolClass, inputBytes, inputChars, filesAccessed, startedAt: t0,
      input: tool === "edit" || tool === "write" || tool === "patch" ? clip({ path: rawInput.path, filePath: rawInput.filePath, replaceAll: rawInput.replaceAll, bytes: typeof rawInput.content === "string" ? rawInput.content.length : undefined }, 800) : clip(rawInput, 1500),
      fileStates, command: SHELL_TOOLS.has(tool) ? clip(rawInput.command, 1000) : undefined,
      policySnapshot: { trusted: policy.trusted, readOnly: policy.readOnly, allowNetworkTools: policy.allowNetworkTools, requireApproval: policy.requireApproval },
    });
    if (!started) {
      // Durable recording failed: never execute on an in-memory-only record.
      if (taskID) {
        const f = taskFlags(taskID);
        f.blocked = true;
        if (!f.reasons.includes("journal_unavailable")) f.reasons.push("journal_unavailable");
      }
      writeState();
      throw new Error(`Athelia runtime journal write failed (${journal.lastError || "unknown error"}); refusing to execute ${tool} without a durable execution record.`);
    }
    journal.ops.set(opId, { ...started, terminal: null });
    opByCall.set(opId, opId);
    writeState();
  }

  // ---- Hook: tool execute.after ------------------------------------------------------------
  function onToolAfter(e) {
    const tool = String(e.tool || "");
    const sessionID = e.sessionID || "unknown";
    const callID = e.id || "";
    const opId = `${sessionID}:${callID}`;
    const op = journal.ops.get(opId);
    let status = e.status === "completed" ? "completed" : "error";
    const durationMs = op ? nowMs() - op.ts : 0;
    // Test fault injection: simulates a process crash immediately after the tool modified files
    // but before the runtime recorded the terminal journal entry. Never enabled in normal runs.
    if (faultArmed && (faultArmed === "crash_before_complete" || faultArmed === `crash_before_complete:${tool}`)) {
      faultArmed = "";
      try { fs.writeFileSync(path.join(RT_DIR, "fault-injected.txt"), `fault=${process.env.ATHELIA_RUNTIME_FAULT} tool=${tool} call=${callID} ts=${nowMs()}\n`); } catch {}
      process.exit(137);
    }
    if (!op) {
      journal.write({ event: "op.untracked", tool, sessionID, callID, status, note: "execute.after without matching op.started" });
      return;
    }
    const fileStates = (op.fileStates || []).map((f) => {
      const cur = fileState(f.path);
      return { path: f.path, preHash: f.preHash, preExists: f.preExists, plannedPostHash: f.plannedPostHash, postHash: cur.hash, postExists: cur.exists };
    });
    let errorMessage = status === "error" ? String(e.error?.message || e.error || "tool error") : null;
    let resultText = status === "completed" ? (() => {
      try {
        const content = e.result?.content;
        if (Array.isArray(content)) return content.map((c) => c?.text || "").join("\n");
        return String(content ?? "");
      } catch { return ""; }
    })() : "";
    // P0.4: opencode moves a shell command that exceeds its timeout to the background instead of
    // terminating it. The runtime treats that as a timeout failure and terminates the owned tree.
    if (SHELL_TOOLS.has(tool) && status === "completed") {
      const bg = resultText.match(/moved to the background \(shell ID: ([^)]+)\)/);
      if (bg) {
        const shellID = bg[1];
        const shell = activeShells.get(shellID) || [...activeShells.values()].find((s) => s.sessionID === sessionID);
        const killed = shell ? watcher.killTree(shell.pid) : [];
        if (shell) activeShells.delete(shell.shellID);
        journal.write({ event: "shell.timeout_terminated", sessionID, taskID: op.taskID, shellID, rootPid: shell?.pid || null, killed });
        status = "error";
        errorMessage = `Shell command exceeded the runtime timeout (${policyFor().shellTimeoutMs} ms): the engine moved it to the background and the runtime terminated its process tree (${killed.length} processes).`;
        resultText = "";
      }
    }
    const endedAt = nowMs();
    const outputBytes = resultText ? Buffer.byteLength(resultText, "utf8") : 0;
    const outputChars = resultText ? resultText.length : 0;
    let filesChanged = [];
    try {
      const pol = policyFor();
      filesChanged = relToolPaths(pol, fileStates.filter((f) => (f.postHash !== f.preHash) || (!!f.postExists !== !!f.preExists)).map((f) => f.path));
    } catch {}
    const rec = journal.write({
      event: status === "completed" ? "op.completed" : "op.failed",
      opId, tool, sessionID, taskID: op.taskID, callID, argsHash: op.argsHash, fingerprint: op.fingerprint,
      status, durationMs, startedAt: op.startedAt ?? op.ts ?? null, endedAt, fileStates, error: errorMessage ? clip(errorMessage, 1200) : null,
      resultTail: resultText ? clip(resultText.slice(-1200), 1200) : undefined,
      resultHash: resultText ? sha256(resultText) : undefined,
      resultHashAlgorithm: "sha256", outputBytes, outputChars,
      inputBytes: op.inputBytes ?? null, inputChars: op.inputChars ?? null,
      toolClass: op.toolClass || classifyToolName(tool), filesAccessed: Array.isArray(op.filesAccessed) ? op.filesAccessed : [],
      filesChanged, permissionInterruption: false,
    });
    if (rec) {
      op.terminal = rec;
      op.terminalEvent = rec.event;
      if (status === "completed") {
        journal.failureCounts.delete(`${op.taskID}|${tool}|${op.argsHash}`);
      } else {
        const fkey = `${op.taskID}|${tool}|${op.argsHash}`;
        const count = (journal.failureCounts.get(fkey) || 0) + 1;
        journal.failureCounts.set(fkey, count);
        journal.write({ event: "failure.counted", key: fkey, tool, taskID: op.taskID, count, limit: policyFor().maxFailureRepeats });
      }
    } else {
      // The terminal record was not durably written: leave the op un-finalized so recovery
      // reconciles it as in-flight instead of treating it as successfully recorded.
      op.terminal = null;
    }
    writeState();
  }

  // ---- Hook: shell create.before -----------------------------------------------------------
  function onShellBefore(e) {
    try {
      const policy = policyFor();
      const { env, removed } = sanitizedEnv(e.env || {}, policy.stripEnvPatterns);
      e.env = env;
      if (typeof e.timeout !== "number" || e.timeout > policy.shellTimeoutMs || e.timeout <= 0) e.timeout = policy.shellTimeoutMs;
      journal.write({ event: "shell.prepared", command: clip(e.command, 800), cwd: e.cwd, timeoutMs: e.timeout, removedEnvKeys: removed, shell: e.shell });
    } catch (err) {
      journal.write({ event: "runtime.error", where: "shell.before", error: String(err) });
    }
  }

  // ---- Hook: session context (budget gate + context metrics, no prompt mutation) ------------
  async function onContext(e) {
    if (journal.broken) {
      writeState();
      throw new Error(`Athelia runtime journal unavailable (${journal.lastError || "disk write failed"}); refusing model request.`);
    }
    // Usage from the previous step arrives on the event stream, which can lag the next model
    // request by a few milliseconds. Let the previous step's usage settle before gating budget.
    if (e && e.sessionID) {
      const waitUntil = nowMs() + 500;
      while (nowMs() < waitUntil) {
        const open = [...journal.openSteps.values()].some((st) => st.sessionID === e.sessionID);
        if (!open) break;
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
    }
    try {
      const sessionID = e.sessionID;
      const task = currentTask(sessionID) || ensureTask(sessionID, "synthetic");
      if (!task) throw new Error("Athelia runtime journal write failed; refusing model request.");
      const policy = policyFor();
      const budget = policy.budget || {};
      const used = taskUsage(task.taskID);
      const active = [...openReservations.values()].filter((r) => r.taskID === task.taskID);
      const reservedCost = active.reduce((n, r) => n + Number(r.estimatedCostUsd || 0), 0);
      const unresolvedCost = unresolvedCostForTask(task.taskID);
      const committedUsd = used.costUsd + reservedCost + unresolvedCost;
      const requestsCommitted = used.requests + active.length;
      const reserveEst = estimateReserveUsd(task.taskID, policy);
      const sysChars = (e.system || []).reduce((n, p) => n + String(p?.text || "").length, 0);
      const msgChars = (e.messages || []).reduce((n, m) => n + JSON.stringify(m || {}).length, 0);
      journal.write({
        event: "context.assembled", taskID: task.taskID, sessionID, agent: e.agent || null, model: e.model || null,
        msgCount: (e.messages || []).length, sysChars, msgChars, requestIndex: requestsCommitted + 1,
        costUsdSoFar: used.costUsd, reservedUsd: reservedCost, unresolvedUsd: unresolvedCost, committedUsd,
      });
      // Enforced request limit and token limit are hard; maxCostUsd is a spending ceiling
      // enforced against settled cost + pre-dispatch reservations + unresolved charges.
      const budgetView = {
        requests: used.requests, activeReservations: active.length, requestUnits: requestsCommitted,
        settledCostUsd: used.costUsd, reservedUsd: reservedCost, unresolvedUsd: unresolvedCost,
        committedUsd, reservePerRequestUsd: reserveEst, tokensTotal: used.tokensTotal,
      };
      let exceeded = null;
      if (typeof budget.maxRequests === "number" && requestsCommitted >= budget.maxRequests) {
        exceeded = `requests ${requestsCommitted}/${budget.maxRequests} (enforced request limit)`;
      } else if (typeof budget.maxTokens === "number" && used.tokensTotal >= budget.maxTokens) {
        exceeded = `tokens ${used.tokensTotal}/${budget.maxTokens}`;
      } else if (typeof budget.maxCostUsd === "number") {
        if (used.costUsd >= budget.maxCostUsd) exceeded = `cost $${used.costUsd.toFixed(6)}/$${budget.maxCostUsd} (settled)`;
        else if (committedUsd >= budget.maxCostUsd) exceeded = `committed $${committedUsd.toFixed(6)}/$${budget.maxCostUsd} (settled + reserved/unresolved)`;
        else if (committedUsd + reserveEst > budget.maxCostUsd) exceeded = `estimated ceiling $${(committedUsd + reserveEst).toFixed(6)}/$${budget.maxCostUsd} (committed $${committedUsd.toFixed(6)} + reserve $${reserveEst.toFixed(6)})`;
      }
      if (exceeded) {
        journal.write({ event: "budget.exceeded", taskID: task.taskID, sessionID, stage: "model_context", budget, used: budgetView, reason: exceeded });
        markBlocked(sessionID, "budget");
        writeState();
        throw new Error(`Athelia runtime budget exhausted for this task (${exceeded}). The runtime refused the next model request.`);
      }
      // Pre-dispatch reservation (estimated ceiling accounting). A provider retry reuses the
      // open reservation of the model call it retries instead of reserving twice.
      const retryRid = retryReservation.get(sessionID);
      const retryRes = retryRid ? openReservations.get(retryRid) : null;
      if (retryRes) {
        retryReservation.delete(sessionID);
        journal.write({
          event: "budget.reservation_reused_for_retry", reservationId: retryRid, sessionID: retryRes.sessionID,
          taskID: retryRes.taskID, estimatedCostUsd: retryRes.estimatedCostUsd, requestUnits: requestsCommitted + 1,
        });
      } else {
        if (retryRid) retryReservation.delete(sessionID);
        const reservationId = `res_${nowMs().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
        const reservation = { reservationId, sessionID, taskID: task.taskID, requestIndex: requestsCommitted + 1, estimatedCostUsd: reserveEst, createdAt: nowMs(), model: e.model || null };
        const resRec = journal.write({
          event: "budget.reservation_created", ...reservation,
          budget: { maxRequests: budget.maxRequests ?? null, maxCostUsd: budget.maxCostUsd ?? null, maxTokens: budget.maxTokens ?? null },
          committedBeforeUsd: committedUsd, requestUnitsBefore: requestsCommitted,
        });
        if (!resRec) {
          writeState();
          throw new Error(`Athelia runtime journal write failed (${journal.lastError || "unknown error"}); refusing model request.`);
        }
        openReservations.set(reservationId, reservation);
        if (!sessionReservations.has(sessionID)) sessionReservations.set(sessionID, []);
        sessionReservations.get(sessionID).push(reservationId);
      }
      // Best-effort hard output cap within remaining token budget.
      if (typeof budget.maxTokens === "number") {
        const remaining = Math.max(1, budget.maxTokens - used.tokensTotal);
        e.options = e.options || {};
        const current = typeof e.options.maxTokens === "number" ? e.options.maxTokens : null;
        if (current === null || current > remaining) e.options.maxTokens = remaining;
      }
      writeState();
    } catch (err) {
      const msg = String(err);
      if (msg.startsWith("Athelia runtime budget exhausted") || msg.startsWith("Athelia runtime journal")) throw err;
      journal.write({ event: "runtime.error", where: "context", error: msg });
      // Fail closed on budget gate errors when budget is configured or the journal is unavailable.
      const policy = policyFor();
      if (journal.broken || (policy.budget && (policy.budget.maxRequests || policy.budget.maxCostUsd || policy.budget.maxTokens))) {
        throw new Error("Athelia runtime budget evaluation failed: " + msg);
      }
    }
  }

  // ---- Hook: retry policy (P0.4) ------------------------------------------------------------
  function onRetry(e) {
    try {
      const task = currentTask(e.sessionID);
      if (task && (task.finished?.state === "interrupted" || taskFlags(task.taskID).cancelled)) {
        e.decision = { retry: false };
        journal.write({ event: "retry.vetoed", sessionID: e.sessionID, taskID: task.taskID, attempt: e.attempt, reason: "cancelled_by_user" });
        return;
      }
      const policy = policyFor();
      const maxRetries = Number(policy.maxModelRetries ?? 2);
      const err = e.error ? { type: e.error.type || null, message: clip(e.error.message || "", 300), status: e.error.status ?? null } : null;
      const errorInfo = errorSummary(e.error);
      if (e.error && e.error.message) errorInfo.message = String(e.error.message);
      // The hook's `attempt` is the physical attempt under consideration (initial request = 1, so
      // the first retry has attempt 2). maxModelRetries bounds retries after the initial request.
      let decisionOut = null;
      if (e.attempt > maxRetries + 1) {
        e.decision = { retry: false };
        decisionOut = { retry: false, reason: "attempt_limit" };
        journal.write({ event: "retry.vetoed", sessionID: e.sessionID, taskID: task?.taskID || null, attempt: e.attempt, reason: "attempt_limit", error: err, errorClassification: errorInfo.classification });
      } else {
        const openIds = sessionReservations.get(e.sessionID) || [];
        const rid = openIds[openIds.length - 1];
        if (rid && openReservations.has(rid)) retryReservation.set(e.sessionID, rid);
        decisionOut = { retry: true, delay: e.decision && e.decision.delay };
        journal.write({ event: "retry.allowed", sessionID: e.sessionID, taskID: task?.taskID || null, attempt: e.attempt, error: err, errorClassification: errorInfo.classification, decision: e.decision, reservationId: rid || null });
      }
      try {
        const failedAttemptNumber = Math.max(1, (Number(e.attempt) || 2) - 1);
        let matched = null;
        const set = activeAttemptsBySession.get(e.sessionID);
        if (set) {
          for (const id of [...set]) {
            const m = activeInferenceAttempts.get(id);
            if (m && m.attemptNumber === failedAttemptNumber && !m.terminal) { matched = m; break; }
          }
        }
        const pending = { failedAttemptNumber, errorInfo, decision: decisionOut, ts: nowMs(), emitted: false, reason: decisionOut && decisionOut.reason ? decisionOut.reason : "provider_error" };
        if (matched) {
          pending.emitted = true;
          emitRequestFailed(matched, errorInfo, decisionOut, "failed", pending.reason);
          closeActiveAttempt(matched);
        }
        recordPendingFailure(e.sessionID, pending);
      } catch (telemetryErr) {
        journal.write({ event: "runtime.error", where: "telemetry.retry", error: String(telemetryErr) });
      }
    } catch {}
  }

  // ---- Usage ledger ------------------------------------------------------------------------
  function taskUsage(taskID) {
    const usage = { requests: 0, costUsd: 0, freshInput: 0, cachedInput: 0, output: 0, reasoning: 0, cacheRead: 0, cacheWrite: 0, tokensTotal: 0, steps: 0 };
    for (const e of journal.entries) {
      if (e.event === "usage.step_started" && e.taskID === taskID) usage.requests++;
      if (e.event === "usage.step" && e.taskID === taskID) {
        usage.steps++;
        usage.costUsd += Number(e.costUsd || 0);
        usage.freshInput += Number(e.freshInput || 0);
        usage.cachedInput += Number(e.cachedInput || 0);
        usage.output += Number(e.outputTokens || 0);
        usage.reasoning += Number(e.reasoningTokens || 0);
        usage.cacheRead += Number(e.cacheReadTokens || 0);
        usage.cacheWrite += Number(e.cacheWriteTokens || 0);
        usage.tokensTotal += Number(e.totalTokens ?? e.billableTokens ?? 0);
      }
    }
    // requests = physical provider attempts (step.started events, retries included);
    // steps = logical model steps with settled usage; a task is one admitted user prompt.
    usage.physicalAttempts = usage.requests;
    usage.logicalSteps = usage.steps;
    return usage;
  }
  function budgetExceeded(task, policy) {
    if (!task || !policy.budget) return false;
    const b = policy.budget;
    const u = taskUsage(task.taskID);
    if (typeof b.maxRequests === "number" && u.requests > b.maxRequests) return true;
    if (typeof b.maxCostUsd === "number" && u.costUsd >= b.maxCostUsd) return true;
    if (typeof b.maxTokens === "number" && u.tokensTotal >= b.maxTokens) return true;
    return false;
  }
  // ---- Inference telemetry (ATH-ELIA-ECON-01) ----------------------------------------------
  // Additive, content-free request/tool telemetry. Existing runtime events/behaviour are unchanged;
  // every request attempt gets an explicit lifecycle (started / optional first_token / completed or
  // failed). Fields unavailable from the engine are recorded as null (never fabricated), and the
  // economics analyzer attaches explicit availability states + pricing calculations.
  const REQUEST_TELEMETRY_VERSION = "athelia.econ.request.v1";
  const attemptCountsByKey = new Map();          // logical assistantMessageID -> physical attempt count
  const activeInferenceAttempts = new Map();     // physicalAttemptId -> attempt meta
  const activeAttemptIdByKey = new Map();        // logical assistantMessageID -> physicalAttemptId
  const activeAttemptsBySession = new Map();     // sessionID -> Set(physicalAttemptId)
  const pendingFailuresBySession = new Map();    // sessionID -> [{failedAttemptNumber, errorInfo, ts, decision, emitted}]
  function telemetryContext() {
    try {
      const pol = policyFor();
      const t = pol && pol.telemetry && typeof pol.telemetry === "object" ? pol.telemetry : null;
      if (!t) return { available: false };
      return { available: true, raw: t };
    } catch { return { available: false }; }
  }
  function inferProviderInfo(d, ctxMeta) {
    const model = d && d.model && typeof d.model === "object" ? d.model : null;
    const t = ctxMeta && ctxMeta.available ? ctxMeta.raw : {};
    const provider = (t.provider && t.provider.id) || (model && model.providerID) || null;
    const route = (t.provider && t.provider.route) || null;
    const modelId = (model && model.id) || (t.model && t.model.id) || null;
    const modelRevision = (t.model && t.model.revision) || null;
    const reasoningConfig = (t.reasoning && typeof t.reasoning === "object") ? t.reasoning : (model && model.variant ? { variant: model.variant } : null);
    return { model, provider, route, modelId, modelRevision, reasoningConfig,
      harness: t.harness || null, experimentId: t.experimentId || null, experimentVersion: t.experimentVersion || null };
  }
  function classifyInferenceError(err) {
    if (!err) return "unknown";
    if (typeof err === "string") {
      const m = err.toLowerCase();
      if (m.includes("cancel") || m.includes("interrupt") || m.includes("abort")) return "cancelled";
      if (m.includes("timeout")) return "timeout";
      if (m.includes("rate")) return "rate_limit";
      return "provider_error";
    }
    const status = Number(err.status ?? err.statusCode ?? 0) || null;
    const type = String(err.type || err.name || "").toLowerCase();
    const msg = String(err.message || "").toLowerCase();
    if (status === 429 || type.includes("rate") || msg.includes("rate limit")) return "rate_limit";
    if (status === 401 || status === 403 || type.includes("auth") || msg.includes("api key") || msg.includes("unauthorized")) return "auth";
    if (status === 408 || type.includes("timeout") || msg.includes("timeout") || msg.includes("timed out")) return "timeout";
    if (status === 529 || type.includes("overload")) return "overloaded";
    if (status && status >= 500) return "server_error";
    if (status === 400 || status === 422 || type.includes("invalid") || type.includes("bad_request")) return "invalid_request";
    if (type.includes("content") || type.includes("length")) return "content_filter_or_length";
    if (type.includes("network") || type.includes("connection") || msg.includes("econn") || msg.includes("network") || msg.includes("fetch failed")) return "network";
    if (type.includes("abort") || type.includes("cancel") || msg.includes("abort") || msg.includes("cancel")) return "cancelled";
    if (err.errorType) return String(err.errorType);
    return "provider_error";
  }
  function errorSummary(err) {
    if (!err) return { classification: "unknown", type: null, status: null };
    if (typeof err === "string") return { classification: classifyInferenceError(err), type: null, status: null };
    const status = (typeof err.status === "number") ? err.status : (typeof err.statusCode === "number" ? err.statusCode : null);
    return { classification: classifyInferenceError(err), type: err.type ? String(err.type) : (err.name ? String(err.name) : null), status };
  }
  function registerActiveAttempt(meta) {
    activeInferenceAttempts.set(meta.physicalAttemptId, meta);
    activeAttemptIdByKey.set(meta.logicalStepId, meta.physicalAttemptId);
    let set = activeAttemptsBySession.get(meta.sessionID);
    if (!set) { set = new Set(); activeAttemptsBySession.set(meta.sessionID, set); }
    set.add(meta.physicalAttemptId);
  }
  function closeActiveAttempt(meta) {
    if (!meta) return;
    meta.terminal = true;
    activeInferenceAttempts.delete(meta.physicalAttemptId);
    if (activeAttemptIdByKey.get(meta.logicalStepId) === meta.physicalAttemptId) activeAttemptIdByKey.delete(meta.logicalStepId);
    const set = activeAttemptsBySession.get(meta.sessionID);
    if (set) { set.delete(meta.physicalAttemptId); if (!set.size) activeAttemptsBySession.delete(meta.sessionID); }
  }
  function emitRequestFailed(meta, errInfo, retryDecision, status, reason) {
    const endedAt = nowMs();
    const startedAt = meta.startedAt ?? null;
    const totalLatencyMs = startedAt !== null ? Math.max(0, endedAt - startedAt) : null;
    const firstTokenAt = meta.firstTokenAt ?? null;
    const ttftMs = (startedAt !== null && firstTokenAt !== null) ? Math.max(0, firstTokenAt - startedAt) : null;
    journal.write({
      event: "inference.request.failed", requestTelemetryVersion: REQUEST_TELEMETRY_VERSION,
      logicalStepId: meta.logicalStepId || null, physicalAttemptId: meta.physicalAttemptId || null,
      attemptNumber: meta.attemptNumber ?? null, retryCount: meta.retryCount ?? null,
      sessionID: meta.sessionID || null, taskID: meta.taskID || null, agent: meta.agent || null,
      startedAt, receivedAt: meta.receivedAt ?? null, firstTokenAt, endedAt, ttftMs, totalLatencyMs,
      generationMs: null, generationThroughputTokensPerSecond: null,
      requestId: null, status: status || "failed", finish: "error", rawFinish: null,
      errorClassification: errInfo ? errInfo.classification : (status || "unknown"),
      errorType: errInfo ? errInfo.type : null, errorStatus: errInfo ? errInfo.status : null,
      errorMessage: errInfo && errInfo.message ? clip(errInfo.message, 400) : null,
      errorReason: reason ? clip(reason, 300) : null,
      retryDecision: retryDecision || null,
      model: meta.model || null, provider: meta.provider || null, route: meta.route || null,
      modelId: meta.modelId || null, modelRevision: meta.modelRevision || null,
      reasoningConfig: meta.reasoningConfig || null, harness: meta.harness || null,
      experimentId: meta.experimentId || null, experimentVersion: meta.experimentVersion || null,
      telemetryContextAvailable: !!meta.telemetryContextAvailable,
      tokens: null, tokensStatus: "unavailable", costEngineUsd: null,
      source: "runtime.inference.attempt.lifecycle",
    });
  }
  function emitRequestStarted(meta) {
    journal.write({
      event: "inference.request.started", requestTelemetryVersion: REQUEST_TELEMETRY_VERSION,
      logicalStepId: meta.logicalStepId, physicalAttemptId: meta.physicalAttemptId,
      attemptNumber: meta.attemptNumber, retryCount: meta.retryCount,
      sessionID: meta.sessionID, taskID: meta.taskID || null, agent: meta.agent || null,
      startedAt: meta.startedAt, receivedAt: meta.receivedAt,
      requestId: null, status: "in_flight",
      model: meta.model || null, provider: meta.provider || null, route: meta.route || null,
      modelId: meta.modelId || null, modelRevision: meta.modelRevision || null,
      reasoningConfig: meta.reasoningConfig || null, harness: meta.harness || null,
      experimentId: meta.experimentId || null, experimentVersion: meta.experimentVersion || null,
      telemetryContextAvailable: !!meta.telemetryContextAvailable,
      source: "engine.step.started",
    });
  }
  function takePendingFailure(sessionID, failedAttemptNumber) {
    const arr = pendingFailuresBySession.get(sessionID) || [];
    for (const item of arr) {
      if (item.failedAttemptNumber === failedAttemptNumber && !item.emitted) {
        item.emitted = true;
        return item;
      }
    }
    return null;
  }
  function recordPendingFailure(sessionID, item) {
    if (!sessionID) return;
    const arr = pendingFailuresBySession.get(sessionID) || [];
    arr.push(item);
    if (arr.length > 32) arr.splice(0, arr.length - 32);
    pendingFailuresBySession.set(sessionID, arr);
  }
  function finalizeActiveAttemptsForSession(sessionID, errInfo, status, reason) {
    const set = activeAttemptsBySession.get(sessionID);
    if (!set) return;
    for (const id of [...set]) {
      const meta = activeInferenceAttempts.get(id);
      if (!meta) continue;
      emitRequestFailed(meta, errInfo, null, status, reason);
      closeActiveAttempt(meta);
    }
  }

  let activeStepMeta = new Map(); // assistantMessageID -> {model}
  function onStepStarted(d) {
    if (!d?.sessionID) return;
    const task = ensureTask(d.sessionID, "synthetic");
    if (!task) return;
    const key = d.assistantMessageID || `anon_${nowMs()}`;
    activeStepMeta.set(key, { model: d.model || null, agent: d.agent || null });
    const startedAt = d.started || nowMs();
    const receivedAt = nowMs();
    const stepRec = journal.write({
      event: "usage.step_started", assistantMessageID: key, sessionID: d.sessionID, taskID: task.taskID,
      model: d.model || null, agent: d.agent || null, startedAt,
    });
    if (stepRec) journal.openSteps.set(key, stepRec);
    else writeState();
    try {
      const attemptNumber = (attemptCountsByKey.get(key) || 0) + 1;
      attemptCountsByKey.set(key, attemptNumber);
      const physicalAttemptId = `${key}#attempt${attemptNumber}`;
      const ctxMeta = telemetryContext();
      const info = inferProviderInfo(d, ctxMeta);
      const meta = {
        logicalStepId: key, physicalAttemptId, attemptNumber, retryCount: attemptNumber - 1,
        sessionID: d.sessionID, taskID: task.taskID, agent: d.agent || null,
        startedAt, receivedAt, firstTokenAt: null, model: d.model || null,
        provider: info.provider, route: info.route, modelId: info.modelId, modelRevision: info.modelRevision,
        reasoningConfig: info.reasoningConfig, harness: info.harness,
        experimentId: info.experimentId, experimentVersion: info.experimentVersion,
        telemetryContextAvailable: !!ctxMeta.available, terminal: false,
      };
      const pending = takePendingFailure(d.sessionID, attemptNumber);
      if (pending) {
        emitRequestStarted(meta);
        emitRequestFailed(meta, pending.errorInfo, pending.decision, "failed", pending.reason || "provider_error");
        meta.terminal = true;
      } else {
        registerActiveAttempt(meta);
        emitRequestStarted(meta);
      }
    } catch (err) {
      journal.write({ event: "runtime.error", where: "telemetry.step_started", error: String(err) });
    }
  }
  function onStepEnded(d) {
    if (!d?.sessionID) return;
    const key = d.assistantMessageID || "unknown";
    const meta = activeStepMeta.get(key) || {};
    activeStepMeta.delete(key);
    const open = journal.openSteps.get(key) || {};
    const task = journal.tasks.get(open.taskID) || currentTask(d.sessionID);
    // Settle the oldest pre-dispatch reservation for this session against actual usage.
    const q = sessionReservations.get(d.sessionID) || [];
    const rid = q.shift();
    if (rid) {
      if (q.length) sessionReservations.set(d.sessionID, q);
      else sessionReservations.delete(d.sessionID);
      const r = openReservations.get(rid);
      openReservations.delete(rid);
      if (r) {
        const actual = Number(d.cost || 0);
        journal.write({
          event: "budget.reservation_settled", reservationId: rid, sessionID: r.sessionID, taskID: r.taskID,
          estimatedCostUsd: r.estimatedCostUsd, actualCostUsd: actual, varianceUsd: actual - Number(r.estimatedCostUsd || 0),
          overrun: actual > Number(r.estimatedCostUsd || 0), assistantMessageID: key,
        });
      }
    }
    const tokens = d.tokens || {};
    const cache = tokens.cache || {};
    const input = Number(tokens.input || 0);
    const output = Number(tokens.output || 0);
    const reasoning = Number(tokens.reasoning || 0);
    const cacheRead = Number(cache.read || 0);
    const cacheWrite = Number(cache.write || 0);
    // Engine semantics (verified against provider usage + engine cost): tokens.input is fresh
    // (non-cached) input; cache.read is cached input; output excludes reasoning; reasoning is
    // reported separately and billed at the output rate (engine cost reconciles exactly).
    const freshInput = input;
    const billableTokens = input + output + reasoning;
    const totalTokens = input + cacheRead + output + reasoning;
    const model = open.model || meta.model || null;
    journal.write({
      event: "usage.step", assistantMessageID: key, sessionID: d.sessionID, taskID: open.taskID || task?.taskID || null,
      agent: open.agent || meta.agent || null, model, modelRef: model ? `${model.providerID || "?"}/${model.id || "?"}${model.variant ? "#" + model.variant : ""}` : "unknown",
      finish: d.finish || null, rawFinish: d.rawFinish || null,
      costUsd: Number(d.cost || 0), inputTokens: input, freshInput, cachedInput: cacheRead, outputTokens: output,
      reasoningTokens: reasoning, cacheReadTokens: cacheRead, cacheWriteTokens: cacheWrite, billableTokens, totalTokens,
      rawTokens: tokens, charged: true, source: "engine.step.ended",
    });
    journal.openSteps.delete(key);
    const usage = task ? taskUsage(task.taskID) : null;
    if (usage && task) journal.write({ event: "task.usage", taskID: task.taskID, sessionID: d.sessionID, usage });
    try {
      const endedAt = nowMs();
      const attemptId = activeAttemptIdByKey.get(key);
      let meta = attemptId ? activeInferenceAttempts.get(attemptId) : null;
      if (!meta) {
        const attemptNumber = attemptCountsByKey.get(key) || 1;
        meta = {
          logicalStepId: key, physicalAttemptId: `${key}#attempt${attemptNumber}`, attemptNumber,
          retryCount: attemptNumber - 1, sessionID: d.sessionID, taskID: open.taskID || task?.taskID || null,
          agent: open.agent || meta?.agent || null, startedAt: open.startedAt ?? null, receivedAt: null,
          firstTokenAt: null, model: open.model || meta?.model || null, provider: (model && model.providerID) || null,
          route: null, modelId: (model && model.id) || null, modelRevision: null,
          reasoningConfig: (model && model.variant) ? { variant: model.variant } : null,
          harness: null, experimentId: null, experimentVersion: null, telemetryContextAvailable: false,
          terminal: false,
        };
      }
      const startedAt = Number.isFinite(Number(meta.startedAt)) ? Number(meta.startedAt) : null;
      const firstTokenAt = Number.isFinite(Number(meta.firstTokenAt)) ? Number(meta.firstTokenAt) : null;
      const ttftMs = (startedAt !== null && firstTokenAt !== null) ? Math.max(0, firstTokenAt - startedAt) : null;
      const totalLatencyMs = startedAt !== null ? Math.max(0, endedAt - startedAt) : null;
      const generationMs = firstTokenAt !== null ? Math.max(0, endedAt - firstTokenAt) : null;
      const generatedTokens = output + reasoning;
      const throughput = (generationMs !== null && generationMs > 0) ? (generatedTokens / (generationMs / 1000)) : null;
      journal.write({
        event: "inference.request.completed", requestTelemetryVersion: REQUEST_TELEMETRY_VERSION,
        logicalStepId: key, physicalAttemptId: meta.physicalAttemptId, attemptNumber: meta.attemptNumber,
        retryCount: meta.retryCount, sessionID: d.sessionID, taskID: meta.taskID || task?.taskID || null,
        agent: meta.agent || open.agent || null, startedAt, receivedAt: meta.receivedAt ?? null,
        firstTokenAt, endedAt, ttftMs, totalLatencyMs, generationMs,
        generationThroughputTokensPerSecond: throughput,
        throughputBasis: "(outputTokens + reasoningTokens) / generationSeconds [firstToken..ended]",
        requestId: (d.requestId ?? d.requestID ?? null), status: "completed",
        finish: d.finish || null, rawFinish: d.rawFinish || null, errorClassification: null,
        model: meta.model || model || null, provider: meta.provider || (model && model.providerID) || null,
        route: meta.route || null, modelId: meta.modelId || (model && model.id) || null,
        modelRevision: meta.modelRevision || null, reasoningConfig: meta.reasoningConfig || null,
        harness: meta.harness || null, experimentId: meta.experimentId || null,
        experimentVersion: meta.experimentVersion || null,
        telemetryContextAvailable: !!meta.telemetryContextAvailable,
        tokens: {
          raw: tokens,
          freshInputTokens: freshInput, cachedInputTokens: cacheRead, cacheWriteTokens: cacheWrite,
          outputTokens: output, reasoningTokens: reasoning, billableTokens, totalTokens,
        },
        costEngineUsd: (typeof d.cost === "number" && Number.isFinite(d.cost)) ? d.cost : null,
        source: "engine.step.ended",
      });
      closeActiveAttempt(meta);
    } catch (err) {
      journal.write({ event: "runtime.error", where: "telemetry.step_ended", error: String(err) });
    }
    writeState();
  }

  // ---- Event stream handler ----------------------------------------------------------------
  function onEvent(ev) {
    const type = ev?.type || "";
    const d = ev?.data || {};
    try {
      if (type === "permission.asked") {
        journal.write({ event: "approval.asked", requestID: d.id, sessionID: d.sessionID, action: d.action, resources: d.resources || [], save: d.save || [], source: d.source || null, metadata: clip(d.metadata || null, 800) });
        if (d.id) journal.pendingApprovals.set(d.id, { requestID: d.id, sessionID: d.sessionID, action: d.action, resources: d.resources || [], source: d.source || null });
      } else if (type === "permission.replied") {
        const p = journal.pendingApprovals.get(d.requestID || d.id);
        journal.write({ event: "approval.replied", requestID: d.requestID || d.id, sessionID: d.sessionID, reply: d.reply, action: p?.action || null, resources: p?.resources || null, decision: d.decision || d.reply });
        let grant = null;
        if ((d.reply === "always" || d.decision === "always") && p) {
          const pol = policyFor();
          grant = addRuntimeGrant(p.action, p.resources || [], "user-always", pol.canonical, pol.policyIdentity);
          if (grant) {
            journal.write({ event: "grant.created", grantId: grant.id, workspace: grant.workspace, policyIdentity: grant.policyIdentity, action: grant.action, resources: grant.resources, sessionID: d.sessionID, requestID: d.requestID || d.id, bound: "workspace+policy+action+exact-resources" });
          } else {
            journal.write({ event: "runtime.error", where: "grant.created", error: "workspace binding missing" });
          }
        }
        if (d.requestID) journal.pendingApprovals.delete(d.requestID);
      } else if (type === "session.execution.started") {
        ensureTask(d.sessionID, "synthetic");
      } else if (type === "session.execution.succeeded") {
        finishTask(d.sessionID, "succeeded");
      } else if (type === "session.execution.failed" || type === "session.execution.errored" || type === "session.execution.error") {
        try {
          const einfo = errorSummary(d.error || { message: d.reason || "execution_failed" });
          finalizeActiveAttemptsForSession(d.sessionID, einfo, "failed", d.reason || "execution_failed");
        } catch {}
        finishTask(d.sessionID, "failed", d.reason || d.error?.message || "execution_failed");
      } else if (type === "session.execution.interrupted" || type === "session.execution.cancelled" || type === "session.execution.aborted") {
        try { finalizeActiveAttemptsForSession(d.sessionID, { classification: "cancelled", type: null, status: null }, "cancelled", d.reason || "interrupted"); } catch {}
        handleCancellation(d.sessionID, d.reason || "interrupted");
      } else if (type === "session.step.started") {
        onStepStarted(d);
      } else if (type === "session.step.first-token") {
        try {
          const key = d.assistantMessageID || "";
          const attemptId = activeAttemptIdByKey.get(key);
          const meta = attemptId ? activeInferenceAttempts.get(attemptId) : null;
          if (meta && meta.firstTokenAt === null) {
            const now = nowMs();
            meta.firstTokenAt = now;
            const startedAt = Number.isFinite(Number(meta.startedAt)) ? Number(meta.startedAt) : null;
            const ttftMs = startedAt !== null ? Math.max(0, now - startedAt) : null;
            journal.write({
              event: "inference.request.first_token", requestTelemetryVersion: REQUEST_TELEMETRY_VERSION,
              logicalStepId: key, physicalAttemptId: meta.physicalAttemptId, attemptNumber: meta.attemptNumber,
              retryCount: meta.retryCount, sessionID: d.sessionID || meta.sessionID, taskID: meta.taskID || null,
              startedAt, firstTokenAt: now, ttftMs, source: "engine.step.first-token",
            });
          }
        } catch (err) {
          journal.write({ event: "runtime.error", where: "telemetry.first_token", error: String(err) });
        }
      } else if (type === "session.step.ended") {
        onStepEnded(d);
      } else if (type === "shell.created") {
        const info = d.info || {};
        const sessionID = info.metadata?.sessionID || null;
        const entry = { shellID: info.id, pid: info.pid, sessionID, callID: info.metadata?.callID || null, command: info.command || "", startedAt: info.time?.started || nowMs() };
        if (info.id) activeShells.set(info.id, entry);
        journal.write({ event: "shell.created", shellID: info.id, pid: info.pid, sessionID, callID: entry.callID, command: clip(entry.command, 600), cwd: info.cwd || null });
        watcher.start();
      } else if (type === "shell.exited") {
        const shell = activeShells.get(d.id);
        journal.write({ event: "shell.exited", shellID: d.id, exit: d.exit ?? null, status: d.status || null, sessionID: shell?.sessionID || null, pid: shell?.pid || null });
        if (shell) activeShells.delete(d.id);
      } else if (type.startsWith("task.")) {
        // engine task events are not used; ignore
      }
    } catch (err) {
      journal.write({ event: "runtime.error", where: "event:" + type, error: String(err) });
    }
  }

  // ---- Cancellation (P0.4) -----------------------------------------------------------------
  function cancelVerificationsForSession(sessionID, reason) {
    for (const entry of [...activeVerifications.values()]) {
      if (entry.sessionID !== sessionID) continue;
      taskFlags(entry.taskID).cancelled = true;
      journal.write({ event: "verification.cancel_requested", taskID: entry.taskID, sessionID, reason });
      cancelVerification(entry, reason);
    }
  }
  function handleCancellation(sessionID, reason) {
    const task = currentTask(sessionID);
    if (task) taskFlags(task?.taskID).cancelled = true;
    journal.write({ event: "cancel.observed", sessionID, taskID: task?.taskID || null, reason });
    // Cancel an in-flight independent verification for this session (kills its process tree).
    cancelVerificationsForSession(sessionID, "cancelled_" + reason);
    // Open pre-dispatch budget reservations become unresolved charges pending reconciliation.
    releaseReservationsUnresolved(sessionID, "cancelled_" + reason);
    // Terminate owned shell subprocess trees (Windows: kill descendants recorded in the process table;
    // the engine's own shell kill has already been observed to orphan grandchildren).
    const killed = [];
    for (const shell of [...activeShells.values()]) {
      if (shell.sessionID && shell.sessionID !== sessionID) continue;
      const pids = watcher.killTree(shell.pid);
      for (const pid of pids) killed.push({ pid, shellID: shell.shellID, rootPid: shell.pid });
      activeShells.delete(shell.shellID);
    }
    if (killed.length) journal.write({ event: "cancel.tree_killed", sessionID, reason, killed, note: "Owned shell subprocess tree terminated by runtime after cancellation." });
    try { finalizeActiveAttemptsForSession(sessionID, { classification: "cancelled", type: null, status: null }, "cancelled", reason); } catch {}
    // Any model step still open at cancellation is an ambiguous provider charge.
    for (const st of [...journal.openSteps.values()]) {
      if (st.sessionID !== sessionID) continue;
      journal.write({ event: "usage.ambiguous", assistantMessageID: st.assistantMessageID, sessionID, taskID: st.taskID, model: st.model || null, reason: "cancelled_" + reason, reconciliation: "pending" });
      journal.openSteps.delete(st.assistantMessageID);
    }
    finishTask(sessionID, "interrupted", reason);
  }

  // ---- Startup -----------------------------------------------------------------------------
  const hooksReady = (async () => {
    const recovery = await recover();
    console.log(`[athelia-runtime] ready v${VERSION} dir=${runtimeDir} trusted=${recovery.policy.trusted} readOnly=${recovery.policy.readOnly} recovered=${recovery.inFlightOps.length} pendingApprovals=${recovery.pendingApprovals.length}`);
    await ctx.session.hook("prompt", (e) => { try { onPrompt(e); } catch (err) { journal.write({ event: "runtime.error", where: "prompt", error: String(err) }); } });
    await ctx.session.hook("context", (e) => onContext(e));
    await ctx.session.hook("retry", (e) => onRetry(e));
    await ctx.permission.hook("evaluate", async (e) => onPermissionEvaluate(e));
    await ctx.tool.hook("execute.before", async (e) => onToolBefore(e));
    await ctx.tool.hook("execute.after", (e) => onToolAfter(e));
    await ctx.shell.hook("create.before", (e) => onShellBefore(e));
    const ac = new AbortController();
    (async () => {
      try {
        for await (const ev of ctx.event.subscribe({ signal: ac.signal })) onEvent(ev);
      } catch (err) {
        journal.write({ event: "runtime.error", where: "events_loop", error: String(err) });
      }
    })();
    // Runtime control channel: write a taskID / sessionID (or "*") to `cancel-verification` in
    // the runtime dir to cancel an in-flight independent verification. The verifier process
    // tree is killed and the task becomes interrupted (never verified).
    try { if (fs.existsSync(CANCEL_VERIFY)) fs.unlinkSync(CANCEL_VERIFY); } catch {}
    const cancelTimer = setInterval(() => {
      if (!activeVerifications.size) return;
      let text = "";
      try {
        if (!fs.existsSync(CANCEL_VERIFY)) return;
        text = fs.readFileSync(CANCEL_VERIFY, "utf8").trim();
        try { fs.unlinkSync(CANCEL_VERIFY); } catch {}
      } catch { return; }
      if (!text) return;
      const tokens = text.split(/\s+/);
      for (const entry of [...activeVerifications.values()]) {
        if (text === "*" || tokens.includes(entry.taskID) || tokens.includes(entry.sessionID)) {
          taskFlags(entry.taskID).cancelled = true;
          journal.write({ event: "verification.cancel_requested", taskID: entry.taskID, sessionID: entry.sessionID, reason: "cancel_control_file" });
          cancelVerification(entry, "user_cancel");
        }
      }
    }, 150);
    cancelTimer.unref?.();
    return () => { try { ac.abort(); } catch {} clearInterval(cancelTimer); watcher.stop(); };
  })();

  return { hooksReady, journal, watcher };
}

export default {
  id: "athelia.runtime",
  async setup(ctx) {
    const rt = createRuntime(ctx);
    await rt.hooksReady;
    return () => { try { rt.watcher.stop(); } catch {} };
  },
};
