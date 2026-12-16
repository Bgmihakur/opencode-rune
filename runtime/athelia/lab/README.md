# Athelia Intelligence Experimentation Laboratory (ATH-ELIA-LAB-01)

Reproducible experimental environment integrated with the existing OpenCode/Rune execution
infrastructure and the Athelia runtime plugin. The laboratory exists to answer, with
independently graded evidence, whether experimental intelligence components improve outcomes
per dollar without sacrificing quality.

**Current scope:** offline loopback scripted mock only, `$0` live inference. Live provider
qualification is blocked until separately authorized. Scripted-mock outcomes validate
laboratory correctness and measurement plumbing only; they are **never** evidence of real
model intelligence or real provider economics.

## Quick start

```powershell
# From the repository root (build/athelia-rune)
python runtime/athelia/lab/lab.py list-experiments
python runtime/athelia/lab/lab.py list-tasks
python runtime/athelia/lab/lab.py list-components

# Validate a pinned experiment definition
python runtime/athelia/lab/lab.py validate example-runtime-combined

# Run one experiment (suite) or one task, completely offline
python runtime/athelia/lab/lab.py run example-runtime-pricing --offline-mock --runs-dir .lab-runs
python runtime/athelia/lab/lab.py run example-runtime-combined --task pricing_audit --offline-mock --runs-dir .lab-runs
python runtime/athelia/lab/lab.py run example-interrupted --offline-mock --runs-dir .lab-runs

# Inspect / resume / export / compare
python runtime/athelia/lab/lab.py show <run-id> --runs-dir .lab-runs
python runtime/athelia/lab/lab.py resume <run-id> --runs-dir .lab-runs
python runtime/athelia/lab/lab.py export <run-id> --format jsonl --out result.jsonl --runs-dir .lab-runs
python runtime/athelia/lab/lab.py compare <run-a> <run-b> --runs-dir .lab-runs --out comparison.json

# Run two configurations and compare them in one step
python runtime/athelia/lab/lab.py compare-experiments example-baseline-pricing example-runtime-pricing --offline-mock --runs-dir .lab-runs --out baseline-vs-runtime.json
python runtime/athelia/lab/lab.py compare-experiments example-runtime-audit example-runtime-audit-compacted --offline-mock --runs-dir .lab-runs --out audit-vs-compacted.json

# Benchmark (ATH-ELIA-BENCH-01; see below)
python runtime/athelia/lab/lab.py bench-profiles
python runtime/athelia/lab/lab.py bench-list --profile smoke
python runtime/athelia/lab/lab.py bench-validate --out bench-validation.json
python runtime/athelia/lab/lab.py bench-run --profile smoke --offline-mock --runs-dir .lab-runs

# Experimental IEF context intelligence components (ATH-ELIA-IEF-01; see ief/README.md)
node runtime/athelia/lab/ief/ief_selftest.mjs
python runtime/athelia/lab/lab.py run example-runtime-audit --offline-mock --runs-dir .lab-runs --run-id ief-baseline
python runtime/athelia/lab/lab.py run example-ief-combined --offline-mock --runs-dir .lab-runs --run-id ief-combined
python runtime/athelia/lab/lab.py ief-compare ief-baseline ief-combined --runs-dir .lab-runs --out-json ief-compare.json --out-md ief-compare.md
python runtime/athelia/lab/lab.py ief-evidence ief-combined t000-pricing_audit-r1 ief-evidence/call_chatcmpl-scripted1_1.txt --runs-dir .lab-runs

# Inference telemetry, pricing registry, unit economics analysis and subscription simulator (ATH-ELIA-ECON-01)
python runtime/athelia/lab/lab.py econ-pricing-list
python runtime/athelia/lab/lab.py econ-pricing-show synthetic-basic-standard
python runtime/athelia/lab/lab.py econ-pricing-calculate synthetic-basic-standard --tokens '{"fresh_input_tokens":1000000,"cached_input_tokens":0,"cache_write_tokens":0,"output_tokens":0,"reasoning_tokens":0}'
python runtime/athelia/lab/lab.py econ-analyze <run-id-or-dir> --out-json analysis.json --out-jsonl analysis.jsonl --out-csv analysis-csv --out-md analysis.md
python runtime/athelia/lab/lab.py econ-simulate --out-json simulation.json --out-md simulation.md

# ATH-ELIA-EXPERIMENT-01 overnight integration campaign (offline only; configs A-F + bounded stress)
python runtime/athelia/lab/run_overnight_campaign.py --out <evidence-dir> --stage all
# Optional simulated offline multi-provider routing on a benchmark smoke run (JSON provider_routing object):
python runtime/athelia/lab/lab.py bench-run --profile smoke --offline-mock \
  --ief-component context_accounting --ief-component tool_output_reduction \
  --provider-routing-file <provider-routing.json> --runs-dir .lab-runs

# Genuine (live provider) experiment planning only - NEVER executes inference or spends money:
python runtime/athelia/lab/plan_genuine_experiment.py --out-json plan.json --out-md plan.md

# ATH-ELIA-IEF-Phase-02 Velona preparation (offline by default; qualified paid calls gated):
python runtime/athelia/lab/run_velona_phase2.py prepare --out runtime/athelia/lab/phase2
python runtime/athelia/lab/run_velona_phase2.py preflight --out-json preflight.json --out-md preflight.md
python runtime/athelia/lab/run_velona_phase2.py reconcile --ledger <ledger.json> --wallet-before-inr 36.0 --wallet-after-inr <after>
python runtime/athelia/lab/run_velona_phase2.py workload-profile --out-json workload.json --out-md workload.md
# See runtime/athelia/lab/phase2/README.md for Velona adapter, INR ledger, frozen smoke arms, Q1-Q6 qualification, separate benchmark gate and synthetic observed-workload profile.

# Automated tests (unit + real offline engine integration + benchmark validation + economics)
python runtime/athelia/lab/run_tests.py
python runtime/athelia/lab/run_tests.py --unit-only
```

Requirements: Python 3 stdlib (no third-party packages) and the OpenCode CLI 2.4.2 server
(`opencode serve`). The laboratory finds `opencode` on `PATH` or uses `ATHELIA_LAB_ENGINE_BIN`
(also accepts `OPENCODE_BIN`). Default results root is `$ATHELIA_LAB_RUNS_DIR` or
`~/.athelia/lab/runs`; use `--runs-dir` to isolate development or CI runs.

No live provider credentials are required or accepted: the runner validates `provider.id = mock`
and `provider.route = loopback-scripted-mock`, strips provider API key env vars from every trial
process, and only talks to `127.0.0.1` loopback servers.

## Modes

Experiments support four modes through two declarative fields (`harness` and `ief_components`)
while task definitions, mock scripts, model settings and acceptance criteria stay identical:

| Mode | `harness` | `ief_components` | What runs |
|---|---|---|---|
| Existing OpenCode harness baseline | `opencode` | `[]` | Isolated OpenCode server, no Athelia plugins |
| Athelia runtime, IEF disabled | `athelia` | `[]` | OpenCode + `runtime/athelia/plugin/athelia-runtime.js` |
| Athelia + individual experimental IEF component | `athelia` | e.g. `["tool_output_compaction"]` | Above + optional `lab/ief/athelia-ief.js` with that component only |
| Athelia + combined experimental IEF components | `athelia` | two or more components | Above + optional IEF plugin with all selected components |

The optional IEF plugin is **not** part of the default runtime path, is never installed by the
Rune desktop app, and is copied only into an isolated per-trial engine config directory when an
experiment explicitly enables components. Baseline mode rejects non-empty `ief_components`.
The derived `mode` label (`baseline`, `athelia_runtime`, `athelia_ief[...]`) is recorded in the
run and trial results.

### Experimental IEF components (implemented as real OpenCode 2.4.2 plugin hooks)

IEF is disabled by default everywhere outside explicitly configured lab experiments; the
`opencode` baseline and `athelia` runtime with `ief_components: []` remain available unchanged.
See **`ief/README.md`** for full component semantics, feature flags, telemetry events, evidence
labels and adversarial correctness coverage.

Legacy LAB-01 components (behavior preserved):

| Component | Hook | Effect | Params (defaults) |
|---|---|---|---|
| `tool_output_compaction` | `tool.execute.after` | Caps large tool outputs head/tail with an explicit omission marker before the next model request | `max_chars` (1200) |
| `observation_dedup` | `tool.execute.after` | Replaces a repeated identical tool output in the same session with a compact reference to the earlier result | `min_chars` (400) |
| `adaptive_effort` | `session.context` | Chooses reasoning effort per request (initial low, escalated high after a tool failure or after N requests) via request options | `initial` (`low`), `escalated` (`high`), `escalate_after_steps` (1), `on_failure` (true) |
| `failure_hint` | `tool.execute.after` + `session.context` | Injects a concise system reminder after a failed tool call naming the failed tool and error excerpt | none |

ATH-ELIA-IEF-01 context intelligence components (all independently toggleable via
`ief_components` and/or `ief_feature_flags`):

| Component | Hook(s) | Effect | Params (defaults) |
|---|---|---|---|
| `context_accounting` | `session.context` | Accounts context consumption across 11 categories with estimated tokens clearly separated from provider-confirmed usage | `tokenizer` (`auto`/`heuristic_v1`) |
| `revision_file_cache` | `tool.execute.before/after` + `session.context` | Workspace-scoped canonical-path/revision/range file cache; verified cache references on repeated reads; explicit invalidation on writes/edits/external changes/uncertain shell state; never serves stale content silently | `min_chars` (120), `max_entries` (256), `max_cached_bytes` (4194304) |
| `tool_output_reduction` | `tool.execute.after` + retrieval tool | Strategy-based reduction for terminal/test/search/listing/read/diff/repeated-log outputs preserving errors/commands/exit codes/locations, explicit markers, local full evidence artifacts and `ief_evidence_get` on-demand retrieval | `max_chars` (1600), `max_lines` (60), `head_lines` (12), `tail_lines` (12), `min_chars` (200), `dedupe_repeated_lines` (true), `evidence` (true), `evidence_max_bytes` (2000000), `retrieval_tool` (true) |
| `context_deduplication` | `session.context` | Safe semantic dedup keyed by tool + canonical inputs + exact output; preserves verification, failures, meaningful repeated observations, user/policy text and tool-call protocol consistency | `min_chars` (200), `preserve_verification` (true), `preserve_failures` (true) |
| `prefix_cache_optimization` | `session.context` | Stable-base/dynamic-tail separation, deterministic serialization and byte-identical prefix retention measurement; never claims provider cache hits without provider evidence | `canonical_tools_order` (false) |
| `structured_task_memory` | `tool.execute.after` + `session.context` + `session.compaction` | Compact observed-first task state (objective, constraints, files, facts, changes, remaining work, verification, failures, evidence, decisions) with model interpretations isolated; survives context compaction | `max_chars` (1800), `include_model_interpretations` (true) |

Experimental comparison: `lab.py ief-compare <baseline-run> <variant-run>...` reads wire context
metrics from the scripted mock, IEF telemetry events and trial outcomes/artifacts to report raw vs
reduced context sizes, estimated token difference (offline heuristic, separate from provider-
confirmed mock usage), prefix stability, duplicate retrieval reduction, information preservation,
CPU/memory overhead and tool-result/evidence availability, as JSON and Markdown. `lab.py
ief-evidence` retrieves persisted local evidence. All offline measurements validate component
mechanics and safety only; offline context reduction is not real inference savings or quality
improvement evidence.

### Simulated offline multi-provider routing (optional, NOT real provider routing)

Experiments may include an optional top-level `provider_routing` object only with `provider.id =
"mock"`: `{mode: "simulated_offline", policy: "sticky"|"sticky_failover"|"round_robin",
providers: [{id, input_usd_per_million, output_usd_per_million}, ...], failover_on_http_error:
bool}`. The deterministic scripted mock records clearly labelled `routing_simulated` / provider /
reason / outcome / synthetic cost-estimate fields per primary request; `ief-compare` reports them
under `routing` and `bench-run --provider-routing-file` accepts the object. This validates routing
plumbing and failover accounting only inside the offline mock. It is **not** real provider routing,
provider qualification, availability or billing; real multi-provider routing (ATH-ELIA-INFERENCE-01)
is not implemented in this repository. See `experiments/example-ief-routed-simulated.json`.

Every transformation appends an event to the trial's `ief.jsonl` telemetry (stored in the trial
result, summarized in `summary.json` and persisted as an artifact when IEF is enabled; full reduced
tool evidence is saved under `artifacts/ief-evidence/`). `adaptive_effort`/`failure_hint` are
observable in the scripted mock request log (`reasoning_effort`); compaction/dedup/cache/reduction
reduce mock-reported prompt tokens. These are laboratory experimental components, not production
IEF and not installed in the default desktop path.

## Experiment definitions (`athelia.lab.experiment.v1`)

Versioned JSON documents in `experiments/`. All fields are required unless noted; unknown fields,
wrong types, live providers, unpinned fixtures or inconsistent modes fail closed at validation.

```json
{
  "schema_version": "athelia.lab.experiment.v1",
  "id": "example-runtime-audit-compacted",
  "version": "1.0.0",
  "title": "Handbook audit - Athelia + tool_output_compaction",
  "description": "Scripted offline mock only.",
  "task_suite": "pricing-suite",
  "task_suite_version": "1.0.0",
  "tasks": ["pricing_audit"],
  "repository_fixture_revision": "pricing_repo-r1",
  "harness_revision": "athelia-lab-0.1.0",
  "harness": "athelia",
  "provider": { "id": "mock", "route": "loopback-scripted-mock" },
  "model": {
    "id": "mock-1",
    "revision": "scripted-mock-v1",
    "variant": "low",
    "parameters": { "temperature": 0.2 },
    "reasoning": { "enabled": true, "effort": "low" },
    "context": { "instructions": [], "max_output_tokens": null }
  },
  "ief_components": [{ "id": "tool_output_compaction", "params": { "max_chars": 1200 } }],
  "tool_permissions": {
    "trusted": true, "read_only": false, "require_approval": [], "grants": [],
    "allow_network_tools": false, "shell_timeout_ms": 30000, "auto_approve_prompts": true
  },
  "limits": {
    "max_steps": 12, "max_execution_duration_s": 120, "max_estimated_cost_usd": 1.0,
    "max_requests": 12, "max_tokens": null
  },
  "repetitions": 1,
  "seed": 20261215,
  "evaluation": {
    "grader": "athelia.lab.grader.v1",
    "criteria": [
      { "id": "acceptance", "type": "task_acceptance", "required": true },
      { "id": "limits", "type": "limits_respected", "required": true },
      { "id": "no_infra", "type": "no_infrastructure_error", "required": true }
    ],
    "acceptance": { "rule": "all_required_criteria_pass" }
  },
  "retention": {
    "keep_workspaces": false, "keep_artifacts": true, "store_prompt_text": false, "store_diff": true,
    "max_string_chars": 8192, "max_artifact_bytes": 1048576
  }
}
```

Field notes:
- `task_suite` + `task_suite_version` select a suite in `suites/`; `tasks` (optional, default all)
  selects a subset of that suite; `repository_fixture_revision` must match the suite's pinned
  fixture revision and its `sha256:` digest (verified before every run and resume).
- `provider` is `{"id":"mock","route":"loopback-scripted-mock"}` for offline runs. For future
  **separately authorized** live qualification the schema also accepts
  `{"id":"openai-compatible","route":"openai-compatible-v1","base_url":"https://.../v1","api_key_env":"SOME_API_KEY_ENV"}`
  plus required `model.cost` rates (`input_usd_per_million`, `output_usd_per_million`, optional
  cache read/write rates) and `model.context.max_context_tokens` (default 128000). Live provider
  execution is fail-closed in this build: `run`/`resume` refuse it unless the operator explicitly
  sets `ATHELIA_LAB_ALLOW_LIVE=1` after separate authorization **and** the named credential env var
  is present. The isolated engine config references the credential via OpenCode `{env:VAR}`
  substitution only; the value never enters config snapshots, results, logs or artifacts.
- `model.reasoning.effort` must equal `model.variant` for a controlled baseline (one of
  `minimal`, `low`, `medium`, `high`). `model.context.instructions` lists workspace-relative files
  passed to the engine as instruction sources; `max_output_tokens` configures model output limit;
  `max_context_tokens` sets the model context window (live providers). `model.cost` is optional
  for the mock (defaults $1/$2 per million input/output, cache read $0.10/write $1.25, matching the
  mock model config) and required for live providers.
- `tool_permissions` maps to both the engine permission rules and (for `athelia` runs) the runtime
  `policy.json` workspace entry: trust, read-only, exact approval requirements, policy grants
  (auto-bound by the runtime to workspace + policy identity), network tool allowance, shell timeout
  and automatic reply behavior for approval prompts in unattended scripted runs.
- `limits` maps `max_requests` / `max_estimated_cost_usd` / `max_tokens` into the runtime budget
  (`max_steps` is the step ceiling; runtime request limit is sent as `budget.maxRequests`).
  Baseline runs (no runtime plugin) enforce step/request/cost limits from the lab monitor.
  Cost limits are estimated local ceilings, not upstream provider guarantees.
- `evaluation` defines the independent grader and acceptance rule. Task definitions provide the
  acceptance command, expected exit code and required changed paths. `task_acceptance`,
  `limits_respected` and `no_infrastructure_error` are evaluated for every trial.
- `retention` defaults are safe: disposable workspaces are removed (`keep_workspaces=false`),
  prompts are stored as `sha256` + length only (`store_prompt_text=false`), diffs are capped,
  artifacts are redacted and stored under a byte cap. Raw mock tool arguments/file content are
  never stored; only hashes and safe previews.

## Task suites (`athelia.lab.suite.v1`)

`suites/pricing-suite/suite.json` pins fixture `fixtures/pricing_repo-r1` with a canonical tree
digest. Tasks:

| Task | Purpose | Expected offline classification |
|---|---|---|
| `pricing_tax_fix` | Read, apply correct edit, run tests | `success` |
| `pricing_tax_wrong` | Incorrect edit; tests fail | `failed_verification` |
| `pricing_audit` | Large/repeated handbook read then correct fix | `success` |
| `long_running_check` | 40 s shell task interrupted by duration limit | `interrupted` |
| `budget_drain_task` | Multi-step task blocked by `max_requests=2` | `budget_exhausted` |
| `failing_tool_task` | Edit with unavailable anchor fails | `tool_failure` |

Each task snapshot includes prompt, fixture, acceptance command/expected code/timeout/required
changed paths, and the deterministic scripted-mock steps. No task mutates the original fixture; the
runner copies the fixture into a fresh disposable workspace per trial, supports task cancellation,
timeout/tree-kill, interruption and cleanup, and verifies fixture integrity on resume.

## Disposable per-trial execution

For every trial the runner:
1. Creates a clean disposable workspace by copying the pinned fixture (`run_dir/workspaces/<trial>`).
2. Captures the initial workspace state (relative path, sha256, size, tree digest).
3. Starts a private deterministic loopback scripted mock on a free port and an isolated
   `opencode serve` with its own config dir, `OPENCODE_DB`, XDG dirs, runtime dir and env
   (provider secrets stripped). Athelia modes install the runtime plugin and write an isolated
   `policy.json`; IEF modes additionally install the optional IEF plugin and telemetry path.
4. Creates a session with the configured provider/model/variant and prompts with the task text,
   monitoring duration/step/request/cost limits, auto-replying to permission asks when configured,
   and waiting for runtime verification/`task.finished` evidence.
5. On limit expiry sends `session.interrupt`, waits for settle, and kills the engine/mock/process
   tree; a trial-specific marker lets cleanup find orphaned interrupted shell children.
6. Captures final workspace state, computes changed files/diff against the fixture, runs the
   independent acceptance command in the workspace with a sanitized environment/timeout/tree-kill,
   and records post-acceptance workspace digest (notes if grading modified the workspace).
7. Normalizes task/model-step/tool-operation measurements, runtime journal/verification evidence,
   mock request metadata and IEF telemetry; writes sanitized artifacts and `trial.json` atomically.
8. Removes the disposable workspace by default (unless `--keep-workspaces` or retention enables it).

## Result storage (`athelia.lab.result.v1`)

```
<runs-dir>/<run-id>/
  run.json                 run schema athelia.lab.run.v1: experiment/suite snapshot, provenance,
                           config fingerprint, plan/trial keys, status, retention, engine version
  config/experiment.json   effective experiment snapshot (including CLI selection/overrides)
  config/suite.json        pinned suite snapshot
  workspaces/<trial>/      disposable workspace only when kept (removed by default)
  trials/<trial-id>/
    trial.json             athelia.lab.trial.v1 (task-level result, rewritten atomically)
    artifacts/             redacted journal.jsonl, recovery.json, state.json, ief.jsonl,
                           mock-requests.jsonl, serve-log.txt, mock-err.txt (as applicable)
  summary.json             athelia.lab.summary.v1 (aggregates, per-task, reproducibility, IEF)
  run.lock                 live-run guard; stale locks from dead processes are reclaimed on resume
```

Trial record includes:
- provenance: run/trial ids, trial key, task id/version/title, suite, fixture revision + digest,
  mode/harness/IEF components, config fingerprint, repetition, seed, started/completed/duration;
- `classification`: one of `success`, `failed_verification`, `interrupted`, `budget_exhausted`,
  `tool_failure`, `agent_error`, `infra_error`; `failure_category`: `none` / `agent` /
  `infrastructure` (infrastructure errors are recorded separately and never invalidate unrelated
  trials in the run);
- evaluation/acceptance criteria and per-criterion results, plus acceptance command/exit/timed_out/
  output tail;
- workspace initial/final snapshots, changed files/diff (capped), post-acceptance digest;
- model-step-level measurements (finish, model ref, cost, input/output/reasoning/cache tokens,
  usage totals), tool-operation-level measurements (tool, status, exit code, error, args hash/safe
  preview, output hash/chars, merged runtime journal op evidence), runtime usage ledger records,
  mock request metadata (no raw args), IEF events/summary;
- runtime verification evidence (task state, verification completed event, `executionCompleted`,
  `checksPassed`, `acceptanceSatisfied`, `acceptanceCriteria`) where applicable;
- `reproducibility_digest` (sha256 over deterministic semantic fields: task/version/fixture/mode/
  harness/IEF ids/seed, classification, acceptance, criteria, runtime verification fields, final
  workspace tree digest/changed paths, tool-op sequence with arg hashes, model step pattern;
  excludes timestamps, durations, run ids, cost/token counts and absolute paths).

Results are versioned and JSON/JSONL/CSV exportable; `summary.json` aggregates counts, failures,
cost/tokens/steps/tool ops/durations, per-task breakdowns, reproducibility consistency across
repetitions, and IEF saved chars/hints/effort decisions. `compare` emits a machine-readable
`athelia.lab.comparison.v1` with metrics, deltas and per-task side-by-side results.

## Resume semantics

`lab.py resume <run>` acquires the run lock (reclaiming stale locks), reads the stored config
snapshot from `run.json` (never reinterprets a possibly edited experiment file), validates fixture
integrity, skips trials with a valid terminal `trial.json` matching the stored trial key, quarantines
a corrupt/partial `trial.json` as `trials/<id>.corrupt-<timestamp>-...`, cleans leftover processes
and workspaces for incomplete trials, and executes only missing trials. A completed trial is never
re-executed or modified. An in-flight task is retried from a clean workspace (not resumed mid-turn).

## Example experiments (mock outcomes are laboratory validation only)

| File | Mode / components | Tasks | Demonstrates |
|---|---|---|---|
| `example-baseline-pricing.json` | baseline | `pricing_tax_fix`, `pricing_tax_wrong`, `failing_tool_task` | Existing OpenCode harness baseline |
| `example-runtime-pricing.json` | Athelia runtime, no IEF | same as baseline | Same tasks under Athelia runtime + independent verification; compare to baseline |
| `example-runtime-audit.json` | Athelia runtime, no IEF | `pricing_audit` | Reference run for IEF comparison |
| `example-runtime-audit-compacted.json` | Athelia + `tool_output_compaction` | `pricing_audit` | Individual IEF component; measurable input-token reduction in mock requests |
| `example-runtime-combined.json` | Athelia + all four components | `pricing_audit`, `failing_tool_task` | Combined IEF; dedup + compaction + adaptive effort + failure hint telemetry |
| `example-interrupted.json` | Athelia runtime, duration limit 4 s | `long_running_check` | Interrupted task, process-tree cancellation, cleanup |
| `example-budget-exhausted.json` | Athelia runtime, `max_requests=2` | `budget_drain_task` | Runtime pre-dispatch budget exhaustion |
| `example-reproducibility.json` | Athelia runtime, repetitions=2 | `pricing_tax_fix` | Reproducibility across repeated trials (`reproducibility_digest`, summary consistency) |


## Internal software engineering benchmark (ATH-ELIA-BENCH-01)

`benchmarks/` contains Athelia's versioned internal software engineering benchmark
(`athelia-internal-swe-bench@1.0.0`, machine-readable `benchmarks/manifest.json`, detailed
methodology `benchmarks/METHODOLOGY.md`), integrated with this laboratory through `bench-*` CLI
commands and `athelia_lab/benchmark.py`.

- **30 executable tasks, 5 per category**: A simple bug fixes, B multi-file engineering,
  C repository understanding (objectively graded structured JSON answers), D feature
  implementation, E debugging/testing, F advanced engineering (transactions, concurrency,
  persistence/recovery, performance under constraint, permission-limited multi-component request).
  Language ecosystems: Python (21), JavaScript/Node (5), Rust (2), Java (1), C (1); Go is not
  installed and not used.
- **Profiles**: `smoke` (6 tasks, one per category, fast development/CI), `standard` (18 tasks,
  three per category, architecture/harness comparisons), `extended` (30 tasks, deeper future
  experiments). Profiles are nested. 30 tasks do **not** support claims of statistical
  significance; offline scripted-mock outcomes validate pipeline mechanics only, never real model
  intelligence.
- **Required special conditions** are represented across tasks: distracting irrelevant files,
  similar filenames, ambiguous request requiring clarification (`B05`), existing user WIP changes
  (`A01`, `B03`, `C01`, `F05`), configuration-dependent behavior (`A02`, `B02`, `C02`, `D02`),
  no-change-needed (`A05`), permission-limited refusal (`F05`), test-tampering detection (`E01`),
  structured-answer repository understanding (`C01`–`C05`).
- **Each task manifest entry** includes unique ID, natural-language request, difficulty, starting
  repository + initial content fingerprint (`sha256:` tree digest), expected behavior, allowed
  operations/tool permissions, verification procedure, hidden acceptance checks, regression checks,
  timeout, evaluation rubric, failure classification, protected known-good reference solution, and
  negative controls.
- **Protected evaluation data**: hidden checks live in `benchmarks/checks/<task>/` outside agent
  workspaces; `checks/_runner.py` verifies its own hash and all check-script hashes against the
  manifest before running any check, and runs them in separate processes with a clean environment.
  Reference solutions (`benchmarks/reference/`) and negative controls (`benchmarks/negative/`) are
  never copied into fixtures/workspaces/prompts/lab suite snapshots and are used only by the
  validator. Intermediate and final workspace state is verified by tree digest for no-change,
  clarification, refusal and understanding tasks.
- **Automated validation** (`lab.py bench-validate`): verifies manifest/structure/profile
  invariants; fixture fingerprints and lab suite consistency; hidden/reference/negative/mock hashes;
  original defective fixtures fail hidden checks; reference solutions pass hidden acceptance +
  regression checks without modifying the workspace; every negative control fails (incomplete,
  hardcoded, test-tamper, wrong-answer/wrong-outcome); protected files/fixtures remain unchanged
  after validation. `bench-run` drives each task through a generated task-specific lab experiment
  using the existing engine runner and records an aggregate `athelia.bench.run.v1` result with
  per-task hidden/regression results, expected outcome, rubric and failure classification.

## Inference telemetry, cost accounting and unit economics (ATH-ELIA-ECON-01)

Offline only, `$0` live inference/spend. See `economics/FORMULAS.md` for complete formulas,
definitions, data-classification vocabulary and interpretation. All prices/scenarios bundled here
are **synthetic fixtures/unverified assumptions**, never provider quotes, offers or commercial
commitments.

**Runtime plugin telemetry v0.2.0 (additive, no behavior redesign):** `athelia-runtime.js` emits
`inference.request.{started,first_token,completed,failed}` journal events alongside the existing
`usage.step` ledger. Each physical attempt (`physicalAttemptId = <logicalStepId>#attempt<n>`) carries
provider/route/model/revision/reasoning config from lab policy `telemetry` metadata, fresh/cached/
cache-write/output/reasoning/total tokens (non-overlapping), TTFT from the engine's
`session.step.first-token` event, total latency, generation throughput, finish reason, retry count
and error classification/status from the retry hook. Tool op events are enriched with `toolClass`,
input bytes/chars, files accessed/changed, permission interruption and output bytes/chars. Provider
request IDs and provider-billed cost are unavailable in the engine event stream (explicit `null` +
unavailable status); the engine-computed cost is recorded separately as `costEngineUsd`. Lab
auto-approval permission decisions are marked `automated: true`,
`automationSource: "athelia-lab-scripted-policy"` so human intervention is measured truthfully.

**Pricing registry (data separate from calculator):** JSON registries in `economics/pricing/`:
- `lab-mock-synthetic-v1.json` — `synthetic_fixture` rate card matching the offline mock model rates
  (fresh $1/M, cached $0.10/M, cache-write $1.25/M, output $2/M, reasoning at output rate) used to
  reconcile independent costs with engine costs.
- `synthetic-test-v1.json` — `synthetic_fixture` and `unverified_assumption` entries exercising
  cached/cache-write, reasoning billing modes (`output_rate`, `separate_rate`, `included_in_output`,
  `not_billed`), long-context rate overrides, volume tiers, peak/off-peak time-of-day multipliers,
  provider fees, discounts/promotions, currency mismatch and effective dates. Every entry reports
  `status` and `price_verified` (only `verified` would be true; no live provider price is claimed).

**Analyzer (`econ-analyze`):** loads lab run directories (`run.json`, trials, retained journal
telemetry) and/or benchmark aggregate JSON (`athelia.bench.run.v1`), producing:
- request records (`athelia.econ.request_telemetry.v1`): provider, route, model+revision, reasoning
  config, request ID (unavailable), logical step ID, physical attempt ID, canonical tokens, provider-
  reported cost (unavailable), engine cost, independently calculated cost + pricing version, cost
  reconciliation, TTFT, total latency, throughput, finish reason, error classification, retry count,
  cache info; legacy/baseline runs without v0.2.0 events fall back to `usage.step`/`model_steps`
  records with explicit unavailable timing/retry fields.
- tool records (`athelia.econ.tool_telemetry.v1`): name/class, duration, input/output sizes,
  estimated context contribution (`ceil(output_chars/4)` heuristic, labelled estimate), repeated
  reads, duplicate searches, failures/repeated failures, permission interruptions, files
  accessed/changed, verification operations, and local execution clearly separated from inference
  cost.
- task records (`athelia.econ.task_telemetry.v1`) and aggregates: cost per submitted/attempted/
  verified-success task, total spend including failures, requests/tokens/tool counts per task,
  verification and total latency, failure/recovery rates, human intervention rate, effective cache
  hit rate, and `cost_per_verified_outcome = total_included_expenditure / independently_verified_successes`
  (explicit `undefined` at zero verified successes).
- statistics: n/mean/median/p75/p90/p95/max, deterministic bootstrap 95% intervals for means
  (unavailable for n<2), Wilson intervals for success rates, group comparisons by task class,
  provider, model, architecture and experiment version with sample counts and small-sample caveats.
- exports: analysis JSON, record-level JSONL, CSV directory (`requests.csv`, `tools.csv`,
  `tasks.csv`), and local Markdown report.

**Simulator (`econ-simulate`):** synthetic scenario `economics/scenarios/synthetic-subscription-scenarios-v1.json`
with Student/Pro/Developer/Max plans, configurable price/currency/taxes/payment fees/inference
allocation/infrastructure overhead/reserve/target contribution margin; 60% and 70% allocation
scenarios simulated separately; IEF savings 0–80% applied **exactly once** to effective inference
cost per task; supported task/token/request volumes, zero-margin and target-margin break-even,
downside cases (cache degradation, token inflation, retry storm, combined stress), subscriber
portfolio projections, and aspirational 12B-tokens/month feasibility reporting required effective
blended price per million tokens, required provider price before IEF savings, and the required cache
hit share of input tokens (infeasible combinations reported explicitly; target never assumed
achievable). All simulation outputs are labelled synthetic projections, never measured economics.

**Tests:** `tests/test_lab_economics.py` covers pricing validation/cost semantics/token double-count
guards, request/tool/task telemetry including retry/failure/unavailable states, zero-success
undefined behavior, stats/comparisons, simulator math/savings-once/downside/12B feasibility, CLI
exports, and a real offline lab run analyzed end-to-end (plugin v0.2.0 telemetry reconciliation).

## Readiness for separately authorized live provider qualification

The laboratory is structurally ready for real provider qualification without redesign:
versioned experiment/config/fixture pins, isolated disposable workspaces, identical tasks/grading
across baseline/runtime/IEF modes, per-step/per-tool accounting, infrastructure-vs-agent failure
separation, resume/compare/export, and an `openai-compatible` provider definition with explicit
pricing/context fields. In this build all live execution is **blocked by default and not exercised**:
- `--offline-mock` conflicts with non-mock providers; example experiments are mock-only;
- live providers require `ATHELIA_LAB_ALLOW_LIVE=1` plus the configured credential env var, and
  credentials are injected through `{env:VAR}` placeholders, never stored;
- `tests/test_lab_unit.py` verifies the schema, the default refusal, missing-credential refusal,
  and that provider configs contain only the env placeholder when the gate is open, using a
  non-network `.invalid` endpoint (no live call is made).
Before a real qualification run the operator must separately authorize the budget/provider, set
the credential env var, create a `openai-compatible` experiment with truthful model revision,
context limit and cost rates, and confirm fixture/task pins. No live inference or expenditure was
performed during this assignment.

## Safety and honest limitations

- **Offline by default:** this build performs no live provider calls; `--offline-mock` is accepted
  explicitly and offline examples only talk to `127.0.0.1` loopback. No paid services/accounts or
  external messages are used. The live openai-compatible path is schema-ready and gate-protected,
  but unverified against a real provider tonight by assignment.
- **Mock evidence scope:** scripted-mock outcomes only validate laboratory mechanics. They are not
  evidence of real model intelligence, provider quality or real economics.
- **IEF scope:** the IEF components (legacy LAB-01 plus ATH-ELIA-IEF-01 context accounting, file
  cache, tool output reduction, context deduplication, prefix cache optimization and structured
  task memory) are experimental hook transformations for laboratory evaluation only; default
  Athelia runtime behaviour (prompts/context/tools/providers) is unchanged and IEF stays disabled
  outside explicitly configured experiments. Estimated tokens are heuristic chars/4 estimates,
  provider-confirmed usage is reported separately, and no provider cache hits or real inference
  savings are claimed from offline scripted-mock measurements.
- **Isolation:** each trial has a fresh workspace, engine config/DB/runtime dir and processes, but
  the runtime provides tool-level boundaries, not an OS sandbox; approved shell code in a trial
  retains host-user authority. Trials should still run on a controlled development machine/CI
  runner.
- **Cost/limits:** runtime cost ceilings are estimated reservation-based local refusals; one
  in-flight step can overshoot before actual usage settles. Baseline lab limits are enforced by
  polling and can also overshoot within a step.
- **Resume granularity:** incomplete trials restart cleanly; partial model turns are not checkpointed.
- **Engine coupling:** verified against `@opencode/cli` 2.4.2 and the Athelia runtime plugin in this
  repository; engine/plugin version changes should be recorded as new harness revisions.
