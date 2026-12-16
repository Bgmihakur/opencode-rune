#!/usr/bin/env python3
"""Desktop E2E for Orchestrator + Developer (Milestone 3) inside the real Athelia window.

CI-built Athelia executable + isolated `opencode serve` + scripted mock provider (offline).
Drives: Trust -> /orchestrator slash command -> Run Setup (mode Orchestrator + Developer with
orchestrator model select) -> Start run -> developer session + Team panel with Orchestration card
-> plan, checkpoint decisions, verified completion.
"""
import json, os, pathlib, shutil, sqlite3, sys, time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from desktop_harness import DesktopHarness
from test_team_desktop_e2e import EXE, EVIDENCE, OBJECTIVE, OLD, NEW, VERIFY_CMD, db_snapshot, is_trusted, wait_for_home, wait_until, read_run_state

EV = EVIDENCE.parent / "desktop-orch"


def block(obj):
    return "```athelia-team\n" + json.dumps(obj, indent=1) + "\n```"


def scenario():
    report = {"summary": "order_total now falls back to settings.DEFAULT_TAX_RATE when tax_rate is None.", "status": "done", "files_changed": ["pricing.py"], "tests_run": [], "requests": [], "messages": []}
    plan = {
        "objective": OBJECTIVE,
        "requirements": ["order_total in pricing.py must use settings.DEFAULT_TAX_RATE when tax_rate is None", "existing tests must pass"],
        "constraints": ["Only edit pricing.py"], "nonGoals": ["No unrelated changes"], "existingCapabilities": ["settings.py already defines DEFAULT_TAX_RATE", "tests/test_checkout.py already covers the default tax"],
        "approach": "Make the smallest scoped change in pricing.py so order_total uses settings.DEFAULT_TAX_RATE when tax_rate is None; the objective is fully satisfied in the actual workspace files; existing behavior is not regressed; tests and checks relevant to the change pass; changes are scoped and maintainable; reuse existing components; avoid unnecessary new infrastructure or speculative features; the configured verification command python -m unittest discover -s tests -v passes.",
        "architectureDecisions": ["Reuse settings.DEFAULT_TAX_RATE and the existing pricing.py function; no new modules, services, database or dependencies."],
        "tasks": [{"id": "task-001", "title": "Use default tax rate in pricing.py", "description": "In pricing.py make order_total use settings.DEFAULT_TAX_RATE when tax_rate is None so existing tests pass.", "dependencies": [], "expectedFiles": ["pricing.py"], "deliverables": ["order_total falls back to settings.DEFAULT_TAX_RATE"], "acceptanceCriteria": ["order_total uses settings.DEFAULT_TAX_RATE when tax_rate is None", "existing tests pass"], "verification": ["python -m unittest discover -s tests -v"], "risk": "low", "assignee": "developer"}],
        "estimatedComplexity": "low", "requiresUserDecision": False, "scopeFindings": []
    }
    def decide(checkpoint, decision, summary):
        return {"type": "orchestrator_decision", "checkpoint": checkpoint, "decision": decision, "summary": summary, "reason": "Evidence inspected at checkpoint.", "evidence": ["pricing.py diff reviewed", "trusted verification output reviewed"], "scopeFindings": [], "correction": {"instructions": "", "requirements": []}}
    return {
        "workspace": "{{WS}}",
        "developer_turns": [{"steps": [
            {"tool": "edit", "args": {"path": "{{WS}}/pricing.py", "oldString": OLD, "newString": NEW}},
            {"text": "Implemented the fix.\n" + block(report)}
        ]}],
        "orchestrator_turns": [
            {"steps": [{"text": "Inspected the code first.\n" + block({"type": "plan", "plan": plan})}]},
            {"steps": [{"text": "Task evaluated.\n" + block(decide("task_completion", "PROCEED", "order_total now uses settings.DEFAULT_TAX_RATE; verification passes."))}]},
            {"steps": [{"text": "Final evidence evaluated.\n" + block(decide("final_acceptance", "COMPLETE", "Objective and acceptance criteria satisfied; trusted verification passed."))}]}
        ]
    }


def main():
    ev = EV
    ev.mkdir(parents=True, exist_ok=True)
    h = DesktopHarness("orch-" + time.strftime("%H%M%S"), scenario(), EXE)
    result = {"ok": False, "checks": {}, "root": str(h.root)}
    failures = []

    def check(name, cond, detail=""):
        result["checks"][name] = {"ok": bool(cond), "detail": detail}
        if not cond:
            failures.append(name + (": " + detail if detail else ""))
        print(("PASS " if cond else "FAIL ") + name + ((" - " + detail) if detail else ""), flush=True)

    try:
        h.start()
        print("ROOT", h.root, flush=True)
        ready = wait_for_home(h.root)
        print("home_ready", ready, flush=True)
        h.shot("00_home.png")
        if not is_trusted(h.root):
            h.click(972, 398)
            if not wait_until(lambda: is_trusted(h.root), 5.0):
                h.click(965, 382)
                wait_until(lambda: is_trusted(h.root), 5.0)
        check("workspace_trusted_via_ui", is_trusted(h.root))
        h.shot("01_trusted.png")
        time.sleep(0.5)
        h.click(520, 250)
        time.sleep(0.3)
        h.type("/orchestrator")
        time.sleep(0.8)
        h.shot("02_slash_menu.png")
        h.key("{ENTER}")
        time.sleep(0.5)
        h.paste(OBJECTIVE)
        time.sleep(0.5)
        h.shot("03_prompt_typed.png")
        h.key("{ENTER}")
        time.sleep(1.6)
        h.shot("04_setup_top.png")
        h.ui("-Action", "wheel", "-X", 900, "-Y", 470, "-Count", 20)
        time.sleep(0.4)
        h.shot("05_setup_scrolled.png")

        # Find the verification field via screenshot-informed coordinates: scroll fully to the bottom.
        h.ui("-Action", "wheel", "-X", 900, "-Y", 470, "-Count", 10)
        time.sleep(0.4)
        h.shot("06_setup_bottom.png")
        # The scrolled-to-bottom layout matches the M2 dialog bottom: verify field sits above the policy row.
        verify_y = int(os.environ.get("ORCH_VERIFY_Y", "0"))
        start_y = int(os.environ.get("ORCH_START_Y", "0"))
        verify_x = int(os.environ.get("ORCH_VERIFY_X", "500"))
        start_x = int(os.environ.get("ORCH_START_X", "948"))
        if not verify_y or not start_y:
            print("COORDINATES_MISSING", flush=True)
            result["note"] = "dialogs screenshots captured; set ORCH_VERIFY_Y / ORCH_START_Y"
            return 1
        h.ui("-Action", "clickpasteshot", "-X", verify_x, "-Y", verify_y, "-Text", VERIFY_CMD, "-Out", str(h.shots / "07_setup_filled.png"))
        time.sleep(0.4)
        h.click(start_x, start_y)
        time.sleep(1.0)
        h.shot("08_started.png")

        run = None
        active_entries = None
        deadline = time.time() + 120
        t0 = time.time()
        shot_times = [2.5, 6, 10]
        shots_done = set()
        while time.time() < deadline:
            key, run = read_run_state(h.root)
            elapsed = time.time() - t0
            reg = h.runtime / "team-sessions.json"
            if reg.exists() and active_entries is None:
                try:
                    rj = json.loads(reg.read_text(encoding="utf-8"))
                    if rj.get("sessions"):
                        active_entries = rj["sessions"]
                except Exception:
                    pass
            for s in shot_times:
                if elapsed >= s and s not in shots_done and not (run and run.get("status") in ("completed", "needs_intervention", "failed", "cancelled")):
                    shots_done.add(s)
                    h.shot("run_%02ds.png" % int(s))
            if run and run.get("status") in ("completed", "needs_intervention", "failed", "cancelled"):
                break
            time.sleep(0.8)
        time.sleep(0.8)
        h.shot("09_final.png")
        h.ui("-Action", "wheelshot", "-X", 900, "-Y", 500, "-Count", 10, "-Out", str(h.shots / "10_final_scrolled.png"))
        h.ui("-Action", "wheelshot", "-X", 900, "-Y", 500, "-Count", 10, "-Out", str(h.shots / "11_final_scrolled2.png"))

        check("run_persisted", run is not None, "key " + str(key))
        if run:
            fin = run.get("final") or {}
            orch = fin.get("orchestration") or {}
            check("mode_orchestrator", run.get("mode") == "orchestrator", str(run.get("mode")))
            check("status_completed", run.get("status") == "completed", str(run.get("status")) + " " + str(run.get("stopReason")) + " " + str(run.get("error") or "")[:200])
            check("verified_true", fin.get("verified") is True and fin.get("verificationStatus") == "passed", str(fin.get("verificationStatus")))
            check("acceptance_satisfied", fin.get("acceptanceSatisfied") is True)
            check("plan_one_task_low_complexity", (orch.get("plan") or {}).get("taskCount") == 1 and (orch.get("plan") or {}).get("estimatedComplexity") == "low", json.dumps(orch.get("plan", {}).get("tasks"))[:120])
            check("decisions_recorded", [d.get("decision") for d in orch.get("decisions", [])] == ["PROCEED", "PROCEED", "COMPLETE"], str([d.get("decision") for d in orch.get("decisions", [])]))
            check("no_replans", orch.get("replans") == 0)
            check("handoff_measured", (orch.get("handoffCount") or 0) == 1 and (orch.get("handoffTokens") or 0) > 0, str(orch.get("handoffTokens")))
            check("gate_cleared", (run.get("gate") or {}).get("cleared") is True)
            agents = ((run.get("config") or {}).get("team") or {}).get("agents") or []
            roles = sorted(a.get("role") for a in agents)
            check("roles_orchestrator_developer", roles == ["developer", "orchestrator"], str(roles))
            sessions = run.get("sessions") or {}
            check("two_real_sessions", sessions.get("orchestrator", {}).get("sessionId") and sessions.get("developer", {}).get("sessionId") and sessions.get("orchestrator", {}).get("sessionId") != sessions.get("developer", {}).get("sessionId"))
            check("orchestrator_readonly", sessions.get("orchestrator", {}).get("readOnly") is True and sessions.get("orchestrator", {}).get("engineAgent") == "plan")
            ledger = run.get("ledger") or {}
            check("ledger_orchestration_and_implementation", (ledger.get("categories", {}).get("orchestration", {}).get("requests") or 0) >= 3 and (ledger.get("categories", {}).get("implementation", {}).get("requests") or 0) >= 2, json.dumps({k: v.get("requests") for k, v in (ledger.get("categories") or {}).items()}))
            result["run"] = {k: run.get(k) for k in ("runId", "mode", "status", "final", "gate", "ledger")}
        check("workspace_edited", "settings.DEFAULT_TAX_RATE" in (h.project / "pricing.py").read_text(encoding="utf-8") if (h.project / "pricing.py").exists() else False)
        ml = h.mock_log()
        roles_logged = [m.get("role") for m in ml]
        check("mock_calls_plan_checkpoint_final_developer", len(ml) == 5 and roles_logged.count("ORCHESTRATOR") == 3 and roles_logged.count("DEVELOPER") == 2, str(roles_logged))
        if active_entries:
            orchs = [(sid, e) for sid, e in active_entries.items() if e.get("role") == "orchestrator"]
            check("orchestrator_registry_readonly_while_active", len(orchs) == 1 and orchs[0][1].get("readOnly") is True and orchs[0][1].get("allowNetworkTools") is False and orchs[0][1].get("allowedTools") == ["read", "glob", "grep", "list"], json.dumps(active_entries)[:240])
        else:
            check("orchestrator_registry_readonly_while_active", False, "no active registry snapshot captured")
        reg = h.runtime / "team-sessions.json"
        def registry_cleared():
            try:
                return json.loads(reg.read_text(encoding="utf-8")).get("sessions") == {}
            except Exception:
                return False
        wait_until(registry_cleared, 8.0, 0.3)
        reg_final = json.loads(reg.read_text(encoding="utf-8")) if reg.exists() else None
        check("registry_cleared_after_terminal", bool(reg_final is not None and reg_final.get("sessions") == {}), json.dumps(reg_final)[:120])
        err = (h.root / "rune.err").read_text(encoding="utf-8", errors="replace") if (h.root / "rune.err").exists() else ""
        perr = [ln for ln in err.splitlines() if "plugin team" in ln.lower()]
        result["plugin_errors"] = perr[:5]
        check("no_plugin_errors", not perr, "; ".join(perr[:2]))
        for p in sorted(h.shots.glob("*.png")):
            shutil.copy2(p, ev / p.name)
        for name in ("mock.jsonl", "rune.err", "serve.log"):
            src = h.root / name
            if src.exists():
                shutil.copy2(src, ev / name)
        if reg.exists():
            shutil.copy2(reg, ev / "team-sessions.final.json")
        result["ok"] = not failures
        result["failures"] = failures
    except Exception as e:
        import traceback
        traceback.print_exc()
        result["error"] = str(e)
        try:
            h.shot("error.png")
            for p in sorted(h.shots.glob("*.png")):
                shutil.copy2(p, ev / p.name)
            if (h.root / "rune.err").exists():
                shutil.copy2(h.root / "rune.err", ev / "rune.err")
        except Exception:
            pass
    finally:
        if os.environ.get("KEEP_DESKTOP") != "1":
            h.stop()
        else:
            print("KEPT", h.root)
    (ev / "desktop-orch-result.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print("RESULT", "PASS" if result.get("ok") else "FAIL", json.dumps(result.get("failures", [])), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
