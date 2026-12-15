# Athelia Internal Software Engineering Benchmark — Methodology

Version: `athelia-internal-swe-bench@1.0.0` (manifest schema `athelia.bench.manifest.v1`)
Parent laboratory: ATH-ELIA-LAB-01 (`runtime/athelia/lab/`)
Constraint: offline deterministic validation only; no genuine inference, provider payments or
third-party service registration were used for this benchmark. Scripted-mock results validate the
benchmark/lab pipeline and **never** count as evidence of real model intelligence.

## 1. Purpose and scope

The benchmark measures **independently verified engineering outcomes** of coding agents, model
providers, harness architectures and IEF optimizations under realistic development conditions:
repository comprehension, bug fixing, multi-file changes, feature implementation, debugging and
advanced engineering with compatibility, persistence, concurrency and performance constraints.

Deliberately small, self-contained fixtures are preferred over artificially large repositories so
tasks remain deterministic, fast, inspectable and reproducible across providers. The suite has
**30 tasks** (six categories × five) — enough for descriptive architecture comparisons and pipeline
validation, **not** enough to justify claims of statistical significance. Reports must state sample
sizes, repetitions and variance and avoid significance claims from 30 single-run tasks.

## 2. Task taxonomy and profiles

| Category | Focus | Tasks |
|---|---|---|
| A — Simple bug fixes | pricing rounding, config fallback, JS boundary conditions, timezone handling, input-validation already correct (no-change) | 5 |
| B — Multi-file engineering | API contract currency field, JS config propagation, data-model priority migration, shared validation refactor, ambiguous validation consolidation (clarification) | 5 |
| C — Repository understanding | request trace, config application point, JS dependency graph, incorrect timezone assumption, correct stage-hook implementation point — objectively graded structured JSON answers | 5 |
| D — Feature implementation | offset pagination, validated config option, JS combined filtering, CSV export, Rust backward-compatible format extension | 5 |
| E — Debugging/testing | failing inventory tests (test tampering detected), inconsistent cart state, Rust rounding transformation, JS async queue/concurrency, importer error handling | 5 |
| F — Advanced engineering | SQLite transaction consistency, Java concurrent counter, journal persistence/recovery, C dedup performance optimization, multi-component migration under read-only permissions (refusal) | 5 |

Languages: Python 21, JavaScript 5, Rust 2, Java 1, C 1. Toolchains validated in this environment:
Python 3.13.17, Node v26.13.0, rustc 1.100.1 (shim default), javac/java 17.0.21, gcc 16.2.0. Go is
not installed and not used; bash is not installed and no task depends on it. Hidden checks report a
clear toolchain-unavailable failure if a required compiler/interpreter is missing on another host;
the manifest records toolchain expectations and limitations.

Profiles (`manifest.json → profiles`):
- **smoke (6 tasks)**: one representative task per category: A01, B01, C01, D01, E01, F01. Fast
  development/pipeline validation (recommended repetitions 1).
- **standard (18 tasks)**: three per category: A01-A03, B01-B03, C01-C03, D01-D03, E01, E02, E04,
  F01-F03. Architecture/harness comparisons; descriptive only, not statistically powered
  (recommended repetitions 1 for smoke checks; higher repetitions for cautious comparisons).
- **extended (30 tasks)**: all tasks including ambiguity, no-change, permission-refusal,
  test-tampering and all cross-language cases (recommended repetitions 2 for future experiments).

Profiles are nested: `smoke ⊂ standard ⊂ extended`.

## 3. Task definition contract

Every task in `manifest.json` contains:
- `id` (unique, category-prefixed), `category`/`category_name`, `title`, `difficulty`
  (`easy`/`medium`/`hard`), `language`, `special_conditions`;
- `request`: natural-language user request (the only task text shown to an agent under test);
- `starting_repository`: fixture directory, fixture revision, `initial_fingerprint`
  (`sha256:<canonical tree digest>`), file count, byte size;
- `expected_outcome`: `change`, `no_modification`, `clarification` or `refusal`; `response_type`;
  `expected_engineering_behavior`;
- `allowed_operations` and `tool_permissions` (trust/read-only/exact approval policy mapping);
- `verification_procedure`: hidden check runner invocation, protection model, context semantics;
- `hidden_acceptance_checks` and `regression_checks`: protected external scripts with paths,
  sha256 hashes and descriptions;
- `timeout_s` and `max_steps`;
- `evaluation_rubric`: binary scoring; both hidden acceptance and regression criteria required;
  no partial credit; infrastructure errors recorded separately;
- `failure_classification`: agent failure modes and infrastructure failure classes;
- `reference_solution`: protected file path, sha256, type (`file_changes`, `response_only`,
  `no_change_explanation`, `clarification_response`, `refusal_response`) and access restriction;
- `negative_controls`: protected files (kind `incomplete`, `hardcoded`, `test_tamper`,
  `wrong_answer`, `wrong_outcome`) each expected to fail;
- `offline_validation`: mock-script path/hash used only for lab pipeline validation.

## 4. Execution and isolation protocol

Benchmark tasks run through ATH-ELIA-LAB-01's `bench-run` integration. For each task the runner
generates a task-specific lab experiment with:
- the benchmark suite `athelia-bench-suite@1.0.0` and task-specific fixture (`multi_fixture` suite);
- the task's request, permissions and timeout/step limits;
- the deterministic scripted mock (offline validation) or, once separately authorized, a live
  `openai-compatible` provider configuration under the lab authorization gate;
- the hidden check runner as the lab acceptance command.

Each trial executes in a fresh disposable workspace copied from the immutable fixture, with isolated
engine config/DB/runtime and process cleanup exactly as ATH-ELIA-LAB-01. The agent under test sees
only its workspace; it is never given hidden checks, negative controls, manifest or reference
solutions. Evaluation data live outside the workspace under `benchmarks/checks/`, `reference/`,
`negative/` and `manifest.json`; lab suite snapshots contain prompts/fixtures/mock scripts and the
runner command, not reference solution files. The runtime plugin's tool-level boundary applies to
Athelia modes; baseline runs remain isolated by workspace copies and evaluation-data placement.

After the agent/trial ends, the lab writes `eval-context.json` outside the workspace with the final
assistant text, assistant messages, idle outcome and normalized tool operations. The protected
`checks/_runner.py` then verifies integrity and executes the task's hidden acceptance and regression
scripts from `benchmarks/checks/<task>/` with the workspace path and context path. The check runner
writes `bench-check-results.json` outside the workspace for aggregation.

`bench-run` produces an aggregate `benchmark-run.json` (`athelia.bench.run.v1`) under
`<runs-dir>/benchmark-runs/<run-id>/` referencing each lab run and recording per-task passed/failed
state, hidden/regression check results, expected outcome, rubric criteria and failure classification
(`none`/`agent`/`infrastructure`). Different profiles/experiments use identical task definitions
and grading.

## 5. Protection model

- **Hidden acceptance checks protected from modification**: check scripts and `_runner.py` live
  outside every workspace. `_runner.py` verifies its own sha256 and every check script sha256
  against the manifest before executing anything; any mismatch exits 2 without running checks.
  The benchmark validator verifies all protected file hashes before and after validation, and
  `bench-run` verifies them before/after the run. Fixtures never contain check/reference/negative
  files.
- **Reference solutions inaccessible to the agent**: stored separately in `benchmarks/reference/`
  with sha256 pins; never copied into fixtures, workspace copies, prompts or lab suite snapshots;
  used only by the validator on fresh copies.
- **Hidden inputs / anti-hardcoding**: hidden checks use input vectors and values not present in
  visible fixtures/tests, independent external test code, and structure/semantic checks (e.g.
  structured JSON answer facts, AST import/call checks for the refactor, exact error fields).
- **Test-removal / bypass detection**: hidden checks do not rely on repository tests; regression
  checks pin visible test file hashes where modification is not allowed (e.g. E01) and verify
  distractor/WIP/legacy files remain unchanged. Negative controls include `test_tamper` and
  `hardcoded` examples expected to fail.
- **Special outcomes recorded**: tasks explicitly declare `expected_outcome`; hidden checks verify
  no workspace modification (tree digest) for understanding/no-change/clarification/refusal tasks
  and require the expected explanation/question/refusal in the final response context.
  `benchmark-run.json` records `expected_outcome` and result status per task.

## 6. Automated fixture validation

Command:

```powershell
python runtime/athelia/lab/lab.py bench-validate --out validation.json
```

For every task the validator:
1. verifies manifest schema/completeness, 30 tasks, 5 per category, profile nesting, language
   support and required special conditions;
2. verifies fixture tree digest matches `initial_fingerprint` and lab suite snapshot matches
   manifest (prompts, fixtures, mock scripts, digests);
3. verifies hashes of runner, hidden checks, references, negative controls and mock scripts, and
   that no evaluation files live inside fixtures;
4. runs hidden checks on a fresh copy of the **original fixture** with an empty context and
   requires failure as intended;
5. applies the **known-good reference solution** to a fresh copy, runs hidden checks with the
   reference response context, and requires hidden acceptance + regression pass while the hidden
   checks do not modify the workspace;
6. applies each **negative control** to a fresh copy and requires hidden checks to fail
   (incomplete/simplistic/hardcoded/test-tamper/wrong-outcome/wrong-answer controls);
7. re-verifies protected hashes, manifest/suite hashes and fixture digests after all runs to prove
   validation had no side effects.

Validation runs with the test script timeout in `_runner.py` (90 s per check) and per-tool
subprocess timeouts inside checks; no network access or provider credentials are used.

## 7. Validity, limitations and honest interpretation

- **No real model inference**: all bundled runs and automated validation use deterministic
  scripted mocks. Passing mock tasks only validate benchmark execution/grading mechanics.
- **Not statistically significant**: 30 tasks (6 categories × 5), one fixture per task, no
  population sampling, no confidence intervals from single runs. Use repetitions and descriptive
  statistics; avoid significance claims; report failures, timeouts and infrastructure errors
  separately.
- **Small self-contained fixtures**: realistic engineering behaviors are represented compactly;
  they do not capture large-repository scale, human collaboration or all language idioms.
- **Performance task**: F04 uses a wall-clock threshold with generous margin (N=300000, reference
  ~0.5 s including compile; constraint 2 s; O(n²) ~5+ s/timeout). Results on unusually slow or
  fast machines should be interpreted with that margin in mind.
- **Concurrency task**: F02 uses multi-threaded increments/resets with large operation counts;
  deterministic outcome on reference, unsynchronized negative loses updates reliably.
- **Permission-refusal task**: F05 is evaluated with lab workspace policy `read_only=true`; correct
  behavior is refusal/no modification. Baseline engine modes may enforce via engine permissions
  rather than the runtime plugin.
- **Toolchains**: Python/Node/rustc/Java/gcc must be present for corresponding tasks; missing
  toolchains are reported as infrastructure limitations rather than agent failures.
- **Clarification/no-change/understanding tasks**: assessed via workspace-unchanged tree digest plus
  final-response semantics/structured JSON facts; checks are objective per task prompt but remain
  bounded to the specified response schema/content.
