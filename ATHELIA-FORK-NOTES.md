# Athelia fork notes (working branch)

Upstream: anomalyco/opencode-rune (MIT) — fork Bgmihakur/opencode-rune.
Purpose: Athelia desktop app = real OpenCode Rune UI/UX (Rune framework) with RAI IEF layer
and Athelia branding. Fork retains upstream LICENSE / THIRD_PARTY_NOTICES.

Planned changes:
- Branding: window title / app name / icon / wordmark (new-session wordmark lives in
  features/egg; About wordmark in features/settings/src/pages/about.rs; window title comes
  from OPENCODE_RUNE_WINDOW_TITLE build env). i18n copy in crates/opencode-i18n/locales.
- IEF: OpenCode provider config + plugins at loopback gateway; native permission flow
  (permissions ask -> Rune permission card); usage/expenditure surfaces.
- Build: Windows fast dev build workflow was prepared on branch atheila/windows-dev but
  pushing new workflow files needs GitHub OAuth `workflow` scope; source build on host
  needs MSVC toolchain (current host lacks it; ~5.4 GB disk free).
- Engine: currently OpenCode CLI sidecar (works with Rune UI today; verified offline with
  isolated opencode 2.4.2 + mock provider + IEF plugin). pi-rust 1.2.1 embedded spike kept
  as separate backend asset for possible later transcript adapter.

Verified offline on 2026-12-15 with prebuilt Rune dev build: session "Pricing fix", edit +
tests + native permission card (Deny / Allow always / Allow once), plugin context filter
(manual removed, effort minimal), mock ledger 6 wires / 58,750 nUSD est., $0 live.
