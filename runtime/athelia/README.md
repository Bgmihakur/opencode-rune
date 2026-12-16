# Athelia Session & Task Runtime (Phase 2 harness engineering)

Engine-side runtime layer for Athelia (ATH-ELIA-ARCH-01), implemented as an OpenCode 2.4.2
server plugin (`plugin/athelia-runtime.js`) plus an offline verification suite
(`verify/`). It sits in the real tool/model execution path through the engine's documented
plugin hooks (`permission.evaluate`, `tool.execute.before/after`, `shell.create.before`,
`session.prompt/context/retry`, `event.subscribe`) and never changes prompts, context, reasoning
settings, tools or providers (IEF experiments stay outside the default path).

## Layout

```
runtime/athelia/
  plugin/athelia-runtime.js     runtime plugin v0.2.0 (plain ESM JS, node builtins only; additive
                                inference/tool telemetry for ATH-ELIA-ECON-01)
  verify/rt_harness.py          isolated loopback harness (scripted mock + opencode serve)
  verify/scripted_mock.py       deterministic OpenAI-compatible mock with scripted steps/usage
  verify/run_tests.py           31 offline scenarios for P0.2–P0.6 + ARCH-02 hardening
  verify/fixtures/pricing_repo/ small Python fixture repo
  lab/                          ATH-ELIA-LAB-01 experimentation laboratory (CLI, suites, experiments,
                                optional experimental IEF plugin, result store, offline tests)
  install.py                    copies the plugin into an engine config dir's plugin/ folder
```

## Install into an engine config dir

```powershell
python runtime/athelia/install.py --config-dir <opencode config dir>
```

The engine discovers `<config dir>/plugin/athelia-runtime.js` (verified against local
`@opencode/cli` 2.4.2). Runtime state lives in `ATHELIA_RUNTIME_DIR` when set, otherwise
`~/.athelia/runtime` (the desktop app mirrors its trust list to `trust.json` there).

## State files (runtime dir)

| file | purpose |
|---|---|
| `policy.json` | operator/desktop policy: per-workspace `trusted`, `readOnly`, `requireApproval`, `grants`, `denyShellPatterns`, `stripEnvPatterns`, `shellTimeoutMs`, `maxFailureRepeats`, `maxModelRetries`, `budget {maxRequests,maxCostUsd,maxTokens}`, `verify {command:[...],timeoutMs}`. Missing workspace entry = untrusted preview-only. |
| `trust.json` | desktop trust list `{"trusted":[canonical roots]}` (written by the Rune fork on Trust/Revoke when the workspace card is used). |
| `runtime-grants.json` | exact, revocable grants created when the user answers "Always" to a runtime-required approval (`action` + exact `resources` list). |
| `journal.jsonl` | append-only execution journal (tasks, ops with pre/post hashes, approvals, policy denials, usage ledger, verification, recovery, cancellations). |
| `recovery.json` | summary written at every runtime start: recovered in-flight ops, classifications, ambiguous charges, orphaned/restored pending approvals, blocked fingerprints, policy/isolation disclosure. |
| `state.json` | lightweight snapshot of tasks/active shells for tooling. |

## What each P0 milestone gets (all enforced in the plugin)

- **P0.2 Durable execution & recovery** — write-ahead `op.started` journal before every tool call
  with operation identity (`session:call`), arguments hash/fingerprint, pre-image hash and
  planned post-state hash (edit handles engine line-ending normalization; write hashes content).
  On restart, in-flight ops are reconciled from workspace state: `applied` / `not_applied` /
  `unknown`; applied and unknown fingerprints are blocked from replay
  (`duplicate_side_effect`) so a crash immediately after a file modification (or shell side
  effect) never applies it twice. Shell ops cannot be proven from the filesystem → unknown
  outcome + replay block. Pending approvals recorded before a crash are reported as
  `lostPendingApprovals` when the engine does not retain them after restart; the model retry is
  re-evaluated and re-asks.
- **P0.3 Permissions & isolation** — untrusted workspaces are preview-only (read/glob/grep/
  question only); read-only workspaces block edits/shell; file tools are canonicalized with
  realpath (symlinks/junctions) and must stay inside the workspace; external-directory reads/
  edits denied; network tools denied unless `allowNetworkTools`; shell deny patterns (built-in
  destructive patterns + policy); shell env strips API keys/tokens/secrets/passwords (built-in
  suffix rules + `stripEnvPatterns`); actions in `requireApproval` (default `["shell"]`) require
  exact `action + resources` grants even if engine rules/saved "always" patterns would allow
  them; "Always" creates an exact runtime grant (revocable by removing/revoking it); every
  decision is journaled. **No OS-level sandbox in this build** — disclosure is stored in
  `recovery.json` (`policy.isolation`); shell commands still run with host-user filesystem/
  network authority, bounded by approvals, deny patterns, env stripping and subprocess-tree
  ownership.
- **P0.4 Cancellation & failure recovery** — cancellation (`session.execution.interrupted`)
  triggers runtime termination of owned shell subprocess trees (Windows process-table watcher,
  because the engine's shell kill can orphan grandchildren); engine shell timeouts that move a
  command to the background are converted into a timeout failure and the process tree is killed;
  retries are vetoed after cancellation and beyond `maxModelRetries`; identical failing tool
  calls open a circuit breaker after `maxFailureRepeats` in a task; shell timeout is clamped to
  `shellTimeoutMs`.
- **P0.5 Independent verification** — at execution settle the runtime itself runs the configured
  verify command (never the model) in the workspace with sanitized env and bounded timeout and
  records exit code, duration, output tail, applied ops with hashes and changed files. It
  respects execution policy: verification never runs for a blocked, untrusted or read-only task
  (skip reason recorded), a blocked/interrupted task never becomes verified, and the verifier is
  an async child process that is cancellable (engine interrupt event or `cancel-verification`
  control file in the runtime dir); cancellation/timeout kills its process tree. Records
  distinguish `executionCompleted`, `checksPassed` and `acceptanceSatisfied`. Task states:
  `verified`, `completed` (no verify configured), `unverified` (verify could not be established:
  skipped by policy/spawn error/timeout), `failed` (execution failed or checks failed — catches
  false completion), `interrupted`, `blocked` (runtime refused a required action).
- **P0.6 Provider / economics infrastructure** — usage ledger per model step from engine
  `session.step.ended` events: model ref (provider/model#variant), fresh input, cached input,
  output, reasoning, cache read/write, cost USD, finish reason; engine cost reconciles exactly
  with token arithmetic; per-task `task.usage` totals; hard budgets (`maxRequests`, `maxCostUsd`,
  `maxTokens`) refuse the next model request locally before any provider call
  (`budget.exceeded`, task `blocked`); open model steps at cancellation/crash are recorded as
  `usage.ambiguous` with `reconciliation: pending`.

## Packaging and health

The Rune desktop embeds this plugin (`include_str!` in `workspace_validation.rs`) and installs it
into the engine config dir (`$OPENCODE_CONFIG_DIR/plugin/` or `~/.config/opencode/plugin/`) at app
startup; trust changes are mirrored to the runtime dir and failures are surfaced in the workspace
card. The card also reads `state.json` / `recovery.json` to show runtime version, journal health,
applicable policy, latest task verification/usage and recovery/charge summary; when the runtime
is not connected it says so explicitly. `install.py` is provided for standalone/harness installs.

## Experimentation laboratory (ATH-ELIA-LAB-01)

`runtime/athelia/lab/` is the experimental laboratory for reproducible, versioned experiments over
this execution infrastructure. It runs each trial in a clean disposable workspace against an
isolated `opencode serve` + deterministic loopback mock; it supports the OpenCode baseline,
Athelia runtime with IEF disabled, individual experimental IEF components and combined components
(optional `lab/ief/athelia-ief.js` plugin, never installed in the default runtime path). It stores
versioned task/model-step/tool-operation results, supports compare/export/resume, and is offline
mock only in this build (`$0` live inference). See `runtime/athelia/lab/README.md` for CLI,
experiment schema, result format, example experiments and tests (`python runtime/athelia/lab/run_tests.py`).
`runtime/athelia/lab/benchmarks/` adds ATH-ELIA-BENCH-01, a versioned 30-task internal software
engineering benchmark (`benchmarks/manifest.json`, `benchmarks/METHODOLOGY.md`) with smoke/standard/
extended profiles, protected hidden checks, verified reference solutions, negative controls and
`lab.py bench-*` validation/runner integration.

## Telemetry for cost accounting (ATH-ELIA-ECON-01, plugin v0.2.0)

Additive journal telemetry only — no change to prompts, permissions, budgets or tool behavior.
Alongside the existing `usage.step` ledger, the plugin emits request lifecycle events
`inference.request.started`, `inference.request.first_token`, `inference.request.completed` and
`inference.request.failed` keyed by logical step ID and physical attempt ID
(`<logicalStepId>#attempt<n>`). Lab policy `telemetry` metadata supplies provider/route/model
revision/reasoning config/harness/experiment identity. `completed` carries canonical non-overlapping
token counts (fresh/cached/cache-write/output/reasoning), TTFT, total latency, generation
throughput, finish reason, engine-computed cost and request ID (`null`; unavailable from engine).
`failed` carries error classification/type/HTTP status/retry decision when a physical attempt fails
or a retry occurs. Tool op events (`op.started`/`op.completed`/`op.failed`/`op.blocked`) are enriched
with `toolClass`, input/output byte+char counts, accessed/changed files, permission interruption and
file state hashes. Provider-reported invoice cost is not exposed by the engine (explicitly
unavailable in economics records); analysis and synthetic subscription simulation live in
`runtime/athelia/lab/` (`economics/FORMULAS.md`, `econ-analyze`, `econ-simulate`). Offline mock
telemetry validates measurement/accounting plumbing only, never live provider economics.

## Experimental IEF context intelligence (ATH-ELIA-IEF-01)

Optional, fully opt-in laboratory plugin `runtime/athelia/lab/ief/athelia-ief.js` (never installed
by the desktop app; IEF remains disabled by default in the normal runtime path) implements
individually toggleable `context_accounting`, `revision_file_cache`, `tool_output_reduction`,
`context_deduplication`, `prefix_cache_optimization` and `structured_task_memory` components plus
legacy LAB-01 experimental hooks. See `runtime/athelia/lab/ief/README.md` and the lab README; all
offline context reduction/prefix/overhead measurements are offline scripted-mock measurements, not
real inference savings, provider cache hits or quality claims.

`runtime/athelia/lab/run_overnight_campaign.py` runs the ATH-ELIA-EXPERIMENT-01 offline
integration campaign (configurations A-F, benchmark smoke, bounded stress scenarios) and
`runtime/athelia/lab/plan_genuine_experiment.py` computes budget-configurable plans for a future
separately authorized genuine model experiment without executing inference. `runtime/athelia/lab/run_velona_phase2.py`
prepares the gated Velona AI Phase-02 path: loopback billing-guard proxy with temporary per-trial
local auth, env-only credentials, INR rate card/ledger with pre-dispatch reservations and cumulative
limits, frozen six-task smoke arms A/B/C, Q1-Q6 qualification and explicit wallet reconciliation.
The optional `provider_routing` field remains a clearly labelled simulated-offline mock feature;
real multi-provider routing is still unimplemented. Experimental ATH-ELIA-IEF-02 execution
intelligence (task manager, loop-prevention, verification guard, failure-recovery guidance,
effort allocation and adaptive activation controller/zero-intervention baseline) is implemented
only in the opt-in lab plugin and remains disabled by default.

## Verification (offline, loopback only)

```powershell
python runtime/athelia/verify/run_tests.py
```

Uses only `127.0.0.1` loopback servers and the deterministic scripted mock. Results are written
to `%TEMP%\athelia-runtime-verify\results\results.json`. The suite covers 31 scenarios / 242
checks (journal, crash-after-edit fault injection, external crash during a shell side effect,
pending approval restore, journal write failures incl. disk-full/interrupted-write/ACL access
denied, untrusted/trust toggle, trust revocation authority, read-only, path/junction boundary,
exact/revocable/expiring workspace+policy-bound approvals across two repositories, secret and
journal redaction, shell deny + network, cancellation tree kill, retry veto, failure circuit
breaker, shell timeout, false-completion failure, unverified, completed, policy-gated
verification, cancellation during verification, usage ledger + model identity, request budget,
cost budget with reservations/settle/variance, estimated ceiling, crash unresolved reservation,
retry reservation accounting, ambiguous charge on cancel, concurrent sessions, malformed
policy).

## Honest limitations

- OS-enforced filesystem/network isolation is not available in this build; the plugin enforces
  tool-level boundaries, approvals, env redaction and subprocess ownership and says so in
  `recovery.json`.
- Shell command analysis for external paths relies on the engine's scanner plus runtime deny
  patterns; arbitrary code inside an approved shell command still has host user authority.
- The runtime is loaded as an engine plugin; product packaging must copy it into the engine
  config dir (see `install.py`). The desktop trust toggle mirrors to `trust.json`; read-only and
  budget/verify policy currently come from `policy.json`.
- Verification `verify.command` is an operator/desktop policy setting, not an
  automatically discovered repository script (P0.1 test candidates are never auto-run).
