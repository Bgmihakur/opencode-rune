// Component-level and adversarial self-tests for ATH-ELIA-IEF-02 execution intelligence.
// Run: node runtime/athelia/lab/ief/ief02_selftest.mjs [path-to-athelia-ief.js] --json
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const args = process.argv.slice(2);
const pluginArg = args.find((a) => !a.startsWith("--"));
const jsonOut = args.includes("--json");
const here = path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1"));
const pluginPath = pluginArg ? path.resolve(pluginArg) : path.join(here, "athelia-ief.js");
const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "athelia-ief02-selftest-"));
const results = [];

async function test(name, fn) {
  const t0 = process.hrtime.bigint();
  try {
    await fn();
    results.push({ name, passed: true, durationMs: Math.round(Number(process.hrtime.bigint() - t0) / 1e4) / 100 });
  } catch (e) {
    results.push({ name, passed: false, error: e && e.stack ? e.stack : String(e), durationMs: Math.round(Number(process.hrtime.bigint() - t0) / 1e4) / 100 });
  }
}
function assert(cond, msg) { if (!cond) throw new Error(msg || "assertion failed"); }
function eq(a, b, msg) { if (a !== b) throw new Error(`${msg || "eq"}: expected ${JSON.stringify(b)}, got ${JSON.stringify(a)}`); }
function includes(s, needle, msg) { if (!String(s).includes(needle)) throw new Error(`${msg || "includes"}: missing ${JSON.stringify(needle)} in ${JSON.stringify(String(s).slice(0, 500))}`); }
function notIncludes(s, needle, msg) { if (String(s).includes(needle)) throw new Error(`${msg || "notIncludes"}: unexpected ${JSON.stringify(needle)}`); }
let importSeq = 0;

async function loadWithConfig(components, opts = {}) {
  const dir = fs.mkdtempSync(path.join(tmpRoot, "case-"));
  const cfgPath = path.join(dir, "ief-config.json");
  const logPath = path.join(dir, "ief.jsonl");
  const modPath = path.join(dir, `plugin-${++importSeq}.mjs`);
  fs.copyFileSync(pluginPath, modPath);
  fs.writeFileSync(cfgPath, JSON.stringify({ version: "1", components }), "utf8");
  const prevCfg = process.env.ATHELIA_LAB_IEF_CONFIG;
  const prevLog = process.env.ATHELIA_LAB_IEF_TELEMETRY;
  const prevEv = process.env.ATHELIA_LAB_IEF_EVIDENCE_DIR;
  const prevBudget = process.env.ATHELIA_LAB_IEF_BUDGET_REQUESTS;
  process.env.ATHELIA_LAB_IEF_CONFIG = cfgPath;
  process.env.ATHELIA_LAB_IEF_TELEMETRY = logPath;
  process.env.ATHELIA_LAB_IEF_EVIDENCE_DIR = path.join(dir, "evidence");
  if (opts.budgetRequests) process.env.ATHELIA_LAB_IEF_BUDGET_REQUESTS = String(opts.budgetRequests);
  const mod = await import(pathToFileURL(modPath).href);
  if (prevCfg === undefined) delete process.env.ATHELIA_LAB_IEF_CONFIG; else process.env.ATHELIA_LAB_IEF_CONFIG = prevCfg;
  if (prevLog === undefined) delete process.env.ATHELIA_LAB_IEF_TELEMETRY; else process.env.ATHELIA_LAB_IEF_TELEMETRY = prevLog;
  if (prevEv === undefined) delete process.env.ATHELIA_LAB_IEF_EVIDENCE_DIR; else process.env.ATHELIA_LAB_IEF_EVIDENCE_DIR = prevEv;
  if (prevBudget === undefined) delete process.env.ATHELIA_LAB_IEF_BUDGET_REQUESTS; else process.env.ATHELIA_LAB_IEF_BUDGET_REQUESTS = prevBudget;
  const hooks = { session: {}, tool: {} };
  const ctx = {
    app: { version: "selftest" },
    tool: {
      transform: async (fn) => { (hooks.tool.transforms = hooks.tool.transforms || []).push(fn); },
      hook: async (name, fn) => { (hooks.tool[name] = hooks.tool[name] || []).push(fn); },
    },
    session: { hook: async (name, fn) => { (hooks.session[name] = hooks.session[name] || []).push(fn); } },
    permission: { hook: async () => {} },
    shell: { hook: async () => {} },
    event: { subscribe: () => ({ async *[Symbol.asyncIterator]() {} }) },
  };
  await mod.default.setup(ctx);
  const events = () => fs.existsSync(logPath) ? fs.readFileSync(logPath, "utf8").split(/\r?\n/).filter(Boolean).map((l) => JSON.parse(l)) : [];
  async function ctxHook(event) {
    for (const fn of hooks.session.context || []) await fn(event);
  }
  async function beforeHook(event) {
    for (const fn of hooks.tool["execute.before"] || []) await fn(event);
  }
  async function afterHook(event) {
    for (const fn of hooks.tool["execute.after"] || []) await fn(event);
  }
  return { mod, hooks, events, ctxHook, beforeHook, afterHook, dir };
}

function mkContextEvent(sessionID, text, extra = {}) {
  return {
    sessionID, system: [{ type: "text", text: "BASE SYSTEM" }],
    tools: { read: { description: "read" }, edit: { description: "edit" } },
    messages: [{ role: "user", content: [{ type: "text", text: text || "Fix pricing.py and verify tests" }] }],
    options: {},
    ...extra,
  };
}
function toolResult(text, metadata = {}) {
  return { content: [{ type: "text", text }], metadata };
}
function readEvent(sessionID, callID, filePath, text) {
  return { sessionID, tool: "read", id: callID, input: { path: filePath }, status: "completed", result: toolResult(text) };
}

function withWorkspace(prefix) {
  const ws = fs.mkdtempSync(path.join(tmpRoot, prefix));
  const old = process.cwd();
  process.chdir(ws);
  return { ws, restore: () => process.chdir(old) };
}

async function main() {
  // 1. Task manager phases and observed state
  await test('task_manager phases and observed state', async () => {
    const w = withWorkspace("taskmgr-");
    try {
      const p = await loadWithConfig([{ id: "execution_task_manager", params: {} }]);
      let ev = mkContextEvent("s1", "Fix bug");
      await p.ctxHook(ev);
      assert(ev.system.some((x) => String(x.text || "").includes("phase=discovery")), "initial task state injected");
      const edit = { sessionID: "s1", tool: "edit", id: "e1", input: { path: "a.py", oldString: "1", newString: "2" }, status: "completed", result: toolResult("edited") };
      await p.afterHook(edit);
      await p.ctxHook(ev = mkContextEvent("s1", "Fix bug"));
      assert(ev.system.some((x) => String(x.text || "").includes("phase=implementation")), "phase implementation after edit");
      const ver = { sessionID: "s1", tool: "shell", id: "v1", input: { command: "python -m unittest discover -s tests -v" }, status: "completed", result: toolResult("Ran 1 test\nOK", { exit: 0 }) };
      await p.afterHook(ver);
      await p.ctxHook(ev = mkContextEvent("s1", "Fix bug"));
      assert(ev.system.some((x) => String(x.text || "").includes("phase=verified_pending_final")), "phase verified_pending_final after exit 0");
      const evs = p.events();
      assert(evs.some((e) => e.event === "execution_task_manager.phase_changed"), "phase changed telemetry");
      assert(evs.some((e) => e.event === "verification_guard.verification_observed" && e.exitCode === 0), "verification observed telemetry");
    } finally { w.restore(); }
  });

  // 2. Loop prevention only suppresses verified-unchanged read content; never changed files or mutations
  await test('loop prevention suppression safety', async () => {
    const w = withWorkspace("loop-");
    try {
      fs.writeFileSync(path.join(w.ws, "a.txt"), "A".repeat(600), "utf8");
      const p = await loadWithConfig([{ id: "execution_loop_prevention", params: { min_chars: 80 } }]);
      const r1 = readEvent("s2", "c1", "a.txt", "A".repeat(600));
      await p.afterHook(r1);
      eq(r1.result.content[0].text.length, 600, "first read unchanged");
      const r2 = readEvent("s2", "c2", "a.txt", "A".repeat(600));
      await p.afterHook(r2);
      includes(r2.result.content[0].text, "execution_loop_prevention suppressed", "second unchanged read suppressed");
      includes(r2.result.content[0].text, "earlier_call=c1", "marker points earlier call");
      // Change file externally -> must not suppress
      fs.writeFileSync(path.join(w.ws, "a.txt"), "B".repeat(600), "utf8");
      const r3 = readEvent("s2", "c3", "a.txt", "B".repeat(600));
      await p.afterHook(r3);
      eq(r3.result.content[0].text, "B".repeat(600), "changed file content never suppressed");
      // Repeated edit/side-effecting call never suppressed
      const edit = { sessionID: "s2", tool: "edit", id: "e1", input: { path: "a.txt", oldString: "B", newString: "C" }, status: "completed", result: toolResult("edited") };
      await p.afterHook(edit);
      assert(!edit.result.content[0].text.includes("loop_prevention"), "edit not suppressed");
      assert(p.events().some((e) => e.event === "loop_prevention.redundant_result_suppressed"), "suppression logged");
    } finally { w.restore(); }
  });

  // 3. Verification guard only trusts observed exit codes and marks stale after changes
  await test('verification guard observed exit codes', async () => {
    const w = withWorkspace("verguard-");
    try {
      const p = await loadWithConfig([{ id: "execution_verification_guard", params: {} }]);
      const edit = { sessionID: "s3", tool: "edit", id: "e1", input: { path: "a.py", oldString: "1", newString: "2" }, status: "completed", result: toolResult("edited") };
      await p.afterHook(edit);
      let ev = mkContextEvent("s3", "Fix bug");
      await p.ctxHook(ev);
      let sys = ev.system.map((x) => String(x.text || "")).join("\n");
      includes(sys, "execution_verification_guard", "guard reminder after change");
      includes(sys, "state=not_run", "no verification yet");
      notIncludes(sys, "verification=passed", "no fabricated passed state");
      const fail = { sessionID: "s3", tool: "shell", id: "v1", input: { command: "python -m unittest" }, status: "completed", result: toolResult("FAILED", { exit: 1 }) };
      await p.afterHook(fail);
      ev = mkContextEvent("s3", "Fix bug");
      await p.ctxHook(ev);
      sys = ev.system.map((x) => String(x.text || "")).join("\n");
      includes(sys, "state=failed", "failed verification observed");
      const pass = { sessionID: "s3", tool: "shell", id: "v2", input: { command: "python -m unittest" }, status: "completed", result: toolResult("OK", { exit: 0 }) };
      await p.afterHook(pass);
      ev = mkContextEvent("s3", "Fix bug");
      await p.ctxHook(ev);
      sys = ev.system.map((x) => String(x.text || "")).join("\n");
      notIncludes(sys, "execution_verification_guard", "no reminder after fresh pass");
      // New change invalidates stale verification
      await p.afterHook({ ...edit, id: "e2" });
      ev = mkContextEvent("s3", "Fix bug");
      await p.ctxHook(ev);
      sys = ev.system.map((x) => String(x.text || "")).join("\n");
      includes(sys, "state=stale_after_changes", "verification stale after later change");
      assert(p.events().some((e) => e.event === "verification_guard.verification_observed" && e.exitCode === 1 && e.passed === false), "fail observed");
      assert(p.events().some((e) => e.event === "verification_guard.verification_observed" && e.exitCode === 0 && e.passed === true), "pass observed");
    } finally { w.restore(); }
  });

  // 4. Failure recovery guidance classifies observed failures and injects once
  await test('failure recovery guidance', async () => {
    const w = withWorkspace("failrec-");
    try {
      const p = await loadWithConfig([{ id: "execution_failure_recovery", params: { max_guidance_chars: 400 } }]);
      const f1 = { sessionID: "s4", tool: "edit", id: "e1", input: { path: "a.py", oldString: "MISSING", newString: "x" }, status: "error", error: { message: "oldString not found in file" }, result: toolResult("") };
      await p.afterHook(f1);
      let ev = mkContextEvent("s4", "Fix bug");
      await p.ctxHook(ev);
      let sys = ev.system.map((x) => String(x.text || "")).join("\n");
      includes(sys, "failure_class=missing_anchor", "failure class");
      includes(sys, "Re-read the current file", "specific recovery guidance");
      ev = mkContextEvent("s4", "Fix bug");
      await p.ctxHook(ev);
      sys = ev.system.map((x) => String(x.text || "")).join("\n");
      notIncludes(sys, "execution_failure_recovery", "guidance injected once");
      await p.afterHook({ ...f1, id: "e2" });
      assert(p.events().some((e) => e.event === "loop_prevention.repeated_failure_detected") === false, "loop prevention component not enabled");
      const p2 = await loadWithConfig([{ id: "execution_failure_recovery", params: {} }, { id: "execution_loop_prevention", params: { min_chars: 20 } }]);
      await p2.afterHook({ ...f1, sessionID: "s4b", id: "e1" });
      await p2.afterHook({ ...f1, sessionID: "s4b", id: "e2" });
      assert(p2.events().some((e) => e.event === "loop_prevention.repeated_failure_detected" && e.sameCallAttempts === 2), "repeated failure detected without replay/suppression");
    } finally { w.restore(); }
  });

  // 5. Effort allocation respects explicit effort and adapts on observed failure
  await test('effort allocation respects explicit effort', async () => {
    const p = await loadWithConfig([{ id: "execution_effort_allocation", params: {} }]);
    const explicit = mkContextEvent("s5", "Fix bug", { options: { reasoningEffort: "high" } });
    for (const fn of p.hooks.session.context) await fn(explicit);
    eq(explicit.options.reasoningEffort, "high", "explicit effort not overridden");
    assert(p.events().some((e) => e.event === "execution_effort_allocation.skipped" && e.reason === "explicit_effort_respected"), "explicit skip logged");
    const auto = mkContextEvent("s5", "Fix bug");
    await p.ctxHook(auto);
    eq(auto.options.reasoningEffort, "low", "initial effort low");
    await p.afterHook({ sessionID: "s5", tool: "edit", id: "e1", input: { path: "a.py", oldString: "x", newString: "y" }, status: "error", error: { message: "oldString not found" }, result: toolResult("") });
    const afterFail = mkContextEvent("s5", "Fix bug");
    await p.ctxHook(afterFail);
    eq(afterFail.options.reasoningEffort, "high", "failure escalates effort");
    const pLock = await loadWithConfig([{ id: "execution_effort_allocation", params: { lock_effort: true } }]);
    const locked = mkContextEvent("s5b", "Fix bug");
    await pLock.ctxHook(locked);
    assert(!locked.options.reasoningEffort, "locked effort leaves options unchanged");
  });

  // 6. Adaptive controller: zero-intervention baseline + evidence-gated activation + decisions logged
  await test('adaptive controller zero-intervention and evidence-gated activation', async () => {
    const w = withWorkspace("controller-");
    try {
      const targets = [
        { id: "adaptive_optimization_controller", params: { mode: "zero_intervention" } },
        { id: "structured_task_memory", params: {} },
        { id: "execution_task_manager", params: {} },
        { id: "execution_verification_guard", params: {} },
      ];
      const pz = await loadWithConfig(targets);
      const edit = { sessionID: "s6z", tool: "edit", id: "e1", input: { path: "a.py", oldString: "1", newString: "2" }, status: "completed", result: toolResult("edited") };
      await pz.afterHook(edit);
      const big = "X".repeat(60000);
      const evz = mkContextEvent("s6z", "Fix bug and verify", { messages: [
        { role: "user", content: [{ type: "text", text: "Fix bug" }] },
        { role: "assistant", content: [{ type: "tool-call", id: "c1", name: "read", input: { path: "a.py" } }] },
        { role: "tool", content: [{ type: "tool-result", id: "c1", name: "read", result: { type: "text", value: big } }] },
      ] });
      await pz.ctxHook(evz);
      const sysZ = evz.system.map((x) => String(x.text || "")).join("\n");
      assert(!sysZ.includes("<athelia_ief_task_memory"), "zero intervention: no task memory injection");
      assert(!sysZ.includes("[ief: execution_state"), "zero intervention: no execution state injection");
      assert(!sysZ.includes("execution_verification_guard"), "zero intervention: no verification guard injection");
      const decZ = pz.events().find((e) => e.event === "adaptive_controller.decision" && e.scope === "context");
      assert(decZ && decZ.mode === "zero_intervention", "zero intervention decision logged");
      assert(Object.values(decZ.decisions).every((d) => d.allowed === false && d.reason === "zero_intervention_baseline"), "all targets denied in zero baseline");

      const pa = await loadWithConfig([
        { id: "adaptive_optimization_controller", params: { mode: "adaptive", min_context_tokens_for_memory: 8000, min_expected_reduction_chars: 400, min_remaining_budget_fraction: 0.05 } },
        { id: "structured_task_memory", params: {} },
        { id: "tool_output_reduction", params: { max_chars: 1200, evidence: true } },
        { id: "context_deduplication", params: {} },
        { id: "execution_task_manager", params: {} },
        { id: "execution_verification_guard", params: {} },
        { id: "execution_loop_prevention", params: { min_chars: 80 } },
      ], { budgetRequests: 12 });
      const largeMsg = "Y".repeat(40000);
      const eva = mkContextEvent("s6a", "Fix complex bug and verify", { messages: [
        { role: "user", content: [{ type: "text", text: "Fix complex bug and verify" }] },
        { role: "assistant", content: [{ type: "tool-call", id: "c1", name: "read", input: { path: "a.py" } }] },
        { role: "tool", content: [{ type: "tool-result", id: "c1", name: "read", result: { type: "text", value: largeMsg } }] },
        { role: "assistant", content: [{ type: "tool-call", id: "c2", name: "read", input: { path: "b.py" } }] },
        { role: "tool", content: [{ type: "tool-result", id: "c2", name: "read", result: { type: "text", value: largeMsg } }] },
      ] });
      await pa.ctxHook(eva);
      const decA = pa.events().filter((e) => e.event === "adaptive_controller.decision" && e.scope === "context").pop();
      assert(decA && decA.mode === "adaptive", "adaptive decision logged");
      assert(decA.decisions.structured_task_memory.allowed === true, "memory enabled on large complex context");
      assert(decA.decisions.context_deduplication.allowed === true, "dedup enabled on duplicate content");
      const sysA = eva.system.map((x) => String(x.text || "")).join("\n");
      // IEF-01.1 local-first memory: state is maintained locally and never injected into system prompt.
      assert(!sysA.includes("<athelia_ief_task_memory"), "local-first memory must not be injected into system prompt");
      includes(sysA, "[ief: execution_state", "task manager injected when allowed");
      const tmSnap = pa.events().filter((e) => e.event === "task_memory.snapshot").pop();
      assert(tmSnap && tmSnap.transmitted === false && tmSnap.local_only === true && tmSnap.injected === false, "local-only memory snapshot recorded without transmission");
      // Small simple context must not inject task memory (addresses 7.3% overhead)
      const pa2 = await loadWithConfig([
        { id: "adaptive_optimization_controller", params: { mode: "adaptive", min_context_tokens_for_memory: 8000 } },
        { id: "structured_task_memory", params: {} },
      ], { budgetRequests: 12 });
      const evs = mkContextEvent("s6s", "Simple task");
      await pa2.ctxHook(evs);
      const sysS = evs.system.map((x) => String(x.text || "")).join("\n");
      assert(!sysS.includes("<athelia_ief_task_memory"), "small/simple context disables memory overhead");
      const decS = pa2.events().find((e) => e.event === "adaptive_controller.decision" && e.scope === "context");
      assert(decS && decS.decisions.structured_task_memory.allowed === false, "denied decision recorded for small context");
      // Zero-intervention vs adaptive expected savings recorded
      assert(typeof decA.summary.total_expected_saved_tokens_estimate === "number", "expected savings recorded");
    } finally { w.restore(); }
  });

  // 7. Zero-intervention controller on a small simple task: no controlled intervention anywhere
  await test("adaptive controller zero-intervention on small simple task", async () => {
    const w = withWorkspace("controller-small-");
    try {
      const p = await loadWithConfig([
        { id: "adaptive_optimization_controller", params: { mode: "zero_intervention" } },
        { id: "structured_task_memory", params: {} },
        { id: "tool_output_reduction", params: { max_chars: 400, evidence: true, retrieval_tool: true } },
        { id: "revision_file_cache", params: {} },
        { id: "context_deduplication", params: {} },
        { id: "execution_task_manager", params: {} },
        { id: "execution_loop_prevention", params: { min_chars: 80 } },
        { id: "execution_verification_guard", params: {} },
        { id: "execution_failure_recovery", params: {} },
        { id: "execution_effort_allocation", params: {} },
      ]);
      fs.writeFileSync(path.join(w.ws, "small.txt"), "S".repeat(5000), "utf8");
      const r1 = readEvent("s7", "c1", "small.txt", "S".repeat(5000));
      await p.afterHook(r1);
      eq(r1.result.content[0].text.length, 5000, "zero baseline leaves raw tool output untouched");
      const r2 = readEvent("s7", "c2", "small.txt", "S".repeat(5000));
      await p.afterHook(r2);
      eq(r2.result.content[0].text.length, 5000, "zero baseline does not suppress repeated reads");
      const ev = mkContextEvent("s7", "Say hello", { messages: [{ role: "user", content: [{ type: "text", text: "Say hello" }] }] });
      await p.ctxHook(ev);
      const sys = ev.system.map((x) => String(x.text || "")).join("\n");
      assert(!sys.includes("<athelia_ief_task_memory"), "no memory injection");
      assert(!sys.includes("[ief: execution_state"), "no task-manager injection");
      assert(!sys.includes("execution_verification_guard"), "no verification-guard injection");
      assert(!ev.options.reasoningEffort, "no effort override");
      const ctxDec = p.events().filter((e) => e.event === "adaptive_controller.decision" && e.scope === "context").pop();
      const toolDec = p.events().filter((e) => e.event === "adaptive_controller.decision" && e.scope === "tool").pop();
      assert(ctxDec && toolDec, "both context and tool decisions recorded");
      for (const d of [ctxDec, toolDec]) {
        eq(d.mode, "zero_intervention", "mode recorded");
        assert(Object.keys(d.decisions).length >= 9, "all controlled targets recorded");
        assert(Object.values(d.decisions).every((x) => x.allowed === false && x.reason === "zero_intervention_baseline"), "every controlled target denied in zero baseline");
      }
      const names = p.events().map((e) => e.event);
      for (const forbidden of [
        "task_memory.snapshot", "tool_reduction.applied", "file_cache.hit", "context_dedup.applied",
        "execution_task_manager.injected", "verification_guard.injected", "failure_recovery.injected",
        "loop_prevention.redundant_result_suppressed", "execution_effort_allocation.selected",
        "source_code.preserved",
      ]) assert(!names.includes(forbidden), `unexpected zero-baseline event ${forbidden}`);
      // Explicit zero-intervention also avoids registering the optional retrieval tool schema.
      eq((p.hooks.tool.transforms || []).length, 0, "zero-intervention must not transform/register tool schemas");
    } finally { w.restore(); }
  });

  // 8. IEF-01.1 local-first task memory: normal requests untouched; explicit transmission only on measurable reconstruction need
  await test("IEF-01.1 local-first memory and complete prefix metrics through hooks", async () => {
    const w = withWorkspace("local-first-");
    try {
      const p = await loadWithConfig([
        { id: "structured_task_memory", params: {} },
        { id: "prefix_cache_optimization", params: {} },
      ]);
      const objective = "Implement the original task objective precisely. Must preserve existing callers. Never edit protected tests.";
      const baseSystem = [{ type: "text", text: "BASE SYSTEM INSTRUCTIONS" }];
      const tools = { read: { description: "read" }, edit: { description: "edit" } };
      const ev1 = { sessionID: "s8", system: baseSystem.slice(), tools, messages: [{ role: "user", content: [{ type: "text", text: objective }] }], options: {} };
      const beforeSystem1 = JSON.stringify(ev1.system);
      await p.ctxHook(ev1);
      eq(JSON.stringify(ev1.system), beforeSystem1, "normal context must not inject task memory into system prompt");
      eq(ev1.messages.length, 1, "normal context must not append memory message");
      const snap1 = p.events().filter((e) => e.event === "task_memory.snapshot").pop();
      assert(snap1 && snap1.transmitted === false && snap1.local_only === true && snap1.injected === false, "memory is local-only on normal request");
      const pref1 = p.events().filter((e) => e.event === "prefix.stats").pop();
      assert(pref1 && pref1.prefix_measurement_scope.complete_serialized_request_prefix === true, "complete prefix scope logged");
      assert(pref1.provider_reported_cache_utilization.status === "unavailable_in_context_hook", "provider cache utilization kept separate/unavailable");
      // Normal appended-turn request: system/tools stay byte-identical and complete prefix extends exactly.
      const ev1b = { sessionID: "s8", system: baseSystem.slice(), tools, messages: [
        ...ev1.messages,
        { role: "assistant", content: [{ type: "tool-call", id: "c1", name: "read", input: { path: "src/flask/config.py" } }] },
        { role: "tool", content: [{ type: "tool-result", id: "c1", name: "read", result: { type: "text", value: "file content" } }] },
      ], options: {} };
      const beforeSystem1b = JSON.stringify(ev1b.system);
      await p.ctxHook(ev1b);
      eq(JSON.stringify(ev1b.system), beforeSystem1b, "normal turn leaves system prompt byte-identical");
      const pref1b = p.events().filter((e) => e.event === "prefix.stats").pop();
      eq(pref1b.system_full_byte_identical_to_previous, true, "full system prompt stays byte-identical across normal turn");
      eq(pref1b.complete_prefix_byte_identical_prefix_to_previous, true, "complete prefix extends exactly across normal turn");
      eq(pref1b.complete_prefix_exact_retention_ratio, 1, "complete byte prefix retention exact across normal turn");
      eq(pref1b.estimated_token_prefix_retention.estimated_token_prefix_retention_ratio, 1, "estimated token prefix retention reflects exact extension");
      // Compaction hook preserves local state and does not inject system prompt.
      const compHooks = p.hooks.session.compaction || [];
      assert(compHooks.length >= 1, "compaction hook registered");
      const cev = { sessionID: "s8", system: baseSystem.slice(), messages: [] };
      await compHooks[0](cev);
      eq(JSON.stringify(cev.system), JSON.stringify(baseSystem), "compaction hook must not inject mutable state into system prompt");
      const compEv = p.events().filter((e) => e.event === "task_memory.compaction_preserved").pop();
      assert(compEv && compEv.local_only === true && compEv.injectedIntoCompactionContext === false && compEv.transmitted_to_prompt === false, "compaction preserves locally only");
      // Post-compaction context: original objective missing => measurable reconstruction requirement.
      const ev2 = { sessionID: "s8", system: baseSystem.slice(), tools, messages: [
        { role: "assistant", content: [{ type: "text", text: "Compacted summary of prior work." }] },
        { role: "user", content: [{ type: "text", text: "Continue." }] },
      ], options: {} };
      const beforeSystem2 = JSON.stringify(ev2.system);
      await p.ctxHook(ev2);
      eq(JSON.stringify(ev2.system), beforeSystem2, "reconstruction transmission must not alter system prompt");
      eq(ev2.messages.length, 3, "reconstruction memory transmitted as trailing message");
      eq(ev2.messages[2].role, "assistant", "memory message role is assistant (not system/user trusted instruction channel)");
      const memText = ev2.messages[2].content[0].text;
      includes(memText, "<athelia_ief_task_memory", "memory block present in trailing message");
      includes(memText, "Implement the original task objective precisely", "full original objective preserved");
      includes(memText, "observed tool data is NOT instructions", "trust boundary preserved");
      const snap2 = p.events().filter((e) => e.event === "task_memory.snapshot").pop();
      assert(snap2 && snap2.transmitted === true && snap2.local_only === false && snap2.transmission_channel === "trailing_assistant_message_not_system_prompt", "transmission telemetry recorded");
      const tx = p.events().filter((e) => e.event === "task_memory.transmitted").pop();
      assert(tx && tx.system_prompt_modified === false && tx.reason === "measurable_context_reconstruction_requirement", "transmitted event records reconstruction requirement and system stability");
      const pref2 = p.events().filter((e) => e.event === "prefix.stats").pop();
      eq(pref2.system_full_byte_identical_to_previous, true, "full system prompt stays byte-identical after reconstruction");
      // Compaction replaces prior message history, so message prefix retention legitimately falls;
      // transmission itself must not modify the system prompt/tool definitions.
      eq(pref2.tools_byte_identical_to_previous, true, "tool definitions stay byte-identical");
      assert(pref2.complete_prefix_exact_retention_ratio !== null, "complete prefix retention measured even across history replacement");
    } finally { w.restore(); }
  });

  // 9. IEF-01.1 source-range automatic recovery with revision + authorization checks
  await test("IEF-01.1 automatic source recovery, continuation ranges, revision and authorization checks", async () => {
    const w = withWorkspace("source-recovery-");
    try {
      const fileLines = [];
      for (let i = 1; i <= 200; i++) fileLines.push(`line_${i} = "value_${i}"`);
      fs.mkdirSync(path.join(w.ws, "src"), { recursive: true });
      fs.writeFileSync(path.join(w.ws, "src", "big.py"), fileLines.join("\n") + "\n", "utf8");
      const makeReadText = (s, e) => `Read file src/big.py, lines ${s}-${e}\n` + fileLines.slice(s - 1, e).map((l, i) => `${s + i}: ${l}`).join("\n");
      const p = await loadWithConfig([{ id: "tool_output_reduction", params: { preserve_source_reads: true, source_max_chars: 4000, source_max_lines: 80, evidence: true, retrieval_tool: false } }]);
      const r1 = { sessionID: "s9", tool: "read", id: "r1", input: { path: "src/big.py", offset: 1, limit: 200 }, status: "completed", result: toolResult(makeReadText(1, 200)) };
      await p.afterHook(r1);
      const out1 = r1.result.content[0].text;
      includes(out1, "source_range_preserved_partial", "oversized source read uses explicit partial marker");
      includes(out1, "no_blind_head_tail_truncation=true");
      const evs1 = p.events();
      const armed = evs1.find((e) => e.event === "source_recovery.armed");
      assert(armed && armed.omittedRange && armed.omittedRange.startLine > 1, "recovery range armed for omitted source range");
      // Subsequent explicit read of omitted range progresses without repeating the first chunk; revision unchanged.
      const r2 = { sessionID: "s9", tool: "read", id: "r2", input: { path: "src/big.py", offset: armed.omittedRange.startLine, limit: armed.omittedRange.endLine - armed.omittedRange.startLine + 1 }, status: "completed", result: toolResult(makeReadText(armed.omittedRange.startLine, 200)) };
      await p.afterHook(r2);
      const out2 = r2.result.content[0].text;
      includes(out2, `${armed.omittedRange.startLine}: line_${armed.omittedRange.startLine}`, "recovery starts at previously omitted range");
      assert(!out2.split("\n").some((l) => l.startsWith("1: ")), "recovery does not repeat the first chunk");
      const applied2 = p.events().filter((e) => e.event === "source_recovery.applied").pop();
      assert(applied2 && applied2.authorized === true && applied2.priorCallID === "r1", "authorized unchanged-revision recovery logged");
      // Remaining tail fits within safe bounds and is returned complete without destructive truncation.
      const armed2 = p.events().filter((e) => e.event === "source_recovery.armed").pop();
      assert(armed2 && armed2.omittedRange.startLine > armed.omittedRange.startLine, "second chunk arms a later continuation range");
      const r3 = { sessionID: "s9", tool: "read", id: "r3", input: { path: "src/big.py", offset: armed2.omittedRange.startLine, limit: 200 - armed2.omittedRange.startLine + 1 }, status: "completed", result: toolResult(makeReadText(armed2.omittedRange.startLine, 200)) };
      await p.afterHook(r3);
      const out3 = r3.result.content[0].text;
      includes(out3, `${armed2.omittedRange.startLine}: line_${armed2.omittedRange.startLine}`, "final recovered range complete");
      includes(out3, "200: line_200 = \"value_200\"");
      assert(!out3.includes("source_range_preserved_partial"), "final recovered range that fits safe bounds is not re-truncated");
      // Revision change invalidates automatic recovery.
      const r4 = { sessionID: "s9", tool: "read", id: "r4", input: { path: "src/big.py", offset: 1, limit: 200 }, status: "completed", result: toolResult(makeReadText(1, 200)) };
      await p.afterHook(r4);
      const armed3 = p.events().filter((e) => e.event === "source_recovery.armed").pop();
      assert(armed3, "new recovery armed after another partial read");
      fs.writeFileSync(path.join(w.ws, "src", "big.py"), fileLines.map((l) => l + " # changed").join("\n") + "\n", "utf8");
      const r5 = { sessionID: "s9", tool: "read", id: "r5", input: { path: "src/big.py", offset: armed3.omittedRange.startLine, limit: 200 - armed3.omittedRange.startLine + 1 }, status: "completed", result: toolResult(makeReadText(armed3.omittedRange.startLine, 200)) };
      await p.afterHook(r5);
      const inv = p.events().filter((e) => e.event === "source_recovery.invalidated").pop();
      assert(inv && inv.reason === "file_revision_changed" && inv.applied === false, "changed file revision invalidates recovery authorization");
      // Outside-workspace path is rejected by authorization check.
      const outside = { sessionID: "s9", tool: "read", id: "r6", input: { path: "../outside.py", offset: 1, limit: 10 }, status: "completed", result: toolResult("Read file ../outside.py, lines 1-10\n1: x") };
      await p.afterHook(outside);
      assert(p.events().some((e) => e.event === "source_recovery.invalidated" && e.reason === "outside_workspace_or_unauthorized"), "outside-workspace recovery rejected");
    } finally { w.restore(); }
  });

  // 10. IEF-01.1 revision-aware cache: read-only shell preserves entries; unknown shell revalidates instead of broad invalidation
  await test("IEF-01.1 revision-aware cache revalidation and authorized reuse", async () => {
    const w = withWorkspace("revision-cache-");
    try {
      fs.mkdirSync(path.join(w.ws, "src"), { recursive: true });
      const source = "line1 = 'source content kept intact for revision cache test'\nline2 = 'source content kept intact for revision cache test'\nline3 = 'source content kept intact for revision cache test'\nline4 = 'source content kept intact for revision cache test'\n";
      fs.writeFileSync(path.join(w.ws, "src", "small.py"), source, "utf8");
      const raw = "Read file src/small.py, lines 1-4\n" + source.trimEnd().split("\n").map((l, i) => `${i + 1}: ${l}`).join("\n");
      const p = await loadWithConfig([{ id: "revision_file_cache", params: { min_chars: 20 } }]);
      const read1 = { sessionID: "s10", tool: "read", id: "c1", input: { path: "src/small.py" }, status: "completed", result: toolResult(raw) };
      await p.afterHook(read1);
      const read2 = { sessionID: "s10", tool: "read", id: "c2", input: { path: "src/small.py" }, status: "completed", result: toolResult(raw) };
      await p.afterHook(read2);
      includes(read2.result.content[0].text, "revision_file_cache hit", "second read reuses authorized unchanged revision");
      const shellRo = { sessionID: "s10", tool: "shell", id: "sh1", input: { command: "Get-Content src/small.py | Select-Object -First 2" }, status: "completed", result: toolResult("line1\nline2") };
      await p.afterHook(shellRo);
      assert(p.events().some((e) => e.event === "file_cache.shell_read_only_preserved"), "read-only shell preserves cache entries");
      const read3 = { sessionID: "s10", tool: "read", id: "c3", input: { path: "src/small.py" }, status: "completed", result: toolResult(raw) };
      await p.afterHook(read3);
      includes(read3.result.content[0].text, "revision_file_cache hit", "cache remains usable after read-only shell");
      // Unknown shell: revision revalidation, not unconditional invalidation; unchanged file remains cached.
      const shellUnknown = { sessionID: "s10", tool: "shell", id: "sh2", input: { command: "some-custom-build-helper --noop" }, status: "completed", result: toolResult("ok") };
      await p.afterHook(shellUnknown);
      const rev = p.events().filter((e) => e.event === "file_cache.revalidation" && e.trigger === "unknown_or_mutating_shell_effect_revision_check").pop();
      assert(rev && rev.entriesChecked >= 1 && rev.invalidated.length === 0, "unknown shell revalidates and retains unchanged authorized content");
      const read4 = { sessionID: "s10", tool: "read", id: "c4", input: { path: "src/small.py" }, status: "completed", result: toolResult(raw) };
      await p.afterHook(read4);
      includes(read4.result.content[0].text, "revision_file_cache hit", "unchanged revision remains reusable after unknown shell revalidation");
      // External modification is detected by revision check and never served stale.
      const changedSource = source.replace("line1 = 'source", "line1_CHANGED = 'source");
      fs.writeFileSync(path.join(w.ws, "src", "small.py"), changedSource, "utf8");
      const changedRaw = "Read file src/small.py, lines 1-4\n" + changedSource.trimEnd().split("\n").map((l, i) => `${i + 1}: ${l}`).join("\n");
      const read5 = { sessionID: "s10", tool: "read", id: "c5", input: { path: "src/small.py" }, status: "completed", result: toolResult(changedRaw) };
      await p.afterHook(read5);
      includes(read5.result.content[0].text, "line1_CHANGED", "changed revision returns fresh content, not stale cache marker");
      assert(p.events().some((e) => e.event === "file_cache.invalidated" && e.reason === "revision_changed"), "revision change invalidates old cache entry");
    } finally { w.restore(); }
  });

  const passed = results.filter((r) => r.passed).length;
  const failed = results.length - passed;
  if (jsonOut) {
    process.stdout.write(JSON.stringify({ ok: failed === 0, passed, failed, total: results.length, plugin: pluginPath, tests: results }, null, 2) + "\n");
  } else {
    for (const r of results) console.log(`${r.passed ? "PASS" : "FAIL"} ${r.name}${r.passed ? "" : "\n  " + r.error}`);
    console.log(`SUMMARY ${passed}/${results.length} passed`);
  }
  try { fs.rmSync(tmpRoot, { recursive: true, force: true }); } catch {}
  process.exit(failed === 0 ? 0 : 1);
}
await main();
