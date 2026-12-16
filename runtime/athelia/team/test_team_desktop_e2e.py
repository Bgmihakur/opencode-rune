#!/usr/bin/env python3
"""Desktop E2E for the Developer + Reviewer plugin inside the real Athelia Rune window (Milestone 2).

Uses the CI-built Athelia executable, an isolated `opencode serve` engine and a scripted mock
provider (no network/model credentials). Drives the actual UI: Trust -> /reviewer slash command ->
Run Setup dialog -> Start run -> Team dashboard panel. Records screenshots + checks.
"""
import json, os, pathlib, shutil, sqlite3, sys, time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from desktop_harness import DesktopHarness

EXE = pathlib.Path(os.environ.get("ATHELIA_EXE", r"C:\Users\thech\AppData\Local\Temp\opencode\athelia-ci-49827239279\target\dev-fast\athelia.exe"))
EVIDENCE = pathlib.Path(os.environ.get("TEAM_DESKTOP_EVIDENCE", str(HERE / "evidence_desktop")))
OBJECTIVE = "Fix pricing.py so order_total uses the default tax rate from settings.py when tax_rate is None; existing tests must pass."
VERIFY_CMD = "python -m unittest discover -s tests -v"
OLD = '    # Legacy path kept for backwards compatibility with the old web checkout.\n    rate = Decimal("0") if tax_rate is None else Decimal(str(tax_rate))'
NEW = '    rate = Decimal(str(settings.DEFAULT_TAX_RATE)) if tax_rate is None else Decimal(str(tax_rate))'


def scenario():
    report = {"summary": "order_total now falls back to settings.DEFAULT_TAX_RATE when tax_rate is None.", "status": "done", "files_changed": ["pricing.py"], "tests_run": [], "requests": [], "messages": []}
    review = {"verdict": "approve", "summary": "pricing.py reads settings.DEFAULT_TAX_RATE and the trusted unittest suite passes.", "findings": [], "resolutions": [], "verificationRequests": []}
    return {
        "workspace": "{{WS}}",
        "developer_turns": [{"steps": [
            {"tool": "edit", "args": {"path": "{{WS}}/pricing.py", "oldString": OLD, "newString": NEW}},
            {"text": "Implemented the fix.\n```athelia-team\n" + json.dumps(report, indent=2) + "\n```"}
        ]}],
        "reviewer_turns": [{"steps": [{"text": "Independent review.\n```athelia-team\n" + json.dumps(review, indent=2) + "\n```"}]}],
    }


def db_snapshot(root):
    """Read from a copy of the Rune SQLite DB (+WAL) so polling never hits the writer's lock."""
    db = root / "rune-dirs" / "data" / "athelia" / "opencode.sqlite"
    if not db.exists():
        return None
    tmp = root / "db-snap"
    tmp.mkdir(exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        src = pathlib.Path(str(db) + suffix)
        dst = tmp / (db.name + suffix)
        try:
            if src.exists():
                shutil.copy2(src, dst)
        except Exception:
            pass
    try:
        con = sqlite3.connect(str(tmp / db.name), timeout=1)
        rows = list(con.execute("select key, value from state"))
        con.close()
        return {k: v for k, v in rows}
    except Exception:
        return None


def read_run_state(root):
    states = db_snapshot(root)
    if states is None:
        return None, None
    key = "arch03-doc" if "arch03-doc" in states else next((k for k in states if k.endswith("arch03-doc")), None)
    if not key:
        return None, None
    try:
        doc = json.loads(states[key])
    except Exception:
        return key, None
    if isinstance(doc, dict) and isinstance(doc.get("run"), dict):
        return key, doc["run"]
    return key, None


def is_trusted(root):
    states = db_snapshot(root) or {}
    raw = states.get("athelia.workspace.trust") or ""
    return "Default Project" in raw and "trusted" in raw


def wait_for_home(root, timeout=40):
    """Wait until the Rune DB exists and the layout state is written (home screen rendered)."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        states = db_snapshot(root)
        if states and "layout" in states:
            time.sleep(1.5)
            return True
        time.sleep(0.5)
    return False


def wait_until(fn, timeout=6.0, interval=0.3):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if fn():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def main():
    run_dir = os.environ.get("TEAM_DESKTOP_DIR")
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    h = DesktopHarness("e2e-" + time.strftime("%H%M%S"), scenario(), EXE)
    if run_dir:
        h.root = pathlib.Path(run_dir)
        h.shots = h.root / "shots"
        h.rune_dirs = h.root / "rune-dirs"
        h.project = h.rune_dirs / "Documents" / "Default Project"
        h.config = h.root / "config"
        h.runtime = h.root / "runtime"
    result = {"ok": False, "steps": [], "checks": {}, "root": str(h.root)}
    failures = []
    def check(name, cond, detail=""):
        result["checks"][name] = {"ok": bool(cond), "detail": detail}
        if not cond:
            failures.append(name + (": " + detail if detail else ""))
        print(("PASS " if cond else "FAIL ") + name + ((" - " + detail) if detail else ""), flush=True)

    try:
        h.start()
        print("ROOT", h.root, flush=True)
        print(h.ui("-Action", "info"), flush=True)
        ready = wait_for_home(h.root)
        print("home_ready", ready, flush=True)
        h.shot("00_home.png")
        # 1. Trust the isolated project folder (home workspace card button).
        if not is_trusted(h.root):
            h.click(972, 398)
            ok = wait_until(lambda: is_trusted(h.root), 5.0)
            if not ok:
                # Fallback: the startup trust modal's confirm button.
                h.click(965, 382)
                ok = wait_until(lambda: is_trusted(h.root), 5.0)
        check("workspace_trusted_via_ui", is_trusted(h.root), "home workspace card trust button")
        h.shot("01_trusted.png")
        time.sleep(0.5)
        # 2. Slash command in the real composer.
        h.click(520, 250)
        time.sleep(0.3)
        h.type("/reviewer")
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
        # 3. Scroll the Run Setup dialog (over a non-input area) and fill verification.
        h.ui("-Action", "wheelshot", "-X", 900, "-Y", 470, "-Count", 9, "-Out", str(h.shots / "05_setup_bottom.png"))
        time.sleep(0.3)
        h.ui("-Action", "clickpasteshot", "-X", 500, "-Y", 402, "-Text", VERIFY_CMD, "-Out", str(h.shots / "06_setup_filled.png"))
        time.sleep(0.4)
        # 4. Start the run.
        h.click(948, 684)
        time.sleep(1.0)
        h.shot("07_started.png")

        # 5. Poll the persisted run state from the isolated Rune store.
        run = None
        key = None
        deadline = time.time() + 150
        shot_at = [3, 8, 15, 25, 40, 60]
        t0 = time.time()
        shots_done = set()
        active_registry = None
        while time.time() < deadline:
            key, run = read_run_state(h.root)
            elapsed = time.time() - t0
            reg = h.runtime / "team-sessions.json"
            if reg.exists():
                try:
                    rtxt = reg.read_text(encoding="utf-8", errors="replace")
                    if active_registry is None and '"sessions":{"' in rtxt:
                        active_registry = rtxt
                except Exception:
                    pass
            for s in shot_at:
                if elapsed >= s and s not in shots_done and not (run and run.get("status") in ("completed", "failed", "cancelled", "needs_intervention", "needs_attention")):
                    shots_done.add(s)
                    h.shot("run_%02ds.png" % s)
            if run and run.get("status") in ("completed", "failed", "cancelled", "needs_intervention", "needs_attention"):
                break
            if elapsed > 6 and not (h.root / "shots" / "08_running.png").exists() and run:
                h.shot("08_running.png")
            time.sleep(1.0)
        time.sleep(1.0)
        h.shot("09_final.png")
        # Execution-mode pill popover in the session view (Solo / Developer + Reviewer / next milestones).
        h.click(100, 663)
        time.sleep(0.8)
        h.shot("12_pill_menu.png")
        h.key("{ESC}")
        time.sleep(0.4)
        # capture the panel scrolled down too
        h.ui("-Action", "wheelshot", "-X", 900, "-Y", 500, "-Count", 10, "-Out", str(h.shots / "10_final_scrolled.png"))
        if run:
            h.ui("-Action", "wheelshot", "-X", 900, "-Y", 500, "-Count", 12, "-Out", str(h.shots / "11_final_scrolled2.png"))

        # ----------------------------- checks
        check("run_persisted", run is not None, "store key " + str(key))
        if run:
            fin = run.get("final") or {}
            check("status_completed", run.get("status") == "completed", "status=" + str(run.get("status")) + " stop=" + str(run.get("stopReason")) + " err=" + str(run.get("error") or "")[:200])
            check("review_approved", fin.get("reviewApproved") is True, str(fin.get("reviewApproved")))
            check("verification_passed", fin.get("testsPassed") is True, "testsPassed=" + str(fin.get("testsPassed")))
            check("acceptance_satisfied", fin.get("acceptanceSatisfied") is True)
            check("verified_true", fin.get("verified") is True)
            gate = run.get("gate") or {}
            check("gate_cleared", gate.get("cleared") is True, str(gate.get("clearedRevision")))
            agents = ((run.get("config") or {}).get("team") or {}).get("agents") or []
            dev = next((a for a in agents if a.get("role") == "developer"), {})
            rev = next((a for a in agents if a.get("role") == "reviewer"), {})
            check("dev_model_mock_dev", (dev.get("model") or {}).get("id") == "mock-dev", str(dev.get("model")))
            check("rev_model_mock_rev", (rev.get("model") or {}).get("id") == "mock-rev", str(rev.get("model")))
            check("solo_untouched_disclosure", bool(run.get("disclosure")))
            verifications = run.get("verifications") or []
            check("trusted_verification_ran", any(v.get("ok") is True and "unittest" in str(v.get("command")) for v in verifications) or any(v.get("ok") is True for v in verifications), "n=" + str(len(verifications)))
            check("verification_exit_zero", any(v.get("ok") is True and v.get("exitCode") == 0 for v in verifications))
            ledger = run.get("ledger") or {}
            total = ledger.get("total") or {}
            check("usage_recorded", (total.get("requests") or 0) >= 2, str(total))
            result["run"] = {k: run.get(k) for k in ("runId", "status", "stopReason", "final", "gate", "ledger", "findings", "reviews")}
            result["verifications"] = verifications
            sessions = run.get("sessions") or {}
            dev_sess = next((s for s in sessions.values() if s.get("role") == "developer"), {})
            rev_sess = next((s for s in sessions.values() if s.get("role") == "reviewer"), {})
            check("two_real_sessions", bool(dev_sess.get("sessionId")) and bool(rev_sess.get("sessionId")) and dev_sess.get("sessionId") != rev_sess.get("sessionId"), dev_sess.get("sessionId", "") + " / " + rev_sess.get("sessionId", ""))
            result["sessionIds"] = [dev_sess.get("sessionId"), rev_sess.get("sessionId")]
        check("workspace_edited", "settings.DEFAULT_TAX_RATE" in (h.project / "pricing.py").read_text(encoding="utf-8") if (h.project / "pricing.py").exists() else False)
        ml = h.mock_log()
        roles = {}
        for item in ml:
            for k in ("role",):
                if k in item:
                    roles[item[k]] = roles.get(item[k], 0) + 1
        result["mock_calls"] = len(ml)
        check("mock_dev_and_reviewer_called", len(ml) >= 2, "calls=" + str(len(ml)))
        reg = h.runtime / "team-sessions.json"
        reg_final = json.loads(reg.read_text(encoding="utf-8")) if reg.exists() else None
        result["registry_active_seen"] = active_registry
        result["registry_final"] = reg_final
        check("registry_written_while_active", active_registry is not None, "active registry snapshot captured")
        check("registry_cleared_after_terminal", bool(reg_final is not None and reg_final.get("sessions") == {}), json.dumps(reg_final)[:200] if reg_final is not None else "missing")
        if active_registry:
            try:
                act = json.loads(active_registry).get("sessions", {})
                check("registry_reviewer_readonly_allowlist", all(v.get("readOnly") is True and v.get("allowNetworkTools") is False and v.get("allowedTools") == ["read", "glob", "grep", "list"] for v in act.values()), str(len(act)))
            except Exception as e:
                check("registry_reviewer_readonly_allowlist", False, str(e))
        err = (h.root / "rune.err").read_text(encoding="utf-8", errors="replace") if (h.root / "rune.err").exists() else ""
        plugin_errs = [ln for ln in err.splitlines() if "team" in ln.lower() and ("error" in ln.lower() or "plugin team" in ln.lower())]
        result["plugin_errors"] = plugin_errs[:10]
        check("no_plugin_load_errors", not any("plugin team" in ln.lower() for ln in plugin_errs), "; ".join(plugin_errs[:3]))
        # preserve evidence
        for p in sorted(h.shots.glob("*.png")):
            shutil.copy2(p, EVIDENCE / p.name)
        for name in ("mock.jsonl", "rune.err", "serve.log"):
            src = h.root / name
            if src.exists():
                shutil.copy2(src, EVIDENCE / name)
        if (h.runtime / "team-sessions.json").exists():
            shutil.copy2(h.runtime / "team-sessions.json", EVIDENCE / "team-sessions.final.json")
        result["ok"] = not failures
        result["failures"] = failures
    except Exception as e:
        import traceback
        traceback.print_exc()
        result["error"] = str(e)
        try:
            h.shot("error.png")
            for p in sorted(h.shots.glob("*.png")):
                shutil.copy2(p, EVIDENCE / p.name)
        except Exception:
            pass
    finally:
        if os.environ.get("KEEP_DESKTOP") != "1":
            h.stop()
        else:
            print("KEPT", h.root)
    (EVIDENCE / "desktop-e2e-result.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print("RESULT", "PASS" if result.get("ok") else "FAIL", json.dumps(result.get("failures", [])), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
