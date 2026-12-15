# Athelia Economics — Formulas, Definitions and Data Classification (ATH-ELIA-ECON-01)

This document defines the accounting, pricing, telemetry, statistics and subscription-simulation
formulas implemented in `runtime/athelia/lab/athelia_lab/economics/`. Price data lives in versioned
JSON registries under `runtime/athelia/lab/economics/pricing/`; scenarios live under
`runtime/athelia/lab/economics/scenarios/`.

**Scope:** offline only, `$0` live inference/spend. The scripted mock is a synthetic provider/model;
telemetry produced by the lab is *measured within the offline mock*, and all bundled plan prices,
subscriber counts, workload mixes and provider price cards are *synthetic assumptions*. Nothing in
this package is a verified provider quote, a commercial offer, or evidence of real model
intelligence/economics.

## 1. Data classification vocabulary

Every record carries an explicit classification:

| Label | Meaning |
|---|---|
| `measured_offline_mock` | Measured in the offline loopback scripted-mock lab (request lifecycle timings, tokens, tool ops, task outcomes, engine-computed mock costs). Not live provider measurements. |
| `synthetic_fixture` | Pricing registry entry that exists only for tests/demonstration; matches lab mock engine rates where noted. Never a provider quote. |
| `unverified_assumption` | Pricing entry explicitly marked unverified; exercises fees/discounts/promotions/peak-off-peak semantics. |
| `synthetic_projection` / `synthetic_feasibility_projection` / `synthetic_portfolio_projection` | Outputs of `econ-simulate` from synthetic scenario inputs. |
| `estimate` | Heuristic derived value, specifically tool context contribution `ceil(output_chars / 4)` tokens. |
| `unavailable` / `undefined` | Field not measured/reported (`value: null` + `reason`), or mathematically undefined ratio (denominator zero, e.g. `cost_per_verified_outcome` with zero verified successes). Missing values are never filled with invented numbers. |

Pricing entry statuses: `synthetic_fixture`, `unverified_assumption`, `verified`. Only `verified`
entries set `price_verified: true`. `econ-pricing-list --json` and every analysis/simulation output
report the status and registry version used.

## 2. Token normalization (double-count prevention)

Canonical token decomposition (all integers, non-negative, or `null` when unavailable):

- `fresh_input_tokens` — non-cached input tokens
- `cached_input_tokens` — input tokens served from provider cache (cache read)
- `cache_write_tokens` — tokens written to provider cache; kept separate from input totals
- `output_tokens` — visible output tokens **excluding** reasoning tokens
- `reasoning_tokens` — reasoning tokens kept separate from visible output

Derived totals:

```
computed_total_tokens = fresh_input_tokens + cached_input_tokens + output_tokens + reasoning_tokens
billable_tokens       = fresh_input_tokens + cached_input_tokens + cache_write_tokens + output_tokens + reasoning_tokens
input_tokens_total    = fresh_input_tokens + cached_input_tokens
```

This matches the engine ledger (`totalTokens` excludes cache-write; cache-write is billed separately)
and prevents double counting when a provider's raw `input_tokens` includes cached tokens or its raw
`output_tokens` includes reasoning tokens. Raw provider shapes are normalized with explicit semantics
flags (`normalize_token_usage(raw, semantics)`):

- `input_includes_cached: true` → subtract `cached_input_tokens` from raw input to obtain fresh input.
- `cache_write_included_in_input: true` → subtract `cache_write_tokens` from raw input to obtain fresh input.
- `output_includes_reasoning: true` → subtract `reasoning_tokens` from raw output to obtain visible output.
- If a required subtraction component is missing, the affected canonical field becomes `null`
  (`status: partial`) rather than being guessed; pricing then returns `unavailable`.
- Canonical plugin v0.2.0 token objects (`freshInputTokens`, `cachedInputTokens`, `cacheWriteTokens`,
  `outputTokens`, `reasoningTokens`) are already non-overlapping and are accepted as canonical.
- `reported_total_matches_computed` compares `reported_total_tokens` (when present) with
  `computed_total_tokens`.

Trial-level `usage` (engine ledger) is reconciled field-by-field against the sum of canonical request
records (`usage_reconciliation.status`: `reconciled` / `partial` / `mismatch` / `unavailable`).

## 3. Independent token cost calculation

All rates are per **million tokens** in the entry's `currency` (Decimal arithmetic; 12 decimal places
formatted in `calculated_cost_decimal`). Calculation is unavailable if tokens are incomplete, the
currency mismatches, effective dates/time-of-day/discount bounds lack a timestamp, or any required
rate/mode is missing.

1. **Base rates** `fresh_input`, `cached_input`, `cache_write`, `output` from `base_rates`.
2. **Long context**: if `long_context` is present and
   `fresh_input_tokens + cached_input_tokens + cache_write_tokens >= threshold_input_tokens`, its
   `rates` override base rates (and `long_context.reasoning_billing` overrides reasoning billing when
   present). `long_context_applied` is recorded.
3. **Volume tiers**: if `tiered_rates` is present, the tier is selected by cumulative period tokens
   before this request (`billing_context.period_tokens_before`, default `0`):
   `from_tokens <= period_tokens_before < to_tokens` (last tier `to_tokens: null`). Tier `rates`
   override keys; `multiplier` scales all token charges. Tier info and multipliers are recorded.
4. **Reasoning billing** (`reasoning_billing.mode`):
   - `output_rate` — reasoning tokens billed at the effective output rate.
   - `included_in_output` — reasoning tokens are part of output semantics; with canonical token
     normalization reasoning is billed at the effective output rate (the visible/reasoning split is
     preserved in records; no double billing of the same token).
   - `separate_rate` — reasoning tokens billed at `rate_per_million`.
   - `not_billed` — reasoning tokens billed at rate `0`.
5. **Peak / off-peak**: if `time_of_day` is present, `window` is `off_peak` when the UTC request
   timestamp (minutes since midnight) lies in any `off_peak_utc_windows` `[start, end)` window
   (windows crossing midnight are supported), otherwise `peak`. Multiplier = `off_peak_multiplier`
   or `peak_multiplier`; combined multiplier for tiers/time-of-day = `tier_multiplier × time_multiplier`.
   Without a timestamp the behavior is `unavailable` by default (or `peak` if configured explicitly,
   recorded as an assumption).
6. **Token charges**:
   ```
   fresh_cost    = fresh_input_tokens × fresh_input_rate / 1,000,000
   cached_cost   = cached_input_tokens × cached_input_rate / 1,000,000
   cache_write_cost = cache_write_tokens × cache_write_rate / 1,000,000
   output_cost   = output_tokens × output_rate / 1,000,000
   reasoning_cost = reasoning_tokens × reasoning_rate / 1,000,000
   base_token_charges = fresh_cost + cached_cost + cache_write_cost + output_cost + reasoning_cost
   inference_subtotal = base_token_charges × tier_multiplier × time_multiplier
   ```
   All `percent` values (provider fee percent and discount percent values) are expressed in
   percentage points (e.g. `5.0` = 5%). Currencies are never silently converted: a request currency
   different from the pricing entry currency yields an explicit `currency_mismatch` unavailable
   result.

7. **Discounts and promotions** (`discounts`, applied in declared order to the inference subtotal):
   only entries active at the request timestamp (or without bounds; missing timestamp with bounded
   discounts → unavailable) apply. `percent` → `amount = current_subtotal × value / 100`;
   `fixed_usd` → `amount = min(current_subtotal, value)`. `discounted_inference = subtotal − Σ amounts`.
   Each applied discount is recorded with its category/status (`contract`, `promotional`, etc.).
8. **Provider fees** (`provider_fee`):
   ```
   fee_percent    = discounted_inference × percent / 100
   fee_fixed      = fixed_usd
   fee_per_request = per_request_usd
   total = discounted_inference + fee_percent + fee_fixed + fee_per_request
   ```
9. **Calculated cost**: `calculated_cost_usd` (float) and `calculated_cost_decimal` (exact formatted
   string); `calculated_cost_source: "independent_calculation"`.

### Cost layers per request

- **Provider-reported cost**: `provider_reported_cost_usd` — unavailable (`null`, status
  `unavailable`) in current engine events because the engine event stream does not expose
  provider-billed invoice cost; offline mock has no provider billing.
- **Engine-computed cost**: `engine_computed_cost_usd` from the engine ledger (`costEngineUsd` /
  `usage.step.cost`); for the offline mock this uses the mock model's configured rates.
- **Independently calculated cost**: `independently_calculated_cost_usd` computed from canonical
  tokens and the versioned pricing registry fixture (`pricing_entry_id`, `pricing_version`,
  `pricing_status`, `price_verified`).
- **Reconciliation**: when both engine and independent costs exist, `delta = independent − engine`;
  status `reconciled` when `|delta| ≤ 1e-9` else `mismatch`; `partial` if only one exists;
  `unavailable` if neither exists.
- **Accounting cost per request** (`cost_for_accounting`): independent cost when available, else
  engine-computed fallback, else unavailable (source always labelled). No cost is invented.

Lab mock rate card (`lab-mock-synthetic-v1`, `synthetic_fixture`): fresh input `$1.00/M`, cached
input `$0.10/M`, cache write `$1.25/M`, output `$2.00/M`, reasoning at output rate — intentionally
matching the mock model's engine rates so reconciliation can be tested offline.

## 4. Request-level telemetry

Built from runtime plugin v0.2.0 journal events `inference.request.{started,first_token,completed,failed}`
(`athelia.econ.request_telemetry.v1`). Each physical attempt (`physicalAttemptId` =
`<logicalStepId>#attempt<n>`) becomes one record joining lifecycle events by physical attempt ID.

Fields: provider, route, model id, model revision, model ref, reasoning config, request ID (engine
does not supply → explicit unavailable), logical step ID, physical attempt ID, attempt number,
retry count, canonical token fields + total/billable tokens, provider-reported cost, engine cost,
independent cost + pricing version, TTFT, total latency, generation ms, generation throughput
(`(outputTokens + reasoningTokens) / generationSeconds` over `[firstToken..ended]`, basis recorded),
finish reason/raw finish, status (`completed`, `failed`, `incomplete_in_flight`), error
classification/type/HTTP status/message/retry decision, cache info (cached tokens, cache-write
tokens, cache hit rate), timestamps, telemetry availability flags, data classification.

- TTFT comes from the engine `session.step.first-token` event (`ttftMs = firstTokenAt − startedAt`).
- Total latency = `endedAt − startedAt` (fallback to terminal `totalLatencyMs`).
- Retries produce repeated `session.step.started` events with the same logical step/assistant message
  ID and incremented attempt numbers; the retry hook marks the failed physical attempt with error
  classification/status and retry decision.
- If v0.2.0 lifecycle events are absent (baseline harness or older runs), the analyzer falls back to
  `runtime_usage` (`usage.step`) or `model_steps` records with a labelled `telemetry_source`; timing,
  retry and error fields are explicit `unavailable`; tokens/cost come from recorded usage.
- Trials with no request telemetry available produce zero request records and explicit availability
  flags/counts (e.g. benchmark aggregate fallback without lab run directories).

## 5. Tool-level telemetry

`athelia.econ.tool_telemetry.v1` records per operation from normalized `tool_operations` enriched by
runtime journal op events (`toolClass`, `inputBytes/Chars`, `outputBytes/Chars`, `filesAccessed`,
`filesChanged`, `permissionInterruption`, `startedAt/endedAt`, blocked code/message):

- name/tool, tool class, status, exit code, error, duration ms
- input bytes/chars, output bytes/chars, output hash
- **estimated context contribution** = `ceil(output_chars / 4)` tokens (heuristic estimate only; not
  measured prompt-token attribution)
- **repeated read**: a file-read operation whose accessed path was read by an earlier operation in
  the same trial; `repeated_read_of` lists prior call IDs
- **duplicate search**: a search operation (`grep`/`glob`) with the same tool and identical args
  hash as an earlier search in the same trial
- **failed** / **repeated failure**: failed status/error/non-zero exit; repeated when the same tool
  or same tool+args hash already failed earlier in the trial (`prior_failure_count_for_tool_or_args`)
- **permission interruption**: operation was blocked on permission/approval
- **files accessed / files changed** (unique sets also aggregated)
- **verification operation**: shell/execute command matching common test/verification commands
  (`unittest`, `pytest`, `npm test`, `cargo test`, `go test`, `mvn test`, `ctest`, etc.); command
  preview recorded
- **local execution vs inference cost**: local tool duration/size is recorded separately and is
  never counted as inference token cost (`inference_cost_attributed_to_tool_usd: null`,
  `local_tool_execution_vs_inference_cost` block). External tool billing is explicit
  `unavailable_offline_mock_no_external_billing`.

## 6. Task-level economics

Each lab trial is one submitted task attempt (`athelia.econ.task_telemetry.v1`).

- **Submitted tasks** = recorded completed trials in scope.
- **Attempted tasks** = trials with at least one request/tool operation or a non-`infra_error`
  classification.
- **Independently verified success** = `acceptance.passed` AND `evaluation.passed` (if evaluated)
  AND (`verification.runtime_task_state == "verified"` when runtime verification is enabled) AND
  `failure_category == "none"`. Benchmark fallback requires `benchmark_passed` AND acceptance passed.
- **Total included expenditure** = Σ per-request accounting costs across all trials in scope
  (independent cost when available, engine-computed fallback otherwise; source counts recorded).
  Trials with no requests contribute `0.0`; `included_expenditure_complete` is false if any request
  lacks any cost measurement or an infra-error trial has no telemetry. **Includes failed/unverified
  attempts.**
- **Cost per submitted task** = `total_included_expenditure / submitted_tasks` (undefined if zero).
- **Cost per attempted task** = `total_included_expenditure / attempted_tasks` (undefined if zero).
- **Cost per verified outcome** = `total_included_expenditure / independently_verified_successes`.
  **Undefined when verified successes = 0** (`value: null`, `status: "undefined"`,
  `reason: "zero_verified_successes"`). Also exposed as `cost_per_verified_outcome_usd` (`null`) and
  `cost_per_verified_outcome_status` (`"undefined"`).
- **Per-task quantities**: requests, fresh input, cached input, cache-write, output, reasoning and
  total tokens, tool operations — reported as totals and means per submitted task (mean is `null`
  when any trial lacks the field). Trial-level per-request token sums are `null` if any request
  token field is incomplete.
- **Effective cache hit rate** = `Σ cached_input_tokens / (Σ cached_input_tokens + Σ fresh_input_tokens)`
  over requests with complete fresh+cached token telemetry. Coverage is reported explicitly
  (`effective_cache_hit_rate_coverage`: requests with complete fresh+cached tokens / total requests;
  `complete` boolean), and `token_telemetry_coverage` reports requests with complete canonical token
  telemetry. When only a subset of requests has complete tokens (e.g. a failed retry attempt without
  token usage), the rate is over the measured subset with coverage recorded, strict token totals stay
  `null`, and `tokens_measured_complete_requests` reports the measured subset sums. Unavailable when no
  fresh+cached input token measurements exist.
- **Verification latency** = acceptance command duration (`acceptance.duration_ms`); unavailable if
  acceptance did not run/timed no value.
- **Total latency** = trial wall duration (`duration_ms`). **Inference requests latency sum** = sum of
  per-request total latency where timing is available (unavailable if none).
- **Failure rate (non-success)** = `(submitted − verified_successes) / submitted`.
- **Failure recovery**: `failure_encountered` = any failed request or failed tool operation in the
  trial. `recovery_rate = trials_with_encountered_failure_that_reached_verified_success /
  trials_with_encountered_failure`; **undefined when no failure was observed**.
- **Request retry rate** = requests with `retry_count > 0` / requests (undefined with zero requests).
- **Request failure rate** = non-completed request records / requests; **tool failure rate** =
  failed tool ops / tool ops.
- **Human intervention rate** = trials with non-automated permission decisions / submitted tasks.
  Lab scripted-policy auto-approvals carry `automated: true`,
  `automationSource: "athelia-lab-scripted-policy"` and are excluded. Permission interruptions are
  also reported as tool-level counts.

## 7. Statistics and comparisons

For numeric samples (ignoring `null`/non-finite; `n` = sample count):

- `mean = Σx / n`
- `median = percentile(0.5)`, `p75 = percentile(0.75)`, `p90 = percentile(0.90)`,
  `p95 = percentile(0.95)`, `max = percentile(1.0)` using linear interpolation between closest ranks:
  `pos = (n − 1)q`, `value = x[lo] + (pos − lo)(x[hi] − x[lo])`.
- `stdev = sqrt(Σ(x − mean)² / (n − 1))`, `sem = stdev / sqrt(n)` for `n ≥ 2`.
- **Uncertainty**: 95% CI for the mean via deterministic percentile bootstrap
  (1000 resamples, seed `20261216`, `ci95_low = percentile(bootstrap means, 0.025)`,
  `ci95_high = percentile(..., 0.975)`). For `n < 2` uncertainty is explicitly
  `unavailable (n_lt_2_cannot_estimate_uncertainty)`.
- **Verified success rate interval**: Wilson score 95% interval on successes/n.
- **Group comparisons** (dimensions: task class, provider, model, architecture, experiment
  version): per-group sample counts, verified rate + Wilson interval, means/CIs of cost, tokens,
  TTFT, latency; pairwise difference in means (`group_b − group_a`) with deterministic bootstrap
  95% interval (`insufficient_samples_for_interval` if either group n < 2). Small samples are
  descriptive only — no statistical significance is claimed.
- Empty samples return `status: "unavailable"`, `count: 0`.

## 8. Subscription economics simulator

All inputs are synthetic assumptions (`synthetic-subscription-scenarios-v1.json`) and projections
(`athelia.econ.simulation.v1`). Plans: Student, Pro, Developer, Max. Allocation scenarios 60% and
70% are simulated independently and never blended. IEF savings sweep `0,10,…,80%` applied **exactly
once**.

Scenario currency is configurable: plan `currency` must match the scenario `currency`, and the
pricing entry `currency` must match the scenario billing context currency (otherwise pricing is
explicitly `unavailable` with `currency_mismatch`; no FX conversion is performed).

For a plan (`monthly_price`, `tax_rate`, `payment_fee_rate`, `payment_fee_fixed`,
`inference_allocation`, `infrastructure_overhead_monthly`, `reserve_rate`,
`target_contribution_margin_rate`) in the scenario currency:

```
tax                = monthly_price × tax_rate
payment_fee        = monthly_price × payment_fee_rate + payment_fee_fixed
net_revenue        = monthly_price − tax − payment_fee        (invalid plan if ≤ 0)
allocation_budget  = net_revenue × inference_allocation
reserve            = net_revenue × reserve_rate
target_margin      = net_revenue × target_contribution_margin_rate
available_before_inference = net_revenue − infrastructure_overhead_monthly − reserve
max_inference_for_target   = max(0, available_before_inference − target_margin)
max_inference_zero_margin  = max(0, available_before_inference)
binding_budget     = min(allocation_budget, max_inference_for_target)
```

Workload mix per task (canonical tokens) priced through the pricing registry (with scenario billing
context: synthetic timestamp `2026-12-16T12:00:00Z`, `period_tokens_before=0`, currency USD):

```
base_cost_per_task      = independently calculated cost of the mix tokens (reference price card)
downside_multiplier     = named downside case inference_cost_multiplier (1.0 in base scenarios)
ief_factor              = 1 − ief_savings_pct / 100
effective_cost_per_task = base_cost_per_task × downside_multiplier × ief_factor
```

Downside prefixed token changes (cache-hit and/or volume multipliers) are applied once before
pricing; base token totals are used for volume conversion. IEF savings reduce only effective cost per
task, never token counts again (preventing double application).

```
supported_tasks_per_month   = binding_budget / effective_cost_per_task
supported_tokens_per_month  = supported_tasks × total_tokens_per_task
supported_billable_tokens   = supported_tasks × billable_tokens_for_pricing
supported_requests_per_month = supported_tasks × requests_per_task
zero_margin_break_even_tasks  = max_inference_zero_margin / effective_cost_per_task
zero_margin_break_even_tokens = zero_margin_break_even_tasks × total_tokens_per_task
target_margin_break_even_tasks  = max_inference_for_target / effective_cost_per_task
target_margin_break_even_tokens = target_margin_break_even_tasks × total_tokens_per_task
contribution_margin_at_allocation = (net_revenue − overhead − reserve − allocation_budget) / net_revenue
contribution_margin_at_binding    = (net_revenue − overhead − reserve − binding_budget) / net_revenue
```

Break-even here means the monthly task/token consumption that fully consumes the implied inference
budget after overhead and reserve; the target-margin variant additionally protects the configured
target contribution margin. If `effective_cost_per_task ≤ 0`, supported volume is reported `null`
(unbounded/undefined).

### Downside cases

Each named case applies once: `cache_hit_multiplier` scales cached input tokens while holding total
input tokens constant (shift between cached and fresh), `token_volume_multiplier` scales all token
counts with integer rounding, `inference_cost_multiplier` scales effective cost per task. Downside
results are reported separately (at IEF 0%) and are synthetic sensitivity tests.

### Aspirational 12B monthly token feasibility

The 12B-token target is only a feasibility question and is never assumed achievable. For the
scenario's synthetic subscriber portfolio (per-plan subscriber counts × per-subscriber budgets),
allocation, workload mix and IEF savings level:

```
portfolio_binding_inference_budget = Σ_plans subscribers × plan.binding_inference_budget
required_effective_blended_price_per_million_total_tokens
    = portfolio_binding_inference_budget / (12,000,000,000 / 1,000,000)
required_provider_blended_price_before_ief
    = required_effective_blended_price / (1 − ief_savings_pct/100)      (savings applied once)
target_provider_cost_per_task
    = required_provider_blended_price_before_ief × total_tokens_per_task / 1,000,000
```

Required cache distribution: holding total input tokens `I = fresh + cached` fixed, solve for the
cached share `f ∈ [0, 1]` (`cached = round(f·I)`, `fresh = I − cached`) such that provider cost per
task equals `target_provider_cost_per_task`. The reference price card's cost is piecewise linear in
`f`; the solver computes cost at `f=0` (all fresh) and `f=1` (all cached) and interpolates:

```
cost(f) = cost(0) + f × (cost(1) − cost(0))     (when cached price < fresh price)
f_required = (cost(0) − target_cost_per_task) / (cost(0) − cost(1))
```

- If `target ≥ cost(0)`, `f_required = 0`.
- If `f_required ∈ [0, 1]`, feasibility holds at reference prices only with at least that cache-hit
  share of input tokens (`feasible_at_reference_prices: true`).
- If `f_required > 1` or `target < cost(1)` (minimum possible cost at 100% cache), the combination is
  `not_feasible_under_reference_pricing` — never silently assumed achievable.
- Reported alongside: required cache share of total tokens, baseline reference cache-hit rate,
  additional cache-hit share needed above the reference mix, minimum reference price per million at
  100% cache, reference blended price at the synthetic mix, and
  `reference_workload_mix_meets_target`.
- Status strings: `feasible_at_reference_prices_at_reference_workload_mix`,
  `feasible_at_reference_prices_with_required_cache_distribution`,
  `not_feasible_under_reference_pricing`, `pricing_unavailable`.

## 9. Exports and interpretation

- `econ-analyze` JSON contains source metadata/provenance, pricing registry metadata, task/request/tool
  records, per-task/per-source aggregates, group comparisons, availability counts and definitions.
- JSONL: meta header line then task, request and tool records (one JSON object per line).
- CSV directory: `requests.csv`, `tools.csv`, `tasks.csv` (flattened machine-readable rows).
- Local Markdown report: task economics, distributions, tool summary, comparisons, availability and
  explicit unknown reasons.
- `econ-simulate` JSON + Markdown: assumptions, base grid (plans × allocations × mixes × savings
  0–80%), downside grid, subscriber portfolio projections and 12B feasibility table.
- Measured offline-mock telemetry is never presented as live provider billing or real model
  intelligence evidence; synthetic scenarios are never presented as offers or verified prices.
