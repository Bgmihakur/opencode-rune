# ATH-ELIA-IEF-PHASE-02.2 — Offline Counterfactual Replay of Phase 2.1 Traces

**Scope:** Offline replay of recorded Phase 2.1 traces (no paid inference). Counterfactual rows hold the recorded C tool-call trajectory fixed; they do not predict future model decisions or genuine provider cache hits.

## Variant summary

| Variant | Config | Info preservation (4 Flask reads) | Exact full-prefix extension pairs | Estimated token prefix retention | Provider cache utilization | Est. prompt tokens | Est. cost (₹) | Δ vs C (₹) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| B | Original Athelia runtime (no IEF) | 1/1 | n/a (no IEF prefix stats) | n/a | observed 80.4% | 82,989 | ₹0.2301 | -0.2450 |
| C | Original IEF-01 | 1/4 | 5/10 | 0.650 | observed 32.0% | 126,415 | ₹0.4750 | +0.0000 |
| C1 | Safe output reduction only | 4/4 | 10/10 | 1.000 | not predicted (counterfactual: requires live measurement) | 127,101 | ₹0.4773 | +0.0023 |
| C2 | Local-only memory | 4/4 | 10/10 | 1.000 | not predicted (counterfactual: requires live measurement) | 128,042 | ₹0.4805 | +0.0055 |
| C3 | Corrected cache-preserving IEF | 4/4 | 10/10 | 1.000 | not predicted (counterfactual: requires live measurement) | 123,724 | ₹0.4660 | -0.0091 |
| C4 | Adaptive zero-intervention IEF | 4/4 | 10/10 | 1.000 | not predicted (counterfactual: requires live measurement) | 128,042 | ₹0.4805 | +0.0055 |

## Payload and information details

| Variant | System-prompt memory chars | Local memory state chars (not prompt) | Extra tool schema / req | Net tool-output char delta | Final context chars total | Δ context chars vs C |
|---|---:|---:|---:|---:|---:|---:|
| B | 0 | 0 | 0 | +0 | n/a | n/a |
| C | 17,342 | 17,342 | 785 | +0 | 518,666 | n/a |
| C1 | 0 | 0 | 0 | +28,716 | 521,405 | +2,739 |
| C2 | 0 | 17,342 | 0 | +32,481 | 525,170 | +6,504 |
| C3 | 0 | 17,342 | 0 | +15,206 | 507,895 | -10,771 |
| C4 | 0 | 0 | 0 | +32,481 | 525,170 | +6,504 |

## Definitions and caveats

- **C1** enables only the IEF-01.1 safe source-preserving reducer (no memory injection, no extra retrieval tool schema; original terminal-output reduction for non-source output remains).
- **C2** enables only local-first structured memory (state maintained locally, zero prompt payload; no tool reducer or retrieval tool schema; raw tool outputs on the recorded trace).
- **C3** is the corrected cache-preserving IEF-01.1 configuration: safe source-preserving reduction, local-first memory (no normal transmission), revision-aware cache reuse (the repeated config.py read range is served by a verified unchanged-revision marker), no retrieval tool schema, stable system/tools.
- **C4** is the adaptive zero-intervention configuration: all six components configured but controller mode `zero_intervention`; raw outputs, no memory injection, no extra tool schema.
- **Exact full-prefix extension pairs** count consecutive requests where the complete previous serialized prefix (all system sections incl. dynamic, tools, messages) is an exact byte prefix of the next request. Phase 2.1 C logs component hashes/booleans; counterfactual rows derive structural extension from stable system/tools + recorded exact message-prefix append.
- **Estimated token prefix retention** uses heuristic `ceil(chars/4)`; for Phase 2.1 C changed-system pairs it uses the guaranteed stable-base prefix lower bound because complete serialized bytes were not logged.
- **Provider cache utilization** is reported only from actual observed provider usage for B (80.4%) and C (32.0%). It is not predicted for C1–C4; structural prefix stability does not prove provider cache hits.
- **Estimated expenditure** holds recorded output tokens and observed C cached-token counts fixed, estimates prompt-token changes from char deltas/4, applies published rates (input ₹3.367/M, cached ≈₹0.8913/M, output ₹45.548/M) and ₹0.01 minimum call charge. It does not assume future cache-hit gains and does not predict how model decisions would change.

