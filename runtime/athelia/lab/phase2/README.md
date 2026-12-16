# ATH-ELIA-IEF-Phase-02 — Velona preparation pack (OFFLINE PREPARATION ONLY)

This folder is the frozen preparation pack for the first genuine Velona AI experiment. **No live
Velona request or spend occurs in preparation/preflight commands.** Two explicit paid-execution
environment gates are required before any live call:

```text
ATHELIA_LAB_ALLOW_LIVE=1
ATHELIA_LAB_ALLOW_VELONA_LIVE=1
VELONA_API_KEY=<injected only through the local environment; never committed/chat/screenshot/report>
```

Qualification uses the three values above. **Benchmark arms require separate authorization**:
approval of benchmark spend plus `ATHELIA_LAB_ALLOW_VELONA_BENCHMARK=1` plus a passed live
`qualification-report.json` (Q1–Q6 including reconciled wallet); qualification approval alone
never authorizes arms. `run-arm`/`run-sequence` fail closed if any of these are missing.

**Credential rotation gate:** the credential previously shared in chat is treated as compromised.
Revoke it and generate a replacement through Velona before qualification; inject the replacement
only through the local environment. No credential value is printed, persisted, or placed in config.

## Provider / model identity (founder-supplied model card; not independently verified)

- Provider adapter id: `velona` (route `velona-gateway-v1`)
- Velona native surface: `https://velona.in/gateway/v1` (`/inference/run`)
- Approved upstream endpoint for the OpenAI-compatible lab adapter: **`https://velona.in/v1`**
  (`/chat/completions`, streaming, tools, usage; per founder-supplied Velona docs)
- Model: **DeepSeek: DeepSeek V4.1 Flash 1214** - `deepseek/deepseek-v4.1-flash-1214`
- Context from card: 1,049,000 tokens (displayed 1049K)
- Pricing from founder-provided screenshot: input ₹3.3670 / 1M tokens, output ₹43.5670 / 1M tokens
  (`price_verified=false`; cached-input price not provided; conservatively charged at input rate until
  provider evidence exists)
- Unverified capabilities: text generation, streaming, tool calling, usage reporting (must pass
  qualification before arms); reasoning controls are not assumed and not sent.

## Billing-guard architecture

- The engine/OpenCode talks only to a **loopback billing-guard proxy** (`athelia_lab/velona_proxy.py`)
  bound exclusively to `127.0.0.1`. Local requests require a temporary per-trial Bearer token.
- The real Velona credential exists only in the proxy subprocess environment and upstream
  `Authorization` header. The engine config gets only the per-trial proxy token.
- Upstream destination is restricted to the approved Velona endpoint (loopback only for offline
  tests). Redirects are never followed; upstream retries and automatic provider fallback are
  disabled.
- Pre-dispatch reservation includes the entire request body (system prompts, tool definitions,
  conversation history, messages), applies the documented Velona minimum charge of **1 paise
  (₹0.01) per call**, and enforces output limits per request. Because no provider-verified tokenizer
  exists offline, the estimate uses UTF-8 byte-length upper-bound style + explicit template/tool
  overhead assumptions; residual billing uncertainty is disclosed. Per founder-supplied Velona docs,
  the /v1 surface has identical INR billing/usage/rate limits to `/gateway/v1`; streaming uses
  `stream_options.include_usage`, non-streaming calls must finish within 90 s, and the provider
  reports `prompt_tokens_details.cached_tokens` (observed as 0 on the repeated-prefix probe).
- Persistent cross-trial locked INR ledger (`athelia_lab/economics/inr.py`): atomic reservations,
  one open paid request at a time, per-request cap, cumulative ceiling, stop buffer, initial spending
  target. Refusals happen before upstream dispatch.
- Immediate conservative stop: missing/inconsistent usage, missing/unexpected model identity,
  ambiguous streaming terminal result, upstream/transport error, billing unreconcilable, or next
  reservation exceeding remaining budget. Unknown usage/errors settle at full reservation and stop
  the ledger until operator review.
- Wallet reconciliation uses explicit manual before/after balance evidence (Q6); no undocumented
  wallet API is assumed; absence is reported unavailable.

## Approved preparation budget

| Parameter | Value |
|---|---:|
| Reported wallet balance | ₹36.00 |
| Qualification ceiling | ₹2.00 |
| Stop buffer | ₹0.05 minimum |
| Initial spending target | under ₹0.50 |
| Max retries / fallback | 0 / disabled |
| Concurrent paid requests | 1 |
| Currently authorized expenditure | **₹0.00** |

## Frozen smoke tasks (6)

`frozen-smoke.json` pins the existing `athelia-internal-swe-bench@1.0.0` smoke profile (one task per
category A–F): `A01_pricing_rounding_half_up`, `B01_api_contract_currency`, `C01_trace_request_flow`,
`D01_pagination_feature`, `E01_fix_failing_tests_inventory`, `F01_sqlite_transaction_consistency`.
It records the benchmark manifest SHA-256, suite digest, per-task fixture digests and protected-file
verification. All fixtures are disposable synthetic repositories.

## Prepared arms

`arms/A_baseline.json` (OpenCode baseline), `arms/B_runtime_no_ief.json` (Athelia runtime, IEF
disabled), `arms/C_ief01_context.json` (Athelia runtime + six IEF-01 context components). All three
share identical provider/model/accounting/tasks/limits/permissions/seed; only harness/IEF config
differs. `execution-order.json` freezes exactly 18 unique task×arm entries in a deterministic
counterbalanced order over 6 tasks × 3 arms; `run-sequence` executes one task per entry via
task filtering (never a full six-task arm per entry) and stops early on conservative guard/budget or
infrastructure stops. Arms D (IEF-02 only) and E (combined) remain future arms after the genuine
baseline and IEF-01 comparison are established.

## Observed-average offline synthetic workload profile

`real-workload-profile.json`/`.md` (generated by `prepare`, also available via the offline
`workload-profile` command) records the founder-observed OpenCode Go DeepSeek averages — fresh input
3,416, cached input 408,890, output 751 tokens/request, reported input cache-hit rate 99.17%, 29,832
reference requests — and runs **synthetic-only, zero-network, zero-spend** analysis of prefix
stability/cache preservation and INR economic sensitivity. It is NOT a Velona measurement and never
authorizes replaying the full 29,832-request or ~412k-token-per-request volume; under the current
rate card and unknown cached-input price the conservative projection (₹42,389.87) exceeds the wallet,
and an average-size synthetic request reservation (₹1.420954) exceeds the ₹0.20 per-request cap, so
the proxy would refuse it before dispatch. **Prefix preservation is a first-class IEF requirement:**
keep the static system/tools/base prefix byte-identical and place dynamic task state only in a tail
block; offline synthetic stress showed strict byte-prefix retention 1.0000 with dynamic tail vs
0.1192 when dynamic state enters the first system block. Provider-confirmed cache hits still require
genuine live measurement.

## Qualification question realism

Q1–Q5 use realistic developer questions grounded in researched common usage themes (debugging/CI
failures, Python currency rounding with `Decimal`, tool use and structured confirmation) rather
than toy prompts; all content is synthetic and no real repository/user data is sent. Research
sources and mapping: `reports/session-c/ATHELIA-IEF-PHASE-02-QUALIFICATION-QUESTION-RESEARCH-2026-12-16.md`.
The frozen smoke benchmark task archetypes already align with common debugging/API/feature/test/
transaction work and remain unchanged mid-protocol; any future benchmark version should source
real-world issue/PR-style tasks with provenance and separate approval.

## Qualification sequence (Q1–Q6)

| Order | Probe | Purpose |
|---|---|---|
| Q1 | text generation | minimal text + model identity |
| Q2 | streaming | streaming + terminal finish/usage reporting |
| Q3 | structured tool calling | **exactly one** structured tool call (valid ID, `type=function`, expected name) with exact expected arguments `{"value":"athelia-phase2"}`; duplicates/extra args rejected |
| Q4 | multi-turn tool result continuation | tool result carries distinct synthetic `confirmation_value=athelia-confirm-7f3c9d2e` available **only** in the tool result; response must be exact structured JSON `{"status":"ok","confirmation_value":"..."}` (negative statements/extra keys/prose rejected) |
| Q5 | repeated-prefix cache reporting | records cache reporting if supported (optional capability) |
| Q6 | wallet reconciliation | two-stage explicit observed before/after INR balance evidence (no predicted after-balance) |

`qualification.json` records per-probe worst-case reservation, total estimated maximum and maximum
output caps. **Two-stage qualification:** `qualify` runs Q1–Q5 only and persists immutable
`qualification-evidence.json` + hashes of the original ledger/proxy log/config; it does **not**
accept an after-wallet balance. After observing the actual updated wallet balance, run
`finalize-qualification --qualification-dir <dir> --wallet-before-inr <before>
--wallet-after-inr <after>` to perform Q6 against the original ledger and produce the final
report **without repeating paid requests**. Evidence hashes are verified; finalized reports are
immutable. Missing wallet evidence remains unverified; Q6 is required for full qualification pass
before arms. Reports also require TTFT/throughput evidence (TTFT measured for streaming Q2; output
throughput computed from usage/latency where measurable). Q3 duplicate/extra call regression and
Q4 negative-statement regression are covered in `tests/test_lab_phase2.py`.

## Commands

```powershell
# Offline preparation / preflight / profile / reconciliation — never contact Velona or spend
python runtime/athelia/lab/run_velona_phase2.py prepare --out runtime/athelia/lab/phase2
python runtime/athelia/lab/run_velona_phase2.py preflight --out-json preflight.json --out-md preflight.md
python runtime/athelia/lab/run_velona_phase2.py workload-profile --out-json workload.json --out-md workload.md
python runtime/athelia/lab/run_velona_phase2.py reconcile --ledger <ledger.json> --wallet-before-inr 36.00 --wallet-after-inr <after>

# GATED stage 1 (do not run until founder approves final preflight report and env vars set):
# run Q1-Q5 and persist immutable evidence; record observed wallet BEFORE probes (never predict after)
python runtime/athelia/lab/run_velona_phase2.py qualify --out-dir <qualification-dir> --wallet-before-inr <before>

# STAGE 2 (no network/paid requests repeated): supply ACTUAL observed wallet balance after probes
python runtime/athelia/lab/run_velona_phase2.py finalize-qualification --qualification-dir <qualification-dir> `
  --wallet-before-inr <before> --wallet-after-inr <actual-after>

# GATED live arms (only after finalized passed live qualification + separate benchmark approval + benchmark env gate; shares runs-dir ledger)
python runtime/athelia/lab/run_velona_phase2.py run-arm --arm A_baseline --runs-dir <runs-dir> --qualification-report <qualification-dir>/qualification-report.json --confirm-live-spend
python runtime/athelia/lab/run_velona_phase2.py run-sequence --runs-dir <runs-dir> --qualification-report <qualification-dir>/qualification-report.json --confirm-live-spend
```

## Primary metric

Total inference expenditure (INR, including failed-task expenditure and conservative unresolved
charges; run summary field `totals.total_inference_expenditure_inr`) divided by independently
verified successful tasks. `totals.cost_inr` remains the calculated provider-usage-cost component;
the two are reported separately. Also record actual request counts, fresh/cached input, reasoning,
output, latency, cost, retries, tool operations, verification outcomes and final task acceptance.
