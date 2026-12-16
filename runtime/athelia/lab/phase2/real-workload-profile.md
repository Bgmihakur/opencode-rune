# ATH-ELIA-REAL-WORKLOAD-01 — offline synthetic observed-average profile (NO LIVE REQUESTS)

- Classification: **offline_synthetic_profile_no_live_requests_no_spend**
- Observed source: founder-provided OpenCode Go dashboard screenshots (2026-12-16), DeepSeek usage; NOT Velona measurements and NOT independently re-measured by this lab
- Live requests performed: **False**; spend: **₹0.00**
- Full-volume paid replay authorized: **False**

## Observed DeepSeek averages (reference distribution only; not Velona-verified)

| Metric | Value |
|---|---:|
| Requests (observed reference volume) | 29,832 |
| Fresh input tokens / request | 3,416 |
| Cached input tokens / request | 408,890 |
| Output tokens / request | 751 |
| Reported input cache-hit rate | 99.17% |
| Derived avg input tokens / request | 412,306 |

## Prefix stability and cache preservation (synthetic content only)

- Synthetic requests analyzed: 8; static system/tools prefix bytes: 7,493
- Stable-prefix + dynamic-tail scenario: mean strict byte-prefix retention **1.0000**, full static system/tools prefix retained 7/7 pairs
- Dynamic state in first system block (risk) scenario: mean strict byte-prefix retention **0.1192**, full static system/tools prefix retained 0/7 pairs, static base instructions retained 7/7 pairs
- Finding: Appending only dynamic tail messages preserves all prior message bytes as a prefix (synthetic retention 1.0), whereas appending dynamic state after the static base inside the first system block collapses strict byte-prefix retention to the static base instructions of that block and breaks the full static system/tools prefix. This is an offline synthetic stress profile, not a Velona cache measurement.
- Disclosure: No provider cache-hit claim is made. Prefix-preservation risk is measured on synthetic serializations only; cached-input pricing was not provided by Velona (conservatively charged at full input rate in cost math).
- First-class IEF requirement: IEF optimizations must preserve the static system/tools/base prefix byte-for-byte and place dynamic task state only in a trailing block. (provider-confirmed cache hits still require genuine live measurement)

## Economic sensitivity (INR; supplied Velona card, cached-input price unknown)

- Conservative calculated cost per observed-average request: **₹1.420953**
- Full observed-volume arithmetic projection: **₹42,389.87** (exceeds wallet ₹36.00: **True**; NOT authorized)
- Synthetic average-request pre-dispatch reservation: **₹1.420954** vs per-request cap ₹0.20 — refused before dispatch: **True**

| Scenario | Cached rate (₹/1M) | Rate status | Cost/avg request (₹) | Full 29,832 projection (₹) | Authorized |
|---|---:|---|---:|---:|---|
| conservative_unknown_cached_rate_charged_at_input_rate | 3.367000 | conservative_policy_because_cached_price_not_provided | 1.420953 | 42,389.87 | False |
| hypothetical_cached_rate_50pct_of_input | 1.683500 | hypothetical_sensitivity_only_not_provider_quote_not_configured | 0.732587 | 21,854.54 | False |
| hypothetical_cached_rate_10pct_of_input | 0.336700 | hypothetical_sensitivity_only_not_provider_quote_not_configured | 0.181894 | 5,426.26 | False |
| hypothetical_cached_rate_1pct_of_input | 0.033670 | hypothetical_sensitivity_only_not_provider_quote_not_configured | 0.057988 | 1,729.90 | False |

- Interpretation: With cached-input price unknown, the conservative ledger charges cached tokens at the full input rate; cache hits therefore do not reduce calculated cost until provider evidence changes the rate. The hypothetical rows show why verifying the cached-input rate matters economically, but they are not provider quotes and are not configured in accounting. A single observed-average synthetic request would already exceed the current per-request cap and be refused locally before dispatch.

## Guardrails for any future live cache-heavy experiment

- Never replay the observed full volume (29,832 requests) or observed-average ~412k-token requests through paid inference.
- Any future cache-heavy live experiment requires separate founder approval, an explicit budget ceiling, synthetic fixtures and verification of the cached-input rate via qualification/wallet evidence.
- Preserve the static system/tool prefix byte-for-byte; place dynamic task state only in a tail block so strict prefix retention is not reduced.
- Measure provider cache reporting and wallet reconciliation empirically before claiming any cache-related savings.

## Notes

- Observed averages come from the founder's OpenCode Go DeepSeek dashboards, not from Velona; tokenization/behavior may differ.
- This profile runs fully offline with synthetic content; it does not reproduce the observed token volume with paid inference.
