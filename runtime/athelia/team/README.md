# ATH-ELIA-ARCH-03 team harness and tests (Milestone 2)

Everything here drives the pure execution core in `plugins/team/core/` (no Rune desktop needed)
or the real Athelia window (desktop E2E scripts).

## Requirements

- Node.js >= 22
- Python 3.13 on PATH (`python`)
- OpenCode engine CLI 2.4.2: `npm install -g @opencode/cli@2.4.2`. `team_harness.mjs` resolves
  `OPENCODE_BIN`, the global npm prefix and common install paths.

## Automated tests (offline, no provider credentials)

```powershell
node runtime/athelia/team/test_team_core.mjs             # 11 pure-core unit tests
node runtime/athelia/team/test_team_m2_integration.mjs   # 16 real-engine Developer+Reviewer scenarios
node runtime/athelia/team/test_team_m3_integration.mjs   # 23 real-engine Orchestrator+Developer scenarios + C1/C2/C3
```

The integration suite starts, for each scenario, a loopback scripted mock provider
(`mock_team_provider.py`) and an isolated `opencode serve` with the Athelia runtime plugin
(`runtime/athelia/plugin/athelia-runtime.js`) installed and a temporary runtime directory.
No live provider environment variables are passed to the engine or verification commands.

## Genuine free-model evaluation (cost-zero models only)

```powershell
$env:FREE_OUT = "<evidence dir>"
node runtime/athelia/team/free_run.mjs
```

`free_run.mjs` configures an isolated engine with only `gofree/subq-savant-1.4-free` and
`freeapi/muse-ember-1.1-free` (both cost 0; no paid provider is configured, so there is no paid
fallback). It reads `OPENCODE_API_KEY` from the environment, passes it only to the engine child
and never prints or stores it. Verification commands run through the sanitized shell
(`PYTHONDONTWRITEBYTECODE=1`, isolated `PYTHONPYCACHEPREFIX`, secret-looking env vars removed).

Related free-model scripts:
- `free_orch_run.mjs` — genuine free Orchestrator + Developer run, Orchestrator + Developer + Reviewer run, or Solo single-session baseline (`FREE_MODE=solo|orch|orch-reviewer`, `FREE_TAG`, `FREE_OUT`). Used for the M3 economic comparison; cost 0 only.
- `free_negative.mjs` — C5 controlled reviewer experiment (genuine free reviewer on correct / subtly incorrect / missing-requirement implementations, plus a genuine developer correction + independent re-review run).

## Desktop E2E (real Athelia window, offline mock provider)

Set `ATHELIA_EXE` to a built `athelia.exe` (CI artifact), and optionally
`TEAM_DESKTOP_EVIDENCE` to the folder for screenshots and JSON results.

```powershell
python runtime/athelia/team/test_team_desktop_e2e.py       # /reviewer -> Run Setup -> run -> Team panel + pill
python runtime/athelia/team/test_team_desktop_solo.py     # Solo default creates no team artifacts
python runtime/athelia/team/test_team_desktop_orch_e2e.py # /orchestrator -> Orchestrator + Developer panel (ORCH_VERIFY_Y / ORCH_START_Y coords)
python runtime/athelia/team/test_team_desktop_recovery.py # kill Rune mid-review -> reopen -> recovered run, no duplicate dispatch
```

These scripts drive the actual UI with `desktop_driver.ps1` (foreground focus, click, wheel,
clipboard paste, screenshots). They require an interactive Windows desktop session.

## Files

- `node_adapters.mjs` – Node platform adapters (manifest/workspace, sanitized shell, JSON store, HTTP transport)
- `team_harness.mjs` – mock provider + isolated engine launcher, runtime team-sessions registry sync
- `mock_team_provider.py` – scripted OpenAI-compatible mock provider keyed by prompt markers (`ROLE`, `TURN_ID`, `ROUND`)
- `test_env.mjs`, `test_lib.mjs` – scenario builder and minimal test runner
- `test_team_core.mjs`, `test_team_m2_integration.mjs` – test suites
- `free_run.mjs` – genuine free-model Developer + Reviewer run
- `desktop_harness.py`, `desktop_driver.ps1`, `test_team_desktop_e2e.py`, `test_team_desktop_solo.py` – desktop E2E
- `smoke.mjs` – minimal early smoke script (superseded by the suites above)
