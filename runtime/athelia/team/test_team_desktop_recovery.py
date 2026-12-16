#!/usr/bin/env python3
"""C6 — Desktop recovery E2E inside the real Athelia window.

Starts a genuine engine-backed Developer + Reviewer run through the UI, kills the Rune desktop
process while the independent reviewer turn is in flight (the isolated engine keeps working),
waits for the coordinator lease to expire, reopens Rune against the same persisted state and
verifies that the run is recovered and reconciled against the actual engine session:
no duplicated developer operations, no duplicated reviewer dispatch, no fabricated approval,
and the correct terminal state.
"""
import json, os, pathlib, shutil, subprocess, sys, time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from desktop_harness import DesktopHarness
from test_team_desktop_e2e import EXE, EVIDENCE, OBJECTIVE, OLD, NEW, VERIFY_CMD, db_snapshot, is_trusted, wait_for_home, wait_until, read_run_state

EV = EVIDENCE.parent / "desktop-recovery"
TERMINAL = ("completed", "failed", "cancelled", "needs_intervention", "needs_attention")


def scenario():
    report = {"summary": "order_total now falls back to settings.DEFAULT_TAX_RATE when tax_rate is None.", "status": "done", "files_changed": ["pricing.py"], "tests_run": [], "requests": [], "messages": []}
    review = {"verdict": "approve", "summary": "pricing.py reads settings.DEFAULT_TAX_RATE and the trusted unittest suite passes.", "findings": [], "resolutions": [], "verificationRequests": []}
    return {
        "workspace": "{{WS}}",
        "developer_turns": [{"steps": [
            {"tool": "edit", "args": {"path": "{{WS}}/pricing.py", "oldString": OLD, "newString": NEW}},
            {"text": "Implemented the fix.\n```athelia-team\n" + json.dumps(report, indent=2) + "\n```"}
        ]}],
        # The reviewer response is deliberately slow so the Rune process can be killed mid-review.
        "reviewer_turns": [{"steps": [{"text": "Independent review.\n```athelia-team\n" + json.dumps(review, indent=2) + "\n```", "hold_ms": 9000}]}],
    }


def kill_tree(pid):
    if pid:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


def main():
    ev = EV
    ev.mkdir(parents=True, exist_ok=True)
    h = DesktopHarness("recovery-" + time.strftime("%H%M%S"), scenario(), EXE)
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
        wait_for_home(h.root)
        h.shot("00_home.png")
        if not is_trusted(h.root):
            time.sleep(1.0)
            h.click(972, 398)
            ok = wait_until(lambda: is_trusted(h.root), 5.0)
            if not ok:
                h.click(965, 382)
                ok = wait_until(lambda: is_trusted(h.root), 5.0)
            if not ok:
                h.click(972, 398)
                ok = wait_until(lambda: is_trusted(h.root), 5.0)
        check("workspace_trusted_via_ui", is_trusted(h.root))
        time.sleep(0.5)
        h.click(520, 250)
        time.sleep(0.3)
        h.type("/reviewer")
        time.sleep(0.8)
        h.key("{ENTER}")
        time.sleep(0.5)
        h.paste(OBJECTIVE)
        time.sleep(0.5)
        h.key("{ENTER}")
        time.sleep(1.6)
        h.shot("01_setup_top.png")
        # Scroll the dialog to the bottom (mode selector added in M3 makes the form taller).
        h.ui("-Action", "wheel", "-X", 900, "-Y", 470, "-Count", 20)
        time.sleep(0.4)
        h.ui("-Action", "wheel", "-X", 900, "-Y", 470, "-Count", 10)
        time.sleep(0.4)
        h.shot("02_setup_bottom.png")
        h.ui("-Action", "clickpasteshot", "-X", 500, "-Y", 402, "-Text", VERIFY_CMD, "-Out", str(h.shots / "03_setup_filled.png"))
        time.sleep(0.4)
        h.click(948, 684)

        # Wait until the run is in the reviewer turn and the reviewer request is accepted by the engine.
        state = {"run": None, "before": None}
        def reviewing():
            key, run = read_run_state(h.root)
            state["run"] = run
            if not run or run.get("status") != "running":
                return False
            sess = (run.get("sessions") or {}).get("reviewer") or {}
            turn = (run.get("flow") or {}).get("turn") or {}
            if sess.get("status") != "running" or turn.get("purpose") != "reviewer" or turn.get("status") != "running":
                return False
            ml = h.mock_log()
            if sum(1 for m in ml if m.get("role") == "REVIEWER") < 1:
                return False
            state["before"] = {"run": run, "mock": ml}
            return True
        in_review = wait_until(reviewing, 45.0, 0.5)
        check("review_in_progress_before_kill", in_review, "status=" + str((state["run"] or {}).get("status")) + " reviewer=" + str(((state["run"] or {}).get("sessions") or {}).get("reviewer", {}).get("status")))
        if not in_review:
            raise RuntimeError("run never reached the reviewer turn")
        h.shot("04_review_in_progress.png")
        before_run = state["before"]["run"]
        before_mock = state["before"]["mock"]
        dev_before = sum(1 for m in before_mock if m.get("role") == "DEVELOPER")
        rev_before = sum(1 for m in before_mock if m.get("role") == "REVIEWER")
        run_id = before_run.get("runId")
        reviewer_session_id = ((before_run.get("sessions") or {}).get("reviewer") or {}).get("sessionId")
        lease_epoch_before = (before_run.get("lease") or {}).get("epoch")
        result["before"] = {"runId": run_id, "reviewerSessionId": reviewer_session_id, "devCalls": dev_before, "reviewCalls": rev_before, "leaseEpoch": lease_epoch_before}

        # Kill ONLY the Rune desktop process; the isolated engine + mock keep running and finish the held turn.
        rune_pid = h.rune.pid if h.rune is not None else None
        kill_tree(rune_pid)
        try: h.rune.wait(timeout=10)
        except Exception: pass
        time.sleep(1.5)
        alive = subprocess.run(["tasklist", "/FI", f"PID eq {rune_pid}"], capture_output=True, text=True).stdout
        check("rune_process_terminated", str(rune_pid) not in alive, "pid=" + str(rune_pid))
        _, after_kill_run = read_run_state(h.root)
        check("run_not_terminal_after_kill", bool(after_kill_run and after_kill_run.get("status") not in TERMINAL), "status=" + str((after_kill_run or {}).get("status")) + " reviews=" + str(len((after_kill_run or {}).get("reviews") or [])))
        check("no_fabricated_approval_after_kill", bool(after_kill_run and len(after_kill_run.get("reviews") or []) == 0))

        # Wait for the coordinator lease to expire (the dead process cannot renew it).
        lease = (after_kill_run or {}).get("lease") or {}
        expires_at = float(lease.get("expiresAt") or 0)
        wait_ms = max(0.0, expires_at - time.time() * 1000.0) + 1800.0
        print("waiting for lease expiry: %.1fs" % (wait_ms / 1000.0), flush=True)
        time.sleep(min(wait_ms, 40.0))
        check("lease_expired_before_reopen", time.time() * 1000.0 > expires_at, "expiresAt=%s now=%s" % (int(expires_at), int(time.time() * 1000)))

        # Reopen Rune against the same persisted state (same config/rune dirs/server). The plugin's
        # resume-on-load path must claim the expired run and reconcile the pending reviewer turn.
        h.start_desktop()
        time.sleep(2.0)
        wait_for_home(h.root, timeout=30)
        h.shot("05_reopened.png")

        def terminal():
            key, run = read_run_state(h.root)
            if run and run.get("runId") == run_id and run.get("status") in TERMINAL:
                state["after"] = run
                return True
            return False
        recovered = wait_until(terminal, 75.0, 1.0)
        time.sleep(1.0)
        after_run = state.get("after") or read_run_state(h.root)[1]
        check("run_recovered_to_terminal_state", recovered and after_run is not None, "status=" + str((after_run or {}).get("status")) + " stop=" + str((after_run or {}).get("stopReason")))
        if after_run:
            fin = after_run.get("final") or {}
            check("recovered_status_completed", after_run.get("status") == "completed", str(after_run.get("status")))
            check("recovered_verified_true", fin.get("verified") is True and fin.get("verificationStatus") == "passed" and fin.get("acceptanceSatisfied") is True)
            check("recovered_review_approved", fin.get("reviewApproved") is True)
            check("gate_cleared_at_reviewed_revision", (after_run.get("gate") or {}).get("cleared") is True and (after_run.get("gate") or {}).get("clearedRevision") == fin.get("reviewedRevision") and fin.get("currentRevision") == fin.get("reviewedRevision"), str((after_run.get("gate") or {}).get("clearedRevision"))[:12])
            reviews = after_run.get("reviews") or []
            check("single_review_no_duplicate_dispatch", len(reviews) == 1 and reviews[0].get("outcome") == "APPROVED" and not reviews[0].get("invalidated"), "reviews=%d" % len(reviews))
            check("recovered_under_new_lease_epoch", ((after_run.get("lease") or {}).get("epoch") or 0) > (lease_epoch_before or 0), "before=%s after=%s" % (lease_epoch_before, (after_run.get("lease") or {}).get("epoch")))
            types = [e.get("type") for e in (after_run.get("events") or [])]
            check("run_resumed_event_recorded", "run.resumed" in types)
            check("no_completion_before_resume", types.index("run.resumed") < types.index("run.completed"), "resumed@%d completed@%d" % (types.index("run.resumed") if "run.resumed" in types else -1, types.index("run.completed") if "run.completed" in types else -1))
            check("reviewer_session_reconciled", ((after_run.get("sessions") or {}).get("reviewer") or {}).get("sessionId") == reviewer_session_id)
        ml_after = h.mock_log()
        dev_after = sum(1 for m in ml_after if m.get("role") == "DEVELOPER")
        rev_after = sum(1 for m in ml_after if m.get("role") == "REVIEWER")
        result["after"] = {"mockCounts": {"developer": dev_after, "reviewer": rev_after, "total": len(ml_after)}, "roles": [m.get("role") for m in ml_after]}
        check("no_duplicated_developer_operations", dev_after == dev_before, "before=%d after=%d" % (dev_before, dev_after))
        check("no_duplicated_reviewer_dispatch", rev_after == rev_before, "before=%d after=%d" % (rev_before, rev_after))
        check("workspace_edited_once", "settings.DEFAULT_TAX_RATE" in (h.project / "pricing.py").read_text(encoding="utf-8") if (h.project / "pricing.py").exists() else False)
        time.sleep(0.8)
        h.shot("06_recovered_final.png")
        h.ui("-Action", "wheelshot", "-X", 900, "-Y", 500, "-Count", 6, "-Out", str(h.shots / "07_recovered_scrolled.png"))
        # registry cleanup + plugin errors
        def reg_cleared():
            try:
                return json.loads((h.runtime / "team-sessions.json").read_text(encoding="utf-8")).get("sessions") == {}
            except Exception:
                return False
        wait_until(reg_cleared, 8.0, 0.3)
        check("registry_cleared_after_recovery", reg_cleared(), (h.runtime / "team-sessions.json").read_text(encoding="utf-8")[:100] if (h.runtime / "team-sessions.json").exists() else "missing")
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
        except Exception:
            pass
    finally:
        if os.environ.get("KEEP_DESKTOP") != "1":
            h.stop()
        else:
            print("KEPT", h.root)
    (ev / "desktop-recovery-result.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print("RESULT", "PASS" if result.get("ok") else "FAIL", json.dumps(result.get("failures", [])), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
