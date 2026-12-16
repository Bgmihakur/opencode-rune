# Athelia IEF Experimental Components (ATH-ELIA-IEF-01 context + ATH-ELIA-IEF-02 execution)

## IEF-01.1 architectural corrections (Phase 2.2, offline)

Phase 2.2 corrects the two principal causes of the Phase 2.1 Flask-4992 regression and the
experiment mistakes documented in the Phase 2.1 results report:

- **Source preservation:** `tool_output_reduction.preserve_source_reads` (default `true`) keeps
  explicitly requested source-code read ranges complete within `source_max_chars=32000` /
  `source_max_lines=2000`. Oversized source reads use line-aware sequential chunks with explicit
  continuation offsets/limits and evidence, never blind head/tail removal of the edit target.
  Regression fixture: `ief/fixtures/flask-4992-config-four-reads.json` reproduces all four observed
  `src/flask/config.py` read attempts.
- **Automatic recovery:** an explicit read overlapping a previously omitted range bypasses the
  destructive transformation after workspace authorization and unchanged revision verification;
  changed revisions/outside-workspace paths invalidate recovery. Revision-file cache only reuses
  content whose delivered context was not reduced.
- **Local-first structured memory:** mutable task state is never injected into the system prompt on
  normal requests. Locally maintained state preserves the full original user objective, separates
  observed tool data from user instructions, avoids misclassifying errors as constraints and
  reconciles resolved/stale failures. Memory is transmitted only when a measurable reconstruction
  predicate finds the original objective missing from context (e.g. after compaction), via a
  trailing assistant message explicitly labelled observed data—not instructions.
- **Complete cache-prefix metrics:** `prefix.stats` measures the complete serialized request prefix
  including all system sections (dynamic included), tools and messages; separates exact byte-prefix
  retention, estimated token-prefix retention and provider-reported cache utilization (unavailable
  in the hook, joined from provider telemetry separately). System/tool reordering is opt-in and off
  by default.
- **Revision-aware cache:** read-only shell inspection (`Get-Content`, PowerShell pipelines, etc.)
  no longer broadly invalidates entries; unknown/mutating shell effects revalidate current file
  fingerprints instead of unconditional invalidation; authorized cached content is reused when the
  revision is demonstrably unchanged.
- **Adaptive activation:** `adaptive_optimization_controller` mode `zero_intervention` disables all
  controlled transforms, memory injection, legacy transforms and retrieval-tool schema
  registration. `tool_output_reduction.retrieval_tool` defaults to `false` (explicit opt-in only).
- **Offline counterfactual replay:** `athelia_lab.phase22` replays Phase 2.1 traces to compare B,
  C, C1 (safe reduction only), C2 (local-only memory), C3 (corrected cache-preserving IEF-01.1) and
  C4 (adaptive zero-intervention) without paid inference; it does not predict future model
  decisions or genuine provider cache hits.
- **Benchmark preparation:** suite `athelia-real-bench@1.1.0` pairs Flask #4992 with multi-file
  Flask #4642 (SWE-bench full genuine historical instance), both with protected-test-reset hidden
  runners, gold/negative controls and candidate-test mutation checks; four arms A/B/C3/C4 and a
  4×4 Latin-square 32-trial counterbalanced execution order are prepared offline. No paid calls are
  authorized by preparation.

The original Phase 2.1 artifacts and reports are preserved unchanged. Earlier component notes below
describe the historical IEF-01 implementation; where they conflict with this IEF-01.1 section, this
section governs current behavior.

## ATH-ELIA-IEF-02 execution intelligence (experimental, lab-only, independently toggleable)

Continued as six independently toggleable components in the same opt-in lab plugin: five execution
components plus an adaptive activation controller. All are default-off, never installed by the
desktop app, and introduce no hidden model calls or replay of side effects.

| Component | Priority | Behavior | Safety boundaries |
|---|---|---|---|
| `execution_task_manager` | P0 | Tracks deterministic observed phase (`discovery`/`implementation`/`verification`/`recovery`/`verified_pending_final`), tool/verification state; injects compact state only when needed | State comes only from observed tool/status/exit-code events; no synthesized success evidence |
| `execution_loop_prevention` | P0 | Suppresses only redundant identical `read` results when current file revision hash and mutation epoch are verified unchanged; warns on repeated identical failures | Never suppresses changed file content, edits, shell/other side-effecting calls, or ambiguous outcomes; never replays |
| `execution_verification_guard` | P0 | Tracks observed verification command exit codes; marks verification stale after changes; injects reminder when stale/failed/not run | Passed requires observed exit code 0 and no tool failure; never weakens verification requirements or fabricates pass |
| `execution_failure_recovery` | P1 | Deterministically classifies observed failures (missing anchor, file not found, test/command failure, permission, timeout, syntax) and queues concise guidance injected once | Guidance only; never blocks/retries/replays calls or modifies args; no hidden model calls |
| `execution_effort_allocation` | P1 | Chooses reasoning effort from observed phase/failure/verification state | Explicit pre-existing user/request reasoning effort is respected by default (`respect_explicit_effort: true`); `lock_effort` skips all changes |
| `adaptive_optimization_controller` | founder requirement | Evaluates current context consumption, duplicate content, expected reduction, overhead estimate, file revision freshness, task complexity and remaining request budget; allows/disallows each controlled optimization per request/tool call and logs every decision with metrics/evidence/expected savings/overhead. `mode: "zero_intervention"` disables all controlled interventions as a baseline | Controlled targets: `tool_output_reduction`, `revision_file_cache`, `context_deduplication`, `structured_task_memory`, `execution_task_manager`, `execution_loop_prevention`, `execution_failure_recovery`, `execution_verification_guard`, `execution_effort_allocation`; all decisions visible in `adaptive_controller.decision` events |

**Prefix preservation is a first-class IEF requirement** (founder/Codex reviewer direction,
2026-12-16): optimizations must keep the static system/tools/base prefix byte-identical and place
dynamic task state only in a trailing block. Offline synthetic stress showed strict byte-prefix
retention 1.0000 for stable prefix + dynamic tail vs 0.1192 when dynamic state enters the first
system block; any optimization that invalidates the static prefix violates this requirement and must
remain disabled until genuine provider-confirmed cache evidence exists. Provider-reported cache
hits still require live qualification/wallet evidence; no synthetic cache claim is treated as real.

Example configs: `experiments/example-ief02-execution.json`, `example-ief02-adaptive.json`,
`example-ief02-adaptive-zero.json` (zero-intervention baseline). Selftests:
`node runtime/athelia/lab/ief/ief02_selftest.mjs` (7/7 groups, including zero-intervention on a
small simple task). All IEF remains disabled in
production/default paths; no IEF-02 live experiment before genuine baseline and IEF-01 comparison.

---

# ATH-ELIA-IEF-01 Experimental Context Intelligence Components

Experimental, opt-in context intelligence engine implemented as real OpenCode 2.4.2 plugin hooks in
`athelia-ief.js`. **IEF is not part of the default Athelia runtime path and is never installed by
the desktop app.** The laboratory copies `athelia-ief.js` into an isolated per-trial engine config
only when an experiment explicitly enables components. The existing baseline (`harness: "opencode"`)
and runtime-with-IEF-disabled (`harness: "athelia"`, `ief_components: []`) remain unchanged and
available.

**Evidence scope:** all bundled runs are offline loopback scripted-mock runs (`$0` live
inference/spend). Offline context reductions, estimated token differences, prefix stability,
duplicate-retrieval reduction and hook overhead are **offline measurements only** — they are not
real model inference savings, provider cache hits or quality improvement evidence. The 30–50%
aspirational savings target must be established through future separately authorized model
experiments; no arbitrary percentage is optimized at the expense of correctness.

## Feature flags (independently enable/disable each component)

Each component is individually enableable/disablable per experiment. Two equivalent declarative
forms can be combined:

```json
{
  "ief_components": [
    {"id": "context_accounting", "params": {"tokenizer": "auto"}},
    {"id": "revision_file_cache", "params": {}},
    {"id": "tool_output_reduction", "params": {"max_chars": 1200, "max_lines": 48, "evidence": true, "retrieval_tool": true}},
    {"id": "context_deduplication", "params": {"min_chars": 200, "preserve_verification": true, "preserve_failures": true}},
    {"id": "prefix_cache_optimization", "params": {"canonical_tools_order": false}}
  ],
  "ief_feature_flags": {"structured_task_memory": true}
}
```

- `ief_components` entry (id string or `{id, params}`) enables that component with validated params.
- `ief_feature_flags` maps component ids to booleans: `true` enables defaults, `false` explicitly
  disables; a component listed in `ief_components` but `false` in flags fails closed as a conflict.
- `harness: "opencode"` baseline rejects all enabled IEF components/flags.
- `lab.py list-components` lists all components and defaults. Example configurations:
  `experiments/example-ief-{accounting,file-cache,tool-reduction,dedup,prefix,task-memory,combined}.json`.

The legacy LAB-01 components (`tool_output_compaction`, `observation_dedup`, `adaptive_effort`,
`failure_hint`) remain available and behavior-compatible. When legacy `tool_output_compaction` is
combined with the new `tool_output_reduction`, the evidence-backed reducer runs first and legacy
compaction is skipped for outputs already transformed by the new reducer or revision cache, so
explicit markers, evidence references and retrieval are never pre-empted (legacy-only behavior is
unchanged). Optional `provider_routing` in `experiments/example-ief-routed-simulated.json` enables
clearly labelled **simulated offline** routing decisions inside the scripted mock only; it is not
real provider routing or billing.

## Components

### 1. `context_accounting`

Tracks context consumption across 11 categories: `system_instructions`, `tool_definitions`,
`user_requests`, `conversation_history`, `file_content`, `search_results`, `shell_output`,
`patches`, `verification_evidence`, `generated_summaries`, `other_metadata`.

- Emits `context.accounting` per request with raw and final category chars/tokens/items and
  `token_kind: "estimated_not_provider_confirmed"`.
- Tokenization: if the host exposes a model-compatible tokenizer adapter
  (`globalThis.__ATHELIA_IEF_TOKENIZER__(text)`), it is used and labelled
  `model_compatible_tokenizer_adapter`. OpenCode 2.4.2 context hooks do not expose a model
  tokenizer, so the deterministic fallback `heuristic_ceil_chars_div_4` is used and clearly labelled
  as an estimate.
- Provider-confirmed usage is recorded separately by the engine usage ledger / inference telemetry
  and by `ief-compare` (`provider_confirmed_mock_input_tokens_*`); it is never conflated with the
  estimate. `provider_confirmed_tokens` inside the context-hook event is explicitly `null` /
  `unavailable_in_context_hook`.
- Params: `tokenizer` (`auto` | `heuristic_v1`, default `auto`).

### 2. `revision_file_cache`

Workspace-scoped file knowledge cache (`FileKnowledgeCache`) with canonical path (realpath,
path-traversal rejection), content revision fingerprint (`sha256` + bytes + mtime), loaded line
ranges with content/result hashes and metadata.

- On successful `read`: records canonical path, revision, range (from read input/header), result
  hash. If the same file/range/revision/content is read again, the second tool result is replaced by
  an explicit cache-reference marker identifying the earlier call and revision — avoiding duplicate
  content injection into context. The fresh read still executes locally to verify the current file
  revision because OpenCode `tool.execute.before` cannot return a synthetic result; local disk reads
  do not consume inference tokens.
- Invalidation: mutation tools (`edit`, `write`, `patch`, `multiedit`, `apply_patch`,
  `notebook_edit`) invalidate paths before and after execution (unknown paths invalidate all);
  shell commands are treated conservatively as potentially mutating/uncertain state unless a
  read-only whitelist matches; cached entries are revalidated against current filesystem
  fingerprints on each context assembly and on lookups. Missing/unreadable files and external
  modifications invalidate entries with `revision_changed` / `external_modification` events.
- Never serves stale content silently: cache markers are replaced/rehydrated only after verifying
  the current file revision hash equals the marker/entry revision; if the earlier message is gone
  after compaction and the revision changed/content was evicted, the marker is replaced with an
  explicit `[ief: revision_file_cache reference unavailable; ... re-read required]` marker and
  `file_cache.reference_unavailable` is logged.
- Failures (`read` error) are never cached. Events: `file_cache.read`, `file_cache.invalidated`,
  `file_cache.revalidation`, `file_cache.rehydrated`, `file_cache.reference_unavailable`.
- Params: `min_chars` (120), `max_entries` (256), `max_cached_bytes` (4194304).

### 3. `tool_output_reduction`

Deterministic strategy-based reduction selected from the tool, input command and content:

| Strategy | Applied to | Preserves |
|---|---|---|
| `terminal_output` | shell output | command, exit code, first/last errors, locations, summaries, head/tail context, repeated-line collapse |
| `test_output` | verification commands | test summaries (`Ran N tests`, `OK`, `FAILED (failures=...)`), failure headers, tracebacks/assertions, locations, exit code; repetitive pass lines counted/omitted |
| `search_results` | grep/web search | round-robin matches across every file, match counts/omitted counts, file summary |
| `file_listing` | glob | head/tail entries, omitted count, top-level entry summary |
| `file_content` | read | read header, head/tail line-numbered content, omitted line range, evidence retrieval hint |
| `diff` | edit/write/patch or diff text | all diff/hunk headers, changed file list, bounded added/removed lines, omitted counts |
| `repeated_log` | repeated consecutive log lines | first occurrence + explicit collapse marker with count |

- Only applies when it actually saves space (or compacts test output); never returns negative
  savings. Already-marked IEF output is not re-reduced.
- Explicit truncation marker on every reduction:
  `[ief: tool_output_reduction strategy=... truncated; original_chars=... original_lines=...
  kept_lines=... omitted_lines=...; preserved={...}; evidence_ref=...; evidence_sha256=...
  evidence_bytes=...; retrieval=call ief_evidence_get ...]`.
- Full original output is written locally to `ATHELIA_LAB_IEF_EVIDENCE_DIR` and persisted by the lab
  runner into trial artifacts `ief-evidence/<callID>.txt` (redacted, bounded) so authorized full
  evidence remains available locally. Missing/too-large evidence is reported explicitly.
- On-demand retrieval: when enabled, the plugin registers the read-only `ief_evidence_get` tool
  (`ref`, optional `start_line`, `end_line`, `max_chars`) restricted to a single safe filename under
  the local evidence store; `lab.py ief-evidence <run> <trial> <ref>` also retrieves persisted
  evidence locally for operators. Retrieval calls log `evidence.retrieved`.
- Params: `max_chars` (1600), `max_lines` (60), `head_lines` (12), `tail_lines` (12), `min_chars`
  (200), `dedupe_repeated_lines` (true), `evidence` (true), `evidence_max_bytes` (2000000),
  `retrieval_tool` (true).

### 4. `context_deduplication`

Identifies repeated tool observations at safe semantic boundaries and replaces later duplicates with
a compact reference marker.

- Dedupe key: `tool + canonical inputs + exact output hash`; only when the earlier occurrence is
  still present in context, input is known, output is not already an IEF marker and is above
  `min_chars`.
- Explicitly preserves (skips + logs `context.dedup.skipped` with reason):
  verification evidence (`verification_evidence_preserved`), outputs containing errors/failures
  (`failure_evidence_preserved`), unknown inputs (`tool_input_unknown_preserve_observation`), small
  outputs, different tools, different inputs (even if output strings match), and user/assistant/
  system/policy text (never modified).
- Tool-call protocol consistency is preserved: only the `tool-result` content is replaced; message
  roles/ids/names/ids remain; assistant tool-call and matching tool-result parts remain paired.
- Dedup re-runs each time context is assembled, so logs contain per-request applications with
  `requestIndex`. They are not summed as independent savings; `ief-compare` reports unique duplicate
  calls and max chars elided in a single request.
- Events: `context.dedup`, `context.dedup.skipped`.
- Params: `min_chars` (200), `preserve_verification` (true), `preserve_failures` (true).

### 5. `prefix_cache_optimization`

Investigates the actual request assembly path (`session.context` hook: system parts, tool
definitions, messages), separates stable base system/tools from trailing dynamic IEF content, and
measures byte-identical prefix retention.

- Reorders only IEF dynamic system parts (`<athelia_ief_task_memory...`, `IEF failure_hint:`) to the
  trailing position while preserving base system part order (instruction hierarchy preserved);
  optional deterministic alphabetical tools ordering (`canonical_tools_order`, default false).
- Canonical deterministic serialization (sorted-key JSON) is used for measurements; plugin emits
  `prefix.stats` per request with stable-base/tools/messages hashes, previous→current message
  prefix LCP chars, retention ratio, and `provider_cache_hit: {status:"unavailable", value:null}`.
- The scripted mock also records content-free wire request sizes/hashes (`static_prefix_sha256`,
  `system_sha256`, `tools_sha256`, `message_hashes`, `message_sizes`, `context_chars`, ...), so
  `ief-compare` measures prefix retention across successive requests for baseline and IEF runs
  alike.
- **Provider cache hits are never reported without provider evidence.** Offline mock `cached_tokens`
  are synthetic scripted-mock usage and labelled separately; provider-cache-hit claim status is
  `not_reported` / `unavailable`.
- Params: `canonical_tools_order` (false).

### 6. `structured_task_memory`

Compact, revision-aware task-state representation rendered into a trailing system block
(`<athelia_ief_task_memory version="1" observed_facts_first="true">`) with deterministic ordering
and `max_chars` budget:

- objective, user constraints, relevant files (with observed revision), established facts, applied
  changes, remaining work (derived from observed state), verification status, unresolved failures,
  evidence references, important decisions, model interpretations.
- **Observed facts vs model-generated interpretations:** every observed item carries `observed:true`
  and `source` starting with `observed_*`; assistant interpretations are isolated in
  `model_interpretations` with `observed:false`, `source:"model_generated"`, rendered under
  "NOT observed facts; model-generated". Observed facts are never overwritten by interpretations.
- User instructions always preserved: explicit constraint sentences are extracted; if none match
  keywords, the user request itself is retained as an observed requirement.
- Tool observations update files/applied changes/verification status/unresolved failures/evidence
  refs; a passing verification resolves matching unresolved failures; workspace changes make a
  previously observed verification stale (`stale_after_changes`).
- Compaction survival: state lives in plugin session state, a `session.hook("compaction")` handler
  injects the rendered memory into the compaction context and logs
  `task_memory.compaction_preserved`, and subsequent `session.context` requests re-inject the
  retained memory even when the original messages were removed by compaction. Snapshots are logged
  (`task_memory.snapshot`).
- Budget trimming drops lowest-priority sections first (interpretations, facts, refs, files,
  changes, decisions) while prioritizing objective/user constraints/verification/failures, with an
  explicit truncation marker if still over budget.
- Params: `max_chars` (1800), `include_model_interpretations` (true).

### 7. Experimental comparison (`ief-compare` / `ief-compare` report)

`runtime/athelia/lab/athelia_lab/ief_analysis.py` consumes lab run directories and/or benchmark
aggregate JSON files (`athelia.bench.run.v1`) and reports:

- Raw/reduced context size (wire context chars, plugin context-hook raw→final sizes)
- Estimated token difference (heuristic chars/4; labelled offline estimate) **and separately**
  provider-confirmed mock usage token difference (scripted-mock provider usage, offline)
- Prefix stability (wire byte-identical static prefix retention, message-prefix retention LCP ratio,
  plugin canonical prefix stats; provider cache hit never claimed)
- Duplicate retrieval reduction (file cache hits/misses/invalidations, marker elisions, context
  dedup unique calls/max elided chars per request, repeated read operations, legacy dedup)
- Information preservation (trial acceptance/verification outcomes, acceptance regressions vs
  baseline, preserved error lines/exit codes/locations, dedup preserved meaningful repeats, evidence
  refs backed by artifacts, task memory observed/inferred separation)
- Additional CPU/memory overhead (plugin hook `processingMs` total/mean/max, shared engine-process
  RSS/heap samples, cache entries/bytes, telemetry/evidence artifact bytes; baseline plugin overhead
  is unavailable/not applicable rather than zero)
- Changes to tool-result availability (truncation markers, evidence artifacts persisted, retrieval
  tool registered/calls/chars)
- Component telemetry breakdowns (context accounting categories, reduction by strategy, cache,
  dedup, prefix, task memory, legacy components)

Benchmark laboratory integration: `lab.py bench-run --profile smoke --offline-mock --ief-component
context_accounting --ief-component tool_output_reduction ...` runs generated task-specific lab
experiments with the same IEF plugin; `ief-compare` also accepts benchmark aggregate JSON inputs
(resolving per-task lab runs when retained).

## Adversarial correctness and component-level tests

- `ief_selftest.mjs` (Node, invoked by `tests/test_lab_ief.py`): 15 test groups covering all 11
  accounting categories and tokenizer adapter labelling; file cache canonical/distinct similar
  paths, ranges, hits, external modification/staleness, rehydration fail-closed on changed files or
  eviction, traversal rejection; tool reduction for terminal/test/search/listing/read/diff/repeated
  logs with long failures preserving first/last errors, exit codes, locations and explicit markers;
  no-op/negative-savings cases; context dedup preserving verification/failure/different-input/
  different-tool/already-marked/small outputs and tool-call pairing; prefix stable-base/dynamic-tail
  separation and deterministic serialization; task memory observed-vs-inferred separation,
  compaction survival, budget trimming; changed-file/marker/task-memory adversarial consistency.
- `tests/test_lab_ief.py`: config/feature-flag validation, example validation, selftest execution,
  comparison analysis/synthetic fixtures, CLI compare/evidence retrieval/traversal protection, plus
  real offline engine integration tests: baseline vs combined context + dedup runs (wire reduction,
  accounting, cache hit, reduction evidence, task memory, comparison preservation), on-demand
  `ief_evidence_get` retrieval tool end-to-end, and real `/compact` compaction endpoint proving task
  memory survives and is re-injected.

## Commands

```powershell
# Run component/adversarial selftests
node runtime/athelia/lab/ief/ief_selftest.mjs

# Run example experiments (offline mock only)
python runtime/athelia/lab/lab.py run example-ief-combined --offline-mock --runs-dir .lab-runs --run-id ief-combined
python runtime/athelia/lab/lab.py run example-runtime-audit --offline-mock --runs-dir .lab-runs --run-id baseline-audit
python runtime/athelia/lab/lab.py run example-ief-dedup --offline-mock --runs-dir .lab-runs --run-id ief-dedup

# Compare baseline vs variants and write JSON/Markdown
python runtime/athelia/lab/lab.py ief-compare baseline-audit ief-combined ief-dedup --runs-dir .lab-runs --out-json ief-compare.json --out-md ief-compare.md

# Retrieve persisted full local evidence for a truncated tool result
python runtime/athelia/lab/lab.py ief-evidence ief-combined t000-pricing_audit-r1 ief-evidence/call_chatcmpl-scripted1_1.txt --runs-dir .lab-runs --start-line 1 --end-line 20

# Benchmark integration with IEF components
python runtime/athelia/lab/lab.py bench-run --profile smoke --offline-mock --ief-component context_accounting --ief-component tool_output_reduction --runs-dir .lab-runs

# Tests
python runtime/athelia/lab/run_tests.py --unit-only
python runtime/athelia/lab/run_tests.py
```

## Limitations

- Offline scripted mock only; no real inference, real tokenizer or provider cache-hit evidence.
- The plugin hook API cannot short-circuit a read result before execution; the revision cache avoids
  duplicate context injection and verifies current revisions via fresh reads rather than suppressing
  local disk reads. Local file reads do not consume inference tokens.
- Estimated tokens (`ceil(chars/4)`) are heuristic; provider-confirmed mock usage is the
  scripted-mock provider API's returned counters, not real provider billing/tokenization.
- Tool context contribution/estimation and prefix retention are local measurements; no claim of real
  provider prompt-cache hits or real inference savings/quality improvement is made.
- Scripted-mock trajectories are deterministic single runs; they verify component mechanics and
  safety properties, not statistical performance.
- IEF remains disabled by default everywhere outside explicitly configured laboratory experiments;
  the desktop/runtime default path is unchanged.
