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
      transform: async () => {},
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
      includes(sysA, "<athelia_ief_task_memory", "memory injected when allowed");
      includes(sysA, "[ief: execution_state", "task manager injected when allowed");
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
        { id: "tool_output_reduction", params: { max_chars: 400, evidence: true } },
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
      ]) assert(!names.includes(forbidden), `unexpected zero-baseline event ${forbidden}`);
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
