#!/usr/bin/env python3
"""Solo-mode preservation test inside the real Athelia window (Milestone 2).

Boots the plugin with its default Solo mode, sends one ordinary prompt through the standard
composer path and verifies that the team plugin created nothing: no team run document, no team
sessions registry, no reviewer/developer session pair, no extra model calls, workspace untouched.
"""
import json, os, pathlib, shutil, sys, time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from desktop_harness import DesktopHarness
from test_team_desktop_e2e import EXE, EVIDENCE, db_snapshot, is_trusted, wait_for_home, wait_until, read_run_state

PROMPT = "In one short sentence, what does checkout.py do?"


def main():
    ev = EVIDENCE.parent / "desktop-solo"
    ev.mkdir(parents=True, exist_ok=True)
    h = DesktopHarness("solo-" + time.strftime("%H%M%S"), {}, EXE)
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
        h.shot("00_home_solo.png")
        check("home_ready", ready)
        # Confirm the default store mode stays Solo (no team run started by booting the plugin).
        states = db_snapshot(h.root) or {}
        ui_doc = states.get("arch03-ui")
        doc = states.get("arch03-doc")
        check("no_team_run_document_on_boot", doc is None, str(doc)[:120] if doc else "absent")
        check("no_team_run_on_boot", read_run_state(h.root)[1] is None)
        check("no_team_registry_on_boot", not (h.runtime / "team-sessions.json").exists())
        status, sess = h.api("GET", "/api/session")
        sess_items = (sess.get("data") if isinstance(sess, dict) and isinstance(sess.get("data"), list) else [])
        check("no_engine_sessions_on_boot", status == 200 and len(sess_items) == 0, "status=%s sessions=%d" % (status, len(sess_items)))
        check("no_model_calls_on_boot", len(h.mock_log()) == 0, "calls=%d" % len(h.mock_log()))
        # Trust the workspace, then send one ordinary prompt through the standard composer.
        if not is_trusted(h.root):
            h.click(972, 398)
            wait_until(lambda: is_trusted(h.root), 5.0)
        time.sleep(0.4)
        h.click(520, 250)
        time.sleep(0.3)
        h.paste(PROMPT)
        time.sleep(0.5)
        h.shot("01_solo_typed.png")
        h.click(1059, 291)
        # Wait for the engine to record one ordinary assistant reply to the prompt.
        def answered():
            st, js = h.api("GET", "/api/session")
            items = js.get("data") if isinstance(js, dict) and isinstance(js.get("data"), list) else []
            return len(items) >= 1 and len(h.mock_log()) >= 1
        got = wait_until(answered, 25.0, 0.6)
        time.sleep(2.0)
        h.shot("02_solo_response.png")
        check("solo_prompt_answered", got)
        status, sess = h.api("GET", "/api/session")
        sess_items = (sess.get("data") if isinstance(sess, dict) and isinstance(sess.get("data"), list) else [])
        ml = h.mock_log()
        roles = sorted(set(str(x.get("role")) for x in ml))
        check("single_normal_session", len(sess_items) == 1, "sessions=%d" % len(sess_items))
        check("ordinary_model_calls_only", len(ml) >= 1 and all(x.get("role") is None for x in ml), "calls=%d roles=%s (engine's normal Solo reply calls; no team prompts)" % (len(ml), roles))
        check("no_developer_or_reviewer_prompt", all(x.get("role") not in ("DEVELOPER", "REVIEWER") for x in ml), "roles=%s" % roles)
        check("no_team_registry_after_solo", not (h.runtime / "team-sessions.json").exists())
        key, run = read_run_state(h.root)
        check("no_team_run_after_solo", run is None, "key=%s" % key)
        pricing = (h.project / "pricing.py").read_text(encoding="utf-8") if (h.project / "pricing.py").exists() else ""
        check("workspace_untouched", "DEFAULT_TAX_RATE" not in pricing and "Tax rate for" not in pricing)
        result["solo"] = {"sessions": len(sess_items), "mock_calls": len(ml), "roles": roles, "ui_store": ui_doc}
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
    (ev / "desktop-solo-result.json").write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print("RESULT", "PASS" if result.get("ok") else "FAIL", json.dumps(result.get("failures", [])), flush=True)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
