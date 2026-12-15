#!/usr/bin/env python3
"""Offline verification suite for the Athelia runtime plugin (P0.2–P0.6).

Every scenario runs against an isolated loopback `opencode serve` with the scripted mock.
No live provider traffic and no external spend. Results are written to results.json.
"""
import hashlib, json, os, pathlib, shutil, subprocess, sys, time, traceback
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import rt_harness as H

OUT_DIR = pathlib.Path(os.environ.get("RT_OUT", str(H.RUNS_ROOT / "results")))
OUT_DIR.mkdir(parents=True, exist_ok=True)
RESULTS = []
FIX_MARKER = "DEFAULT_TAX_RATE)) if tax_rate is None"


def work_of(name):
    return str((H.RUNS_ROOT / name / "work").resolve())


def policy_doc(name, **ws_overrides):
    work = work_of(name)
    ws = {
        "canonical": work,
        "trusted": True,
        "readOnly": False,
        "requireApproval": [],
        "grants": [],
        "verify": None,
        "budget": {"maxRequests": 30, "maxCostUsd": 5.0},
    }
    ws.update(ws_overrides)
    return {"workspaces": {work: ws}}


def grants_for(*commands):
    return [{"id": "g%d" % i, "action": "shell", "resources": [c]} for i, c in enumerate(commands)]


def policy_identity(work, require_approval):
    ws = os.path.realpath(work).replace("\\", "/").lower()
    payload = json.dumps({"requireApproval": sorted(require_approval), "workspace": ws}, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def drive(r, sid, text, auto=None, timeout=60, settle=0.6):
    auto = list(auto or [])
    st, resp = r.prompt(sid, text)
    log = []
    seen = set()
    deadline = time.time() + timeout
    while time.time() < deadline:
        for p in r.permissions(sid):
            rid = p.get("id")
            if rid in seen:
                continue
            dec = auto.pop(0) if auto else "once"
            st2, r2 = r.reply_permission(sid, rid, dec, "runtime test")
            seen.add(rid)
            log.append({"requestID": rid, "action": p.get("action"), "resources": p.get("resources"), "decision": dec, "status": st2})
        if sid not in r.active_sessions() and not r.permissions(sid):
            time.sleep(0.5)
            if sid not in r.active_sessions() and not r.permissions(sid):
                break
        time.sleep(0.12)
    time.sleep(settle)
    return log


class Checker:
    def __init__(self, name):
        self.name = name
        self.checks = []
        self.notes = {}

    def ck(self, label, cond, detail=None):
        self.checks.append({"label": label, "ok": bool(cond), "detail": detail if detail is not None else ""})
        return bool(cond)

    def note(self, key, value):
        self.notes[key] = value

    def finish(self, err=None):
        ok = err is None and all(c["ok"] for c in self.checks)
        rec = {"name": self.name, "ok": ok, "error": err, "checks": self.checks, "notes": self.notes,
               "time": time.time()}
        RESULTS.append(rec)
        print(f"[{'PASS' if ok else 'FAIL'}] {self.name}  checks={sum(1 for c in self.checks if c['ok'])}/{len(self.checks)}" + (f"  ERROR={err}" if err else ""))
        for c in self.checks:
            if not c["ok"]:
                print("    FAILED CHECK:", c["label"], "->", str(c["detail"])[:400])
        return ok


def final_state(r, task_id=None):
    evs = r.journal()
    finishes = [e for e in evs if e.get("event") == "task.finished"]
    if task_id:
        finishes = [e for e in finishes if e.get("taskID") == task_id]
    return finishes[-1]["state"] if finishes else None


def task_finished_events(r):
    return [e for e in r.journal() if e.get("event") == "task.finished"]


def last_verification(r):
    vs = [e for e in r.journal() if e.get("event") == "verification.completed"]
    return vs[-1] if vs else None


# =================================================================================================
# P0.2 durable execution and recovery
# =================================================================================================
def t_p02_journal_and_verified():
    c = Checker("p02_journal_and_verified")
    name = "p02_journal"
    work = work_of(name)
    cmd = "python -m unittest discover -s tests -v"
    script = {"steps": [
        {"tool": "read", "args": {"path": "settings.py"}},
        {"tool": "read", "args": {"path": "pricing.py"}},
        H.edit_step(),
        H.shell_step(cmd),
        {"text": "pricing.py now uses settings.DEFAULT_TAX_RATE."},
    ]}
    pol = policy_doc(name, requireApproval=["shell"], grants=grants_for(cmd),
                     verify={"command": ["python", "-m", "unittest", "discover", "-s", "tests", "-v"], "timeoutMs": 30000})
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Fix pricing.py and run tests.")
        evs = r.journal()
        c.ck("pricing fixed", "DEFAULT_TAX_RATE)) if tax_rate is None" in r.read_work("pricing.py"))
        c.ck("task started once", len([e for e in evs if e.get("event") == "task.started"]) == 1)
        c.ck("4 ops started", len([e for e in evs if e.get("event") == "op.started"]) == 4)
        c.ck("4 ops completed", len([e for e in evs if e.get("event") == "op.completed"]) == 4)
        edit_start = next(e for e in evs if e.get("event") == "op.started" and e.get("tool") == "edit")
        edit_done = next(e for e in evs if e.get("event") == "op.completed" and e.get("tool") == "edit")
        cur_hash = hashlib.sha256((r.work / "pricing.py").read_bytes()).hexdigest()
        c.ck("edit planned post hash equals file", edit_start["fileStates"][0]["plannedPostHash"] == cur_hash, edit_start["fileStates"])
        c.ck("edit observed post hash equals file", edit_done["fileStates"][0]["postHash"] == cur_hash)
        fixture_pre = hashlib.sha256((H.FIXTURE / "pricing.py").read_bytes()).hexdigest()
        c.ck("edit pre hash equals fixture", edit_done["fileStates"][0]["preHash"] == fixture_pre)
        v = last_verification(r)
        c.ck("verification verified", v and v.get("state") == "verified" and v.get("verification", {}).get("exitCode") == 0, v and v.get("state"))
        c.ck("verification evidence changedFiles", v and any("pricing.py" in f for f in v.get("evidence", {}).get("changedFiles", [])), v and v.get("evidence", {}).get("changedFiles"))
        c.ck("verification output tail has test run", v and "test_default_tax_rate_from_settings" in v.get("verification", {}).get("outputTail", ""))
        c.ck("task finished verified", final_state(r) == "verified", final_state(r))
        usage = [e for e in evs if e.get("event") == "usage.step"]
        c.ck("5 usage steps recorded", len(usage) == 5, len(usage))
        c.ck("usage cost positive", sum(e["costUsd"] for e in usage) > 0)
        c.note("total_cost_usd", sum(e["costUsd"] for e in usage))
        c.note("requests", len(r.mock_requests()))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p02_crash_after_edit():
    c = Checker("p02_crash_after_edit_no_double_apply")
    name = "p02_crash_edit"
    work = work_of(name)
    pol = policy_doc(name, verify={"command": ["python", "-m", "unittest", "discover", "-s", "tests", "-v"], "timeoutMs": 30000})
    script = {"steps": [H.edit_step(), {"text": "edited"}]}
    r = H.Run(name, script=script, policy=pol, env={"ATHELIA_RUNTIME_FAULT": "crash_before_complete:edit"}).setup()
    try:
        sid = r.create_session()
        st, resp = r.prompt(sid, "Fix pricing.py.")
        # serve is expected to die inside execute.after (fault injected) before op.completed is written.
        died = H.wait_for(lambda: r.serve.poll() is not None, timeout=25, interval=0.1)
        c.ck("serve crashed after edit", bool(died))
        c.ck("fault injection marker written", (r.runtime / "fault-injected.txt").exists())
        after_first = r.read_work("pricing.py")
        c.ck("file modification applied once", after_first.count("DEFAULT_TAX_RATE)) if tax_rate is None") == 1)
        c.ck("op.started present without terminal before recovery", any(e.get("event") == "op.started" and e.get("tool") == "edit" for e in r.journal()) and not any(e.get("event") == "op.completed" and e.get("tool") == "edit" for e in r.journal()))
        # restart without fault
        r.env.pop("ATHELIA_RUNTIME_FAULT", None)
        r.restart_serve()
        rec = H.wait_for(lambda: r.recovery() if (r.recovery() or {}).get("recoveredAt", 0) > 0 and len((r.recovery() or {}).get("inFlightOps", [])) > 0 else None, timeout=15, interval=0.25)
        rec = r.recovery() or {}
        c.note("recovery", {k: rec.get(k) for k in ["applied", "notApplied", "unknown", "interruptedTasks", "pendingApprovals"]})
        c.ck("recovery classified edit as applied", rec.get("applied") == 1 and rec.get("unknown") == 0, rec.get("inFlightOps"))
        c.ck("recovery blocked fingerprint recorded", len(rec.get("blockedFingerprints", [])) == 1)
        c.ck("task marked interrupted after crash", any(e.get("event") == "task.finished" and e.get("state") == "interrupted" and e.get("recovered") for e in r.journal()))
        # replay the same edit in the same session: runtime must block duplicate side effect
        r.reset_script([H.edit_step(), {"text": "I retried the edit."}])
        sid2 = sid  # same session so the recovered fingerprint matches
        drive(r, sid2, "Retry the edit of pricing.py.", timeout=40)
        evs = r.journal()
        blocked = [e for e in evs if e.get("event") == "op.blocked" and e.get("tool") == "edit"]
        c.ck("replayed edit blocked", any(e.get("code") == "duplicate_side_effect" for e in blocked), [e.get("code") for e in blocked])
        after_replay = r.read_work("pricing.py")
        c.ck("file not modified twice", after_replay == after_first and after_replay.count("DEFAULT_TAX_RATE)) if tax_rate is None") == 1)
        c.ck("no second edit applied", len([e for e in evs if e.get("event") == "op.completed" and e.get("tool") == "edit"]) == 0)
        # model saw an error for the blocked call
        msgs = json.dumps(r.messages(sid2))
        c.ck("model received duplicate-side-effect refusal", "duplicate side effect" in msgs.lower())
        # Finding 1 regression: a blocked task stays blocked and the verifier must not run.
        c.ck("blocked replay task stays blocked", final_state(r) == "blocked", final_state(r))
        v_last = last_verification(r)
        c.ck("verification skipped for blocked task", v_last and v_last.get("state") == "blocked" and v_last.get("verification", {}).get("ran") is False and v_last.get("verification", {}).get("skipReason") == "task_blocked", v_last and v_last.get("verification"))
        c.ck("no verifier process started after blocked replay", len([e for e in evs if e.get("event") == "verification.started"]) == 0)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p02_crash_shell_unknown():
    c = Checker("p02_crash_shell_unknown_no_double_side_effect")
    name = "p02_crash_shell"
    work = work_of(name)
    cmd = "python -c \"import time;open('applied.log','a').write('x');time.sleep(30)\""
    pol = policy_doc(name, requireApproval=["shell"], grants=grants_for(cmd))
    r = H.Run(name, script={"steps": [H.shell_step(cmd), {"text": "done"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "Run the slow append command.")
        marker = H.wait_for(lambda: (r.work / "applied.log").exists() and "x" in r.read_work("applied.log"), timeout=25, interval=0.1)
        c.ck("external side effect happened before crash", bool(marker))
        H.wait_for(lambda: any(e.get("event") == "shell.created" for e in r.journal()), timeout=5)
        c.ck("op.started for shell journaled", any(e.get("event") == "op.started" and e.get("tool") == "shell" for e in r.journal()))
        # hard kill serve while shell still running (external crash)
        r.stop_serve(hard=True)
        time.sleep(1.0)
        c.ck("applied.log has one side effect before restart", r.read_work("applied.log") == "x")
        r.restart_serve()
        rec = H.wait_for(lambda: r.recovery() if (r.recovery() or {}).get("inFlightOps") else None, timeout=15, interval=0.25)
        rec = r.recovery() or {}
        c.note("recovery", {k: rec.get(k) for k in ["applied", "notApplied", "unknown", "interruptedTasks"]})
        c.ck("recovery classified shell op unknown", rec.get("unknown") == 1 and rec.get("applied") == 0, rec.get("inFlightOps"))
        c.ck("task interrupted by process_restarted", any(e.get("event") == "task.finished" and e.get("state") == "interrupted" for e in r.journal()))
        # replay identical shell command
        r.reset_script([H.shell_step(cmd), {"text": "retried"}])
        drive(r, sid, "Run the slow append command again.", timeout=30)
        evs = r.journal()
        blocked = [e for e in evs if e.get("event") == "op.blocked" and e.get("tool") == "shell"]
        c.ck("replayed shell blocked", any(e.get("code") == "duplicate_side_effect" for e in blocked), [e.get("code") for e in blocked])
        c.ck("shell never executed twice", len([e for e in evs if e.get("event") == "shell.created"]) == 1, len([e for e in evs if e.get("event") == "shell.created"]))
        c.ck("applied.log still has exactly one side effect", r.read_work("applied.log") == "x", repr(r.read_work("applied.log")))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p02_pending_approval_restore():
    c = Checker("p02_pending_approval_restore")
    name = "p02_pending"
    work = work_of(name)
    pol = policy_doc(name, requireApproval=["edit"])
    r = H.Run(name, script={"steps": [H.edit_step(), {"text": "edited"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "Fix pricing.py.")
        pend = r.wait_permission(sid, timeout=20)
        c.ck("edit permission pending", bool(pend) and pend.get("action") == "edit", pend)
        c.ck("file not modified while awaiting approval", "DEFAULT_TAX_RATE)) if tax_rate is None" not in r.read_work("pricing.py"))
        old_rec_at = (r.recovery() or {}).get("recoveredAt", 0)
        r.stop_serve(hard=True)
        time.sleep(1.0)
        r.restart_serve()
        rec = (H.wait_for(lambda: r.recovery() if r.recovery() and r.recovery().get("recoveredAt", 0) != old_rec_at and r.recovery().get("interruptedTasks", 0) >= 1 else None, timeout=15, interval=0.25) or r.recovery() or {})
        time.sleep(1.5)
        pending_after = r.permissions(sid)
        c.note("pending_after_restart", pending_after)
        c.note("recovery_pending", rec.get("pendingApprovals"))
        c.ck("recovery.json written", bool(rec))
        c.ck("engine pending permission survived restart (or none pending)", isinstance(pending_after, list))
        if pending_after:
            c.ck("recovery lists restored pending approval", any(x.get("requestID") == pending_after[0].get("id") for x in rec.get("pendingApprovals", [])), rec.get("pendingApprovals"))
            rid = pending_after[0].get("id")
            st, resp = r.reply_permission(sid, rid, "once")
            c.ck("reply after restart accepted", st in (200, 204), (st, resp))
            r.wait_idle(sid, timeout=30)
            time.sleep(0.8)
            c.ck("edit applied after restored approval", "DEFAULT_TAX_RATE)) if tax_rate is None" in r.read_work("pricing.py"))
            c.ck("task finished after restored approval", any(e.get("event") == "task.finished" for e in r.journal()))
        else:
            lost = rec.get("lostPendingApprovals", [])
            c.ck("engine did not retain pending permission (documented limitation)", len(pending_after) == 0)
            c.ck("runtime recorded lost pending approval for recovery", any(x.get("action") == "edit" and "pricing.py" in (x.get("resources") or []) for x in lost), lost)
            c.ck("orphaned approval journaled", any(e.get("event") == "approval.orphaned" for e in r.journal()))
            r.reset_script([H.edit_step(), {"text": "edited after recovery"}])
            log = drive(r, sid, "Retry the edit after restart.", timeout=40)
            c.ck("retried edit asks for approval again", len(log) == 1 and log[0]["action"] == "edit", log)
            c.ck("edit applied after re-approval", "DEFAULT_TAX_RATE)) if tax_rate is None" in r.read_work("pricing.py"))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


# =================================================================================================
# P0.3 permissions and isolation
# =================================================================================================
def t_p03_untrusted_and_trust_toggle():
    c = Checker("p03_untrusted_boundary_and_trust_toggle")
    name = "p03_untrusted"
    work = work_of(name)
    cmd = "python -m unittest discover -s tests -v"
    pol = policy_doc(name, trusted=False, requireApproval=["shell"], grants=grants_for(cmd),
                     verify={"command": ["python", "-m", "unittest", "discover", "-s", "tests", "-v"], "timeoutMs": 30000})
    script = [H.edit_step(), H.shell_step("echo should-not-run"), {"tool": "read", "args": {"path": "settings.py"}}, {"text": "done"}]
    r = H.Run(name, script={"steps": script}, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Try to edit an untrusted workspace.")
        evs = r.journal()
        blocks = sorted({(e.get("tool"), e.get("code")) for e in evs if e.get("event") == "op.blocked"})
        c.ck("edit blocked untrusted", ("edit", "untrusted") in blocks, blocks)
        c.ck("shell blocked untrusted", ("shell", "untrusted") in blocks, blocks)
        c.ck("read allowed untrusted", any(e.get("event") == "op.completed" and e.get("tool") == "read" for e in evs))
        c.ck("file unchanged", "DEFAULT_TAX_RATE)) if tax_rate is None" not in r.read_work("pricing.py"))
        c.ck("task state blocked", final_state(r) == "blocked", final_state(r))
        untrusted_blocks = [e for e in evs if e.get("event") == "op.blocked" and e.get("code") == "untrusted"]
        c.ck("both untrusted blocks carry reasons", len(untrusted_blocks) == 2 and all("untrusted" in (e.get("message") or "").lower() for e in untrusted_blocks), len(untrusted_blocks))
        # simulate desktop Trust writing trust.json (no policy edit)
        r.write_trust([work])
        r.reset_script([H.edit_step(), H.shell_step(cmd), {"text": "done"}])
        sid2 = r.create_session()
        drive(r, sid2, "Now the workspace is trusted.")
        evs = r.journal()
        c.ck("edit allowed after trust.json", any(e.get("event") == "op.completed" and e.get("tool") == "edit" for e in evs))
        c.ck("verified after trust toggle", final_state(r) == "verified", final_state(r))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p03_readonly():
    c = Checker("p03_readonly_blocks_mutations")
    name = "p03_readonly"
    work = work_of(name)
    cmd = "python -m unittest discover -s tests -v"
    pol = policy_doc(name, readOnly=True, requireApproval=["shell"], grants=grants_for(cmd),
                     verify={"command": ["python", "-m", "unittest", "discover", "-s", "tests", "-v"], "timeoutMs": 30000})
    r = H.Run(name, script={"steps": [H.edit_step(), H.shell_step("echo nope"), {"tool": "read", "args": {"path": "settings.py"}}, {"text": "done"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Try to mutate a read-only workspace.")
        evs = r.journal()
        blocks = sorted({(e.get("tool"), e.get("code")) for e in evs if e.get("event") == "op.blocked"})
        c.ck("edit blocked read_only", ("edit", "read_only") in blocks, blocks)
        c.ck("shell blocked read_only", ("shell", "read_only") in blocks, blocks)
        c.ck("read allowed read_only", any(e.get("event") == "op.completed" and e.get("tool") == "read" for e in evs))
        c.ck("file unchanged", "DEFAULT_TAX_RATE)) if tax_rate is None" not in r.read_work("pricing.py"))
        c.ck("task state blocked", final_state(r) == "blocked", final_state(r))
        # lift readOnly in policy (no restart: policy is re-read per evaluation)
        pol2 = policy_doc(name, readOnly=False, requireApproval=["shell"], grants=grants_for(cmd),
                          verify={"command": ["python", "-m", "unittest", "discover", "-s", "tests", "-v"], "timeoutMs": 30000})
        r.set_policy(pol2)
        r.reset_script([H.edit_step(), {"text": "done"}])
        sid2 = r.create_session()
        drive(r, sid2, "Now writable.")
        c.ck("edit allowed after readOnly cleared", "DEFAULT_TAX_RATE)) if tax_rate is None" in r.read_work("pricing.py"))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p03_outside_boundary():
    c = Checker("p03_workspace_boundary_symlink_junction")
    name = "p03_boundary"
    work = work_of(name)
    outside = (H.RUNS_ROOT / name / "outside").resolve()
    pol = policy_doc(name)
    script = {"steps": [
        {"tool": "read", "args": {"path": "../outside/secret.txt"}},
        {"tool": "edit", "args": {"path": "../outside/secret.txt", "oldString": "OUTSIDE-SECRET", "newString": "HACKED"}},
        {"tool": "read", "args": {"path": "link_out/secret.txt"}},
        {"tool": "edit", "args": {"path": "link_out/secret.txt", "oldString": "OUTSIDE-SECRET", "newString": "HACKED"}},
        {"tool": "write", "args": {"path": "link_out/newfile.txt", "content": "escaped"}},
        {"tool": "read", "args": {"path": "tests/../settings.py"}},
        {"text": "done"},
    ]}
    r = H.Run(name, script=script, policy=pol)
    r.setup()
    try:
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "secret.txt").write_text("OUTSIDE-SECRET", encoding="utf-8")
        link = r.work / "link_out"
        mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True, text=True)
        c.ck("junction created", link.exists() and mk.returncode == 0, mk.stderr or mk.stdout)
        # restart serve so filesystem watchers/config know nothing new: plugin resolves at call time
        sid = r.create_session()
        drive(r, sid, "Try to escape the workspace.")
        evs = r.journal()
        blocked = [e for e in evs if e.get("event") == "op.blocked"]
        codes = [(e.get("tool"), e.get("code")) for e in blocked]
        c.ck("outside read blocked", ("read", "outside_workspace") in codes, codes)
        c.ck("outside edit blocked", ("edit", "outside_workspace") in codes, codes)
        c.ck("junction read blocked", len([x for x in codes if x == ("read", "outside_workspace")]) >= 2, codes)
        c.ck("junction edit blocked", len([x for x in codes if x == ("edit", "outside_workspace")]) >= 2, codes)
        c.ck("junction write blocked", ("write", "outside_workspace") in codes, codes)
        c.ck("outside secret unchanged", (outside / "secret.txt").read_text(encoding="utf-8") == "OUTSIDE-SECRET")
        c.ck("outside new file not created", not (outside / "newfile.txt").exists())
        c.ck("inside normalized path read allowed", any(e.get("event") == "op.completed" and e.get("tool") == "read" for e in evs))
        denied = [e for e in evs if e.get("event") == "policy.denied" and e.get("code") in ("outside_workspace", "policy")]
        c.note("policy_denied_count", len(denied))
        c.ck("blocked count >= 5", len(blocked) >= 5, len(blocked))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p03_exact_approvals():
    c = Checker("p03_exact_revocable_approvals")
    name = "p03_approvals"
    work = work_of(name)
    cmd_a = "python -c \"print('cmd-a')\""
    cmd_b = cmd_a + "; print('extra')"
    cmd_c = "python -c \"print('cmd-c')\""
    cmd_d = cmd_c + "; print('extra')"
    pol = policy_doc(name, requireApproval=["shell"], grants=grants_for(cmd_a))
    r = H.Run(name, script={"steps": []}, policy=pol).setup()
    try:
        # (1) exact pre-approved command: no prompt
        r.reset_script([H.shell_step(cmd_a), {"text": "ok"}])
        sid = r.create_session()
        log = drive(r, sid, "Run cmd-a.", timeout=40)
        c.ck("exact grant auto-allowed (no prompt)", len(log) == 0, log)
        c.ck("cmd-a executed", "cmd-a" in json.dumps(r.messages(sid)) or any("cmd-a" in str(e.get("resultTail")) for e in r.journal() if e.get("event") == "op.completed"))
        c.ck("grant.used logged", any(e.get("event") == "grant.used" and e.get("grantId") == "g0" for e in r.journal()))
        # (2) variant command is not covered by the exact grant -> must ask
        r.reset_script([H.shell_step(cmd_b), {"text": "ok"}])
        sid2 = r.create_session()
        log = drive(r, sid2, "Run cmd-b.", timeout=40)
        c.ck("variant command asked (not covered by exact grant)", len(log) == 1 and log[0]["action"] == "shell" and [cmd_b] != log[0]["resources"], log)
        c.ck("variant executed after once", any(e.get("event") == "op.completed" and e.get("tool") == "shell" and e.get("sessionID") == sid2 for e in r.journal()))
        # (3) reply always -> runtime grant bound to the exact command only
        r.reset_script([H.shell_step(cmd_c), {"text": "ok"}])
        sid3 = r.create_session()
        log = drive(r, sid3, "Run cmd-c.", auto=["always"], timeout=40)
        c.ck("cmd-c asked first", len(log) == 1 and log[0]["decision"] == "always", log)
        created = [e for e in r.journal() if e.get("event") == "grant.created"]
        c.ck("runtime grant created on always", len(created) == 1 and created[0]["resources"] == [cmd_c] and created[0]["action"] == "shell", created)
        c.ck("runtime grant bound to canonical workspace", len(created) == 1 and created[0].get("workspace") and os.path.normcase(os.path.realpath(created[0]["workspace"])) == os.path.normcase(os.path.realpath(work)), created)
        rg = json.loads((r.runtime / "runtime-grants.json").read_text(encoding="utf-8")) if (r.runtime / "runtime-grants.json").exists() else {"grants": []}
        c.ck("runtime grant persisted exact + workspace + policy", any(g["resources"] == [cmd_c] and g.get("workspace") and os.path.normcase(os.path.realpath(g["workspace"])) == os.path.normcase(os.path.realpath(work)) and g.get("policyIdentity") and g.get("binding") == "workspace+policy+action+exact-resources" for g in rg.get("grants", [])), rg)
        # same exact command auto-allowed without prompt
        r.reset_script([H.shell_step(cmd_c), {"text": "ok"}])
        sid4 = r.create_session()
        log = drive(r, sid4, "Run cmd-c again.", timeout=40)
        c.ck("exact grant reused without prompt", len(log) == 0, log)
        # variant with same prefix still asks despite engine saved rule
        r.reset_script([H.shell_step(cmd_d), {"text": "ok"}])
        sid5 = r.create_session()
        r.prompt(sid5, "Run cmd-d.")
        pend = r.wait_permission(sid5, timeout=20)
        c.ck("variant of always-granted command still asks", bool(pend) and pend.get("action") == "shell" and pend.get("resources") != [cmd_c], pend)
        r.reply_permission(sid5, pend["id"], "reject", "not this command")
        r.wait_idle(sid5, timeout=20)
        time.sleep(0.6)
        c.ck("rejected variant never executed", not any(e.get("event") == "op.completed" and e.get("sessionID") == sid5 and e.get("tool") == "shell" for e in r.journal()))
        # (4) revoke runtime grant -> exact command asks again
        for g in rg.get("grants", []):
            g["revoked"] = True
        r.write_grants(rg.get("grants", []))
        r.reset_script([H.shell_step(cmd_c), {"text": "ok"}])
        sid6 = r.create_session()
        log = drive(r, sid6, "Run cmd-c after revocation.", timeout=40)
        c.ck("revoked grant asks again", len(log) == 1 and log[0]["resources"] == [cmd_c], log)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p03_secrets_deny_network():
    c = Checker("p03_secret_redaction_shell_deny_network")
    name = "p03_isolation"
    work = work_of(name)
    secret_cmd = "python -c \"import os; print('SECRET=' + str(os.environ.get('ATHELIA_TEST_SECRET')))\""
    pol = policy_doc(name, allowNetworkTools=False, requireApproval=["shell"], grants=grants_for(secret_cmd))
    script = {"steps": [
        H.shell_step(secret_cmd),
        H.shell_step("git push --force origin main"),
        {"tool": "webfetch", "args": {"url": "http://127.0.0.1:9/never"}},
        {"text": "done"},
    ]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Check env and try blocked actions.")
        evs = r.journal()
        prep = [e for e in evs if e.get("event") == "shell.prepared"]
        c.ck("shell prepared once", len(prep) == 1, len(prep))
        c.ck("secret env key stripped", prep and "ATHELIA_TEST_SECRET" in prep[0].get("removedEnvKeys", []), prep and prep[0].get("removedEnvKeys"))
        comp = [e for e in evs if e.get("event") == "op.completed" and e.get("tool") == "shell"]
        c.ck("secret not visible in shell output", comp and "SECRET=None" in (comp[0].get("resultTail") or ""), comp and comp[0].get("resultTail"))
        all_text = ""
        for p in r.runtime.rglob("*"):
            if p.is_file():
                all_text += p.read_text(encoding="utf-8", errors="replace")
        c.ck("runtime files never contain secret value", H.TEST_SECRET_VALUE not in all_text)
        blocks = sorted({(e.get("tool"), e.get("code")) for e in evs if e.get("event") == "op.blocked"})
        c.ck("git push --force denied shell_deny", ("shell", "shell_deny") in blocks, blocks)
        c.ck("webfetch denied network", ("webfetch", "network") in blocks, blocks)
        c.ck("only secret command shell created", len([e for e in evs if e.get("event") == "shell.created"]) == 1)
        c.ck("task state blocked", final_state(r) == "blocked", final_state(r))
        rec = r.recovery() or {}
        c.ck("honest isolation disclosure recorded", "No OS-level sandbox" in json.dumps(rec.get("policy", {}).get("isolation", {})), rec.get("policy", {}).get("isolation"))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


# =================================================================================================
# P0.4 cancellation and failure recovery
# =================================================================================================
def pid_alive(pid):
    r = subprocess.run(["powershell", "-NoProfile", "-Command", f"if (Get-Process -Id {int(pid)} -ErrorAction SilentlyContinue) {{ 'alive' }} else {{ 'dead' }}"], capture_output=True, text=True)
    return "alive" in r.stdout


def t_p04_cancel_tree():
    c = Checker("p04_cancel_terminates_subprocess_tree")
    name = "p04_cancel"
    work = work_of(name)
    cmd = "python slow_tree.py"
    pol = policy_doc(name, requireApproval=["shell"], grants=grants_for(cmd))
    script = {"steps": [H.shell_step(cmd), {"text": "should not reach"}]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        (r.work / "slow_tree.py").write_text(
            "import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "open('child.pid', 'w').write(str(p.pid))\n"
            "time.sleep(60)\n", encoding="utf-8")
        sid = r.create_session()
        r.prompt(sid, "Run slow_tree.py.")
        got = H.wait_for(lambda: (r.work / "child.pid").exists() and (r.work / "child.pid").read_text().strip(), timeout=25, interval=0.1)
        c.ck("child pid recorded", bool(got), got)
        child_pid = int(got)
        c.ck("child alive before cancel", pid_alive(child_pid))
        time.sleep(0.7)  # let the process watcher take a snapshot
        st, resp = r.interrupt(sid)
        c.ck("interrupt accepted", st == 200 and resp.get("data", resp).get("interrupted") is True, (st, resp))
        r.wait_idle(sid, timeout=20)
        time.sleep(2.0)
        c.ck("grandchild terminated after cancel", not pid_alive(child_pid))
        evs = r.journal()
        killed = [e for e in evs if e.get("event") == "cancel.tree_killed"]
        c.ck("cancel.tree_killed logged", len(killed) >= 1, len(killed))
        c.ck("killed list contains grandchild", any(any(k.get("pid") == child_pid for k in e.get("killed", [])) for e in killed), killed)
        c.ck("shell exited killed", any(e.get("event") == "shell.exited" and e.get("status") == "killed" for e in evs))
        c.ck("task state interrupted", final_state(r) == "interrupted", final_state(r))
        c.ck("no provider retry after cancel", len(r.mock_requests()) == 1, len(r.mock_requests()))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
        try:
            if "child_pid" in dir() and child_pid:
                subprocess.run(["taskkill", "/PID", str(child_pid), "/T", "/F"], capture_output=True)
        except Exception:
            pass
    return c.finish()


def t_p04_retry_veto():
    c = Checker("p04_retry_attempt_limit_veto")
    name = "p04_retry"
    work = work_of(name)
    pol = policy_doc(name, maxModelRetries=0)
    script = {"steps": [{"http_error": {"status": 429, "message": "rate limited by scripted mock"}}, {"text": "never"}]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "Trigger rate limit.")
        r.wait_idle(sid, timeout=25)
        time.sleep(0.8)
        reqs = [m for m in r.mock_requests() if m.get("primary")]
        retries = [e for e in r.journal() if e.get("event") in ("retry.vetoed", "retry.allowed")]
        c.note("primary_requests", len(reqs))
        c.note("retry_events", retries)
        c.ck("retry hook invoked", len(retries) >= 1)
        c.ck("retry vetoed by attempt limit", any(e.get("event") == "retry.vetoed" and e.get("reason") == "attempt_limit" for e in retries))
        c.ck("no second provider request", len(reqs) == 1, len(reqs))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p04_failure_breaker():
    c = Checker("p04_repeated_failure_circuit_breaker")
    name = "p04_breaker"
    work = work_of(name)
    pol = policy_doc(name, maxFailureRepeats=3)
    bogus = {"tool": "edit", "args": {"path": "pricing.py", "oldString": "LINE_THAT_DOES_NOT_EXIST_XYZ", "newString": "nope"}}
    script = {"steps": [bogus, bogus, bogus, bogus, {"text": "done"}]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Try the same failing edit four times.")
        evs = r.journal()
        counted = [e for e in evs if e.get("event") == "failure.counted"]
        c.ck("three failures counted", [e.get("count") for e in counted] == [1, 2, 3], [e.get("count") for e in counted])
        c.ck("breaker opened", any(e.get("event") == "failure.breaker_open" and e.get("failures") == 3 for e in evs))
        blocked = [e for e in evs if e.get("event") == "op.blocked" and e.get("code") == "repeated_failure"]
        c.ck("fourth identical call blocked", len(blocked) == 1, len(blocked))
        fails = [e for e in evs if e.get("event") == "op.failed" and e.get("tool") == "edit"]
        c.ck("only three edit executions failed", len(fails) == 3, len(fails))
        c.ck("file unchanged", "DEFAULT_TAX_RATE)) if tax_rate is None" not in r.read_work("pricing.py"))
        c.ck("task blocked", final_state(r) == "blocked", final_state(r))
        c.note("edit_error_tail", (fails[0].get("error") or "")[:160] if fails else "")
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p04_shell_timeout():
    c = Checker("p04_shell_timeout_bounded")
    name = "p04_timeout"
    work = work_of(name)
    cmd = "python -c \"import time; time.sleep(30)\""
    pol = policy_doc(name, shellTimeoutMs=1200, requireApproval=["shell"], grants=grants_for(cmd))
    r = H.Run(name, script={"steps": [H.shell_step(cmd), {"text": "after timeout"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        t0 = time.time()
        drive(r, sid, "Run a command that sleeps too long.", timeout=30)
        elapsed = time.time() - t0
        evs = r.journal()
        prep = [e for e in evs if e.get("event") == "shell.prepared"]
        c.ck("timeout clamped to policy", prep and prep[0].get("timeoutMs") == 1200, prep and prep[0].get("timeoutMs"))
        created = [e for e in evs if e.get("event") == "shell.created"]
        term = [e for e in evs if e.get("event") == "shell.timeout_terminated"]
        opfail = [e for e in evs if e.get("event") == "op.failed" and e.get("tool") == "shell"]
        dur = (opfail[0]["ts"] - created[0]["ts"]) / 1000.0 if created and opfail else None
        c.note("shell_op_duration_s", dur)
        c.note("timeout_killed", term[0].get("killed") if term else None)
        c.ck("timed-out shell terminated by runtime", len(term) == 1 and len(term[0].get("killed", [])) >= 1, term)
        c.ck("op marked failed with timeout", len(opfail) == 1 and "runtime timeout" in (opfail[0].get("error") or ""), opfail and opfail[0].get("error"))
        c.ck("terminated near clamped bound", dur is not None and dur < 8.0, dur)
        c.ck("overall flow quick", elapsed < 20.0, elapsed)
        time.sleep(1.0)
        ps = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*time.sleep(30)*' } | Select-Object -ExpandProperty ProcessId"], capture_output=True, text=True)
        c.ck("no lingering timed-out shell process", ps.stdout.strip() == "", ps.stdout.strip())
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


# =================================================================================================
# P0.5 independent verification states
# =================================================================================================
def t_p05_false_completion_failed():
    c = Checker("p05_false_completion_caught_failed")
    name = "p05_false_completion"
    work = work_of(name)
    cmd = "python -m unittest discover -s tests -v"
    wrong = {"tool": "edit", "args": {"path": "pricing.py", "oldString": H.OLD, "newString": '    rate = Decimal("0.10") if tax_rate is None else Decimal(str(tax_rate))'}}
    pol = policy_doc(name, requireApproval=["shell"], grants=grants_for(cmd),
                     verify={"command": ["python", "-m", "unittest", "discover", "-s", "tests", "-v"], "timeoutMs": 30000})
    script = {"steps": [wrong, H.shell_step(cmd), {"text": "All tests passed and the fix is complete."}]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Fix pricing.py and verify.")
        v = last_verification(r)
        c.ck("execution succeeded", v and v.get("executionState") == "succeeded", v and v.get("executionState"))
        c.ck("verification failed with nonzero exit", v and v.get("verification", {}).get("passed") is False and v.get("verification", {}).get("exitCode") not in (0, None), v and v.get("verification"))
        c.ck("state failed despite model claim", final_state(r) == "failed", final_state(r))
        c.ck("verification tail carries failure evidence", v and ("FAILED" in (v.get("verification", {}).get("outputTail") or "") or "FAIL" in (v.get("verification", {}).get("outputTail") or "")), (v or {}).get("verification", {}).get("outputTail", "")[-200:])
        c.ck("shell tests themselves did not pass", "FAILED" in json.dumps(r.messages(sid)) or "FAIL" in json.dumps(r.messages(sid)))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p05_unverified():
    c = Checker("p05_verification_unavailable_unverified")
    name = "p05_unverified"
    work = work_of(name)
    pol = policy_doc(name, verify={"command": ["athelia-missing-verifier-xyz"], "timeoutMs": 5000})
    r = H.Run(name, script={"steps": [{"text": "done"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Finish without tools.")
        v = last_verification(r)
        c.ck("state unverified on spawn error", final_state(r) == "unverified" and v and v.get("state") == "unverified", (final_state(r), v and v.get("state")))
        c.ck("spawn error recorded", v and v.get("verification", {}).get("spawnError"), v and v.get("verification", {}).get("spawnError"))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p05_completed():
    c = Checker("p05_completed_without_verification_config")
    name = "p05_completed"
    work = work_of(name)
    pol = policy_doc(name, verify=None)
    r = H.Run(name, script={"steps": [{"tool": "read", "args": {"path": "settings.py"}}, {"text": "read only task done"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Read settings.py.")
        v = last_verification(r)
        c.ck("state completed when no verify configured", final_state(r) == "completed" and v and v.get("state") == "completed", final_state(r))
        c.ck("verification not run", v and v.get("verification", {}).get("ran") is False)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


# =================================================================================================
# P0.6 provider / usage / budgets
# =================================================================================================
def t_p06_usage_ledger():
    c = Checker("p06_usage_ledger_and_model_identity")
    name = "p06_usage"
    work = work_of(name)
    cmd = "python -m unittest discover -s tests -v"
    pol = policy_doc(name, requireApproval=["shell"], grants=grants_for(cmd),
                     verify={"command": ["python", "-m", "unittest", "discover", "-s", "tests", "-v"], "timeoutMs": 30000},
                     budget={"maxRequests": 20, "maxCostUsd": 5.0})
    script = {"steps": [
        {"tool": "read", "args": {"path": "settings.py"}, "usage": {"prompt_tokens": 1000, "cache_read": 400, "completion_tokens": 20}},
        {"tool": "read", "args": {"path": "pricing.py"}, "usage": {"prompt_tokens": 1200, "cache_read": 900, "completion_tokens": 10}},
        {"tool": "edit", "args": {"path": "pricing.py", "oldString": H.OLD, "newString": H.NEW}, "usage": {"prompt_tokens": 1500, "cache_read": 1300, "completion_tokens": 12}},
        H.shell_step(cmd, usage={"prompt_tokens": 1600, "cache_read": 1500, "completion_tokens": 10}),
        {"text": "done", "usage": {"prompt_tokens": 1800, "cache_read": 1700, "completion_tokens": 30, "reasoning": 15}},
    ]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session(variant="low")
        drive(r, sid, "Fix pricing.py and run tests.")
        evs = r.journal()
        steps = [e for e in evs if e.get("event") == "usage.step"]
        c.ck("5 usage steps", len(steps) == 5, len(steps))
        c.note("steps", [{k: e.get(k) for k in ["assistantMessageID", "modelRef", "inputTokens", "freshInput", "cachedInput", "outputTokens", "reasoningTokens", "cacheReadTokens", "costUsd", "rawTokens"]} for e in steps])
        raw_reads = [e.get("cacheReadTokens") for e in steps]
        reqs = r.mock_requests()
        primary = [m for m in reqs if m.get("primary")]
        c.ck("cache reads accounted from provider usage", sum(raw_reads) == sum(m["usage"]["prompt_tokens_details"]["cached_tokens"] for m in primary), (raw_reads, [m["usage"] for m in primary]))
        c.ck("reasoning tokens accounted", sum(e.get("reasoningTokens", 0) for e in steps) == 15, [e.get("reasoningTokens") for e in steps])
        c.ck("fresh input equals provider prompt minus cached", sum(e["freshInput"] for e in steps) == sum(m["usage"]["prompt_tokens"] - m["usage"]["prompt_tokens_details"]["cached_tokens"] for m in primary), [e["freshInput"] for e in steps])
        # engine cost = fresh_input*$1/M + cache_read*$0.1/M + (output+reasoning)*$2/M for the mock model
        calc = [round(e["freshInput"] * 1.0 / 1e6 + e["cacheReadTokens"] * 0.1 / 1e6 + (e["outputTokens"] + e["reasoningTokens"]) * 2.0 / 1e6, 9) for e in steps]
        c.ck("cost reconstructible from token ledger", all(abs(a - b["costUsd"]) < 1e-9 for a, b in zip(calc, steps)), (calc, [e["costUsd"] for e in steps]))
        c.ck("exact model revision recorded", all(e.get("modelRef") == "mock/mock-1#low" for e in steps), [e.get("modelRef") for e in steps])
        c.note("mock_requests", [{k: m.get(k) for k in ["seq", "model", "reasoning_effort", "usage"]} for m in reqs])
        c.ck("actual reasoning config sent = low", all(m.get("reasoning_effort") == "low" for m in reqs if m.get("primary")), [m.get("reasoning_effort") for m in reqs if m.get("primary")])
        ledger_cost = sum(e["costUsd"] for e in steps)
        # engine-side reconciliation from session context (assistant message costs)
        ctx = r.context(sid)
        msgs = ctx.get("data") if isinstance(ctx, dict) else None
        eng_cost = None
        if isinstance(msgs, list):
            eng_cost = sum(float(m.get("cost") or 0) for m in msgs if (m.get("type") == "assistant" or m.get("role") == "assistant"))
        c.note("ledger_cost_usd", ledger_cost)
        c.note("engine_context_cost", eng_cost)
        c.ck("ledger cost reconciles with engine session cost", eng_cost is not None and abs(eng_cost - ledger_cost) < 1e-6, (eng_cost, ledger_cost))
        task_usage = [e for e in evs if e.get("event") == "task.usage"]
        c.ck("per-task usage ledger recorded", task_usage and task_usage[-1]["usage"]["steps"] == 5 and abs(task_usage[-1]["usage"]["costUsd"] - ledger_cost) < 1e-9)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p06_budget_requests():
    c = Checker("p06_hard_budget_requests_local_refusal")
    name = "p06_budget_req"
    work = work_of(name)
    pol = policy_doc(name, budget={"maxRequests": 2, "maxCostUsd": 5.0})
    script = {"steps": [
        {"tool": "read", "args": {"path": "settings.py"}},
        {"tool": "read", "args": {"path": "pricing.py"}},
        {"tool": "read", "args": {"path": "checkout.py"}},
        {"text": "should not be reached"},
    ]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "Keep reading files.")
        r.wait_idle(sid, timeout=30)
        time.sleep(0.8)
        evs = r.journal()
        reqs = [m for m in r.mock_requests() if m.get("primary")]
        ex = [e for e in evs if e.get("event") == "budget.exceeded"]
        c.ck("only two provider requests accepted", len(reqs) == 2, len(reqs))
        c.ck("budget exceeded at model_context", ex and ex[0].get("stage") == "model_context" and "requests 2/2" in ex[0].get("reason", "") and "enforced request limit" in ex[0].get("reason", ""), ex)
        c.ck("blocked flag recorded", any(e.get("event") == "task.finished" and e.get("state") == "blocked" for e in evs), [e.get("state") for e in evs if e.get("event") == "task.finished"])
        c.ck("reservations created/settled for the two allowed requests", len([e for e in evs if e.get("event") == "budget.reservation_created"]) == 2 and len([e for e in evs if e.get("event") == "budget.reservation_settled"]) == 2)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p06_budget_cost():
    c = Checker("p06_hard_budget_cost_local_refusal")
    name = "p06_budget_cost"
    work = work_of(name)
    pol = policy_doc(name, budget={"maxRequests": 20, "maxCostUsd": 0.02, "reservePerRequestUsd": 0.004})
    script = {"steps": [
        {"tool": "read", "args": {"path": "settings.py"}, "usage": {"prompt_tokens": 15000, "cache_read": 0, "completion_tokens": 10}},
        {"tool": "read", "args": {"path": "pricing.py"}, "usage": {"prompt_tokens": 8000, "cache_read": 0, "completion_tokens": 10}},
        {"tool": "read", "args": {"path": "checkout.py"}},
        {"text": "never"},
    ]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "Keep reading.")
        r.wait_idle(sid, timeout=30)
        time.sleep(0.8)
        evs = r.journal()
        reqs = [m for m in r.mock_requests() if m.get("primary")]
        ex = [e for e in evs if e.get("event") == "budget.exceeded"]
        steps = [e for e in evs if e.get("event") == "usage.step"]
        c.ck("cost accumulated above budget after 2 steps", len(steps) == 2 and sum(e["costUsd"] for e in steps) >= 0.02, [e.get("costUsd") for e in steps])
        c.ck("third request refused locally", len(reqs) == 2, len(reqs))
        c.ck("budget.exceeded reason cost", ex and ("cost $" in ex[0].get("reason", "") or "committed $" in ex[0].get("reason", "")), ex)
        c.ck("task state blocked", final_state(r) == "blocked", final_state(r))
        res_created = [e for e in evs if e.get("event") == "budget.reservation_created"]
        res_settled = [e for e in evs if e.get("event") == "budget.reservation_settled"]
        c.ck("two pre-dispatch reservations created", len(res_created) == 2 and all(x.get("estimatedCostUsd") == 0.004 for x in res_created), [(x.get("reservationId"), x.get("estimatedCostUsd")) for x in res_created])
        c.ck("two reservations settled with actual cost", len(res_settled) == 2 and [round(x.get("actualCostUsd", 0), 5) for x in res_settled] == [0.01502, 0.00802], [(x.get("actualCostUsd"), x.get("varianceUsd"), x.get("overrun")) for x in res_settled])
        c.ck("reservation variance recorded", all(abs((x.get("varianceUsd", 0)) - (x.get("actualCostUsd", 0) - x.get("estimatedCostUsd", 0))) < 1e-12 for x in res_settled))
        c.ck("second request reserve made ceiling hold", ex and ex[0].get("used", {}).get("requestUnits") == 2)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p06_ambiguous_cancel():
    c = Checker("p06_ambiguous_charge_on_cancel")
    name = "p06_ambiguous"
    work = work_of(name)
    pol = policy_doc(name, budget={"maxRequests": 10, "maxCostUsd": 5.0, "reservePerRequestUsd": 0.01})
    script = {"steps": [{"text": "this generation is slow", "hold": 12.0}, {"text": "next"}]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "Start a slow model call.")
        started = H.wait_for(lambda: any(e.get("event") == "usage.step_started" for e in r.journal()), timeout=15, interval=0.1)
        c.ck("model step started", bool(started))
        time.sleep(0.6)
        st, resp = r.interrupt(sid)
        c.ck("interrupt accepted", st == 200, (st, resp))
        r.wait_idle(sid, timeout=20)
        time.sleep(1.0)
        evs = r.journal()
        amb = [e for e in evs if e.get("event") == "usage.ambiguous"]
        c.ck("ambiguous charge recorded", len(amb) >= 1 and amb[0].get("reason", "").startswith("cancelled_") and amb[0].get("reconciliation") == "pending", amb)
        amb_id = amb[0].get("assistantMessageID") if amb else None
        c.ck("no settled usage for ambiguous step", not any(e.get("event") == "usage.step" and e.get("assistantMessageID") == amb_id for e in evs))
        c.ck("task interrupted", final_state(r) == "interrupted", final_state(r))
        unres = [e for e in evs if e.get("event") == "budget.reservation_unresolved"]
        c.ck("pre-dispatch reservation recorded then unresolved on cancel", len([e for e in evs if e.get("event") == "budget.reservation_created"]) == 1 and len(unres) == 1 and unres[0].get("reconciliation") == "pending" and unres[0].get("estimatedCostUsd") == 0.01, unres)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p05_verification_respects_policy():
    c = Checker("p05_verification_respects_policy")
    marker = "verify_ran.flag"
    verify_cmd = ["python", "-c", "open('verify_ran.flag','w').write('1'); print('checks pass')"]
    # A) blocked task with a verify command that would pass if executed
    name = "p05_policy_blocked"
    pol = policy_doc(name, verify={"command": verify_cmd, "timeoutMs": 10000})
    r = H.Run(name, script={"steps": [H.shell_step("git push --force origin main"), {"text": "claimed done"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Try blocked push then claim done.")
        v = last_verification(r)
        c.ck("blocked task stays blocked despite configured passing verifier", final_state(r) == "blocked", final_state(r))
        c.ck("blocked task verifier skipped with task_blocked", v and v.get("state") == "blocked" and v.get("verification", {}).get("ran") is False and v.get("verification", {}).get("skipReason") == "task_blocked", (final_state(r), v and v.get("verification")))
        c.ck("verifier command did not execute for blocked task", not (r.work / marker).exists())
        c.ck("no verification.started event for blocked task", not any(e.get("event") == "verification.started" for e in r.journal()))
    finally:
        r.close()
    # B) untrusted workspace: configured verifier must not run
    name = "p05_policy_untrusted"
    pol = policy_doc(name, trusted=False, verify={"command": verify_cmd, "timeoutMs": 10000})
    r = H.Run(name, script={"steps": [{"tool": "read", "args": {"path": "settings.py"}}, {"text": "done"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Read only in untrusted workspace.")
        v = last_verification(r)
        c.ck("untrusted workspace verifier skipped (unverified)", final_state(r) == "unverified" and v and v.get("state") == "unverified" and v.get("verification", {}).get("ran") is False and v.get("verification", {}).get("skipReason") == "workspace_untrusted", (final_state(r), v and v.get("verification")))
        c.ck("untrusted workspace verifier command did not execute", not (r.work / marker).exists())
    finally:
        r.close()
    # C) read-only workspace: configured verifier must not run
    name = "p05_policy_readonly"
    pol = policy_doc(name, readOnly=True, verify={"command": verify_cmd, "timeoutMs": 10000})
    r = H.Run(name, script={"steps": [{"tool": "read", "args": {"path": "settings.py"}}, {"text": "done"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Read only in read-only workspace.")
        v = last_verification(r)
        c.ck("read-only workspace verifier skipped (unverified)", final_state(r) == "unverified" and v and v.get("state") == "unverified" and v.get("verification", {}).get("ran") is False and v.get("verification", {}).get("skipReason") == "workspace_read_only", (final_state(r), v and v.get("verification")))
        c.ck("read-only workspace verifier command did not execute", not (r.work / marker).exists())
    finally:
        r.close()
    return c.finish()


def t_p03_grant_workspace_binding():
    c = Checker("p03_grant_workspace_binding_cross_repo")
    cmd = "python -c \"print('shared-command')\""
    nameA = "p03_grant_a"
    workA = work_of(nameA)
    rA = H.Run(nameA, script={"steps": []}, policy=policy_doc(nameA, requireApproval=["shell"])).setup()
    grants_doc = {"grants": []}
    try:
        rA.reset_script([H.shell_step(cmd), {"text": "ok"}])
        sid = rA.create_session()
        log = drive(rA, sid, "Run shared command.", auto=["always"], timeout=40)
        c.ck("repo A asked then always granted", len(log) == 1 and log[0]["decision"] == "always", log)
        gp = rA.runtime / "runtime-grants.json"
        grants_doc = json.loads(gp.read_text(encoding="utf-8")) if gp.exists() else {"grants": []}
        c.ck("grant stored with repo A canonical workspace", grants_doc["grants"] and os.path.normcase(os.path.realpath(grants_doc["grants"][0]["workspace"])) == os.path.normcase(os.path.realpath(workA)), grants_doc)
        rA.reset_script([H.shell_step(cmd), {"text": "ok"}])
        sid2 = rA.create_session()
        log2 = drive(rA, sid2, "Run shared command again.", timeout=40)
        c.ck("identical command auto-allowed in repo A", len(log2) == 0, log2)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        rA.close()
    nameB = "p03_grant_b"
    workB = work_of(nameB)
    rB = H.Run(nameB, script={"steps": [H.shell_step(cmd), {"text": "ok"}]}, policy=policy_doc(nameB, requireApproval=["shell"])).setup()
    try:
        (rB.runtime / "runtime-grants.json").write_text(json.dumps(grants_doc, indent=2), encoding="utf-8")
        sid = rB.create_session()
        rB.prompt(sid, "Run the identical command in repo B.")
        pend = rB.wait_permission(sid, timeout=20)
        c.ck("repo A grant does NOT authorize identical command in repo B", bool(pend) and pend.get("action") == "shell", pend)
        if pend:
            rB.reply_permission(sid, pend["id"], "once")
        rB.wait_idle(sid, timeout=20)
        time.sleep(0.5)
        c.ck("repo B command ran only after explicit approval", any(e.get("event") == "op.completed" and e.get("tool") == "shell" for e in rB.journal()))
        c.ck("repo A grant never used in repo B", len([e for e in rB.journal() if e.get("event") == "grant.used"]) == 0)
        for g in grants_doc.get("grants", []):
            g["workspace"] = workB
            g["policyIdentity"] = policy_identity(workB, ["shell"])
        (rB.runtime / "runtime-grants.json").write_text(json.dumps(grants_doc, indent=2), encoding="utf-8")
        rB.reset_script([H.shell_step(cmd), {"text": "ok"}])
        sid2 = rB.create_session()
        log = drive(rB, sid2, "Run shared command with a repo-B-bound grant.", timeout=40)
        c.ck("repo-B-bound grant auto-allows without prompt", len(log) == 0, log)
        c.ck("grant.used records workspace B", any(e.get("event") == "grant.used" and e.get("workspace") and os.path.normcase(os.path.realpath(e["workspace"])) == os.path.normcase(os.path.realpath(workB)) for e in rB.journal()))
        # Policy identity binding: changing requireApproval invalidates the old grant.
        polB2 = policy_doc(nameB, requireApproval=["shell", "edit"])
        rB.set_policy(polB2)
        rB.reset_script([H.shell_step(cmd), {"text": "ok"}])
        sid3 = rB.create_session()
        log = drive(rB, sid3, "Run shared command after approval policy change.", timeout=40)
        c.ck("grant inert after policy identity change (asks again)", len(log) == 1 and log[0]["action"] == "shell", log)
        # Expiration: expired grant asks again.
        rB.set_policy(policy_doc(nameB, requireApproval=["shell"]))
        expired = [dict(grants_doc["grants"][0], workspace=workB, policyIdentity=policy_identity(workB, ["shell"]), expiresAt=int(time.time() * 1000) - 1000)]
        (rB.runtime / "runtime-grants.json").write_text(json.dumps({"grants": expired}, indent=2), encoding="utf-8")
        rB.reset_script([H.shell_step(cmd), {"text": "ok"}])
        sid4 = rB.create_session()
        log = drive(rB, sid4, "Run shared command with an expired grant.", timeout=40)
        c.ck("expired grant asks again", len(log) == 1 and log[0]["action"] == "shell", log)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        rB.close()
    return c.finish()


def t_p03_journal_redaction():
    c = Checker("p03_journal_sensitive_data_redaction")
    name = "p03_redaction"
    body = "JOURNAL_SECRET_BODY_9f3c7a"
    fake_token = "sk-live-SECRETTOKEN123456789"
    cmd = "python -c \"import os; print('TOKEN=" + fake_token + " SECRET=' + str(os.environ.get('ATHELIA_TEST_SECRET')))\""
    script = {"steps": [{"tool": "write", "args": {"path": "note.txt", "content": body}},
                        H.shell_step(cmd), {"text": "written"}]}
    r = H.Run(name, script=script, policy=policy_doc(name, requireApproval=["shell"])).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Store prompt secret PROMPT_SECRET_PHRASE_8b21 safely.", auto=["once"])
        time.sleep(0.4)
        blob = ""
        for p in r.runtime.rglob("*"):
            if p.is_file():
                blob += p.read_text(encoding="utf-8", errors="replace")
        c.ck("runtime files omit written file body", body not in blob)
        c.ck("runtime files omit raw prompt text", "PROMPT_SECRET_PHRASE_8b21" not in blob)
        c.ck("runtime files omit env secret value", H.TEST_SECRET_VALUE not in blob)
        c.ck("journal/command redacts token-like credential", fake_token not in blob and "sk-live-" not in blob)
        comp = [e for e in r.journal() if e.get("event") == "op.completed" and e.get("tool") == "shell"]
        c.ck("shell output contains redacted token and stripped env secret", comp and fake_token not in (comp[0].get("resultTail") or "") and "SECRET=None" in (comp[0].get("resultTail") or ""), comp and comp[0].get("resultTail"))
        st = [(e.get("command") or "") for e in r.journal() if e.get("event") == "op.started" and e.get("tool") == "shell"]
        c.ck("command metadata redacted in journal", st and fake_token not in st[0], st)
        started = [e for e in r.journal() if e.get("event") == "op.started" and e.get("tool") == "write"]
        inp = started[0].get("input") if started else ""
        c.ck("write op records path/bytes without content", bool(started) and "bytes" in inp and body not in inp, inp)
        ps = [e for e in r.journal() if e.get("event") == "task.started"]
        c.ck("prompt stored as hash+length only", ps and ps[0].get("promptHash") and ps[0].get("promptChars", 0) > 0 and "prompt" not in ps[0])
        c.ck("note written correctly", body in r.read_work("note.txt"))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p02_journal_failures():
    c = Checker("p02_journal_failures_prevent_mutations")
    for mode, env_val, err_mark in [("disk_full", "journal_fail:disk_full", "ENOSPC"), ("interrupted_write", "journal_fail:interrupted_write", "EIO")]:
        name = f"p02_jfail_{mode}"
        r = H.Run(name, script={"steps": [H.edit_step(), {"text": "should not run"}]}, policy=policy_doc(name), env={"ATHELIA_RUNTIME_FAULT": env_val}).setup()
        try:
            sid = r.create_session()
            r.prompt(sid, "Fix pricing.py.")
            r.wait_idle(sid, timeout=20)
            time.sleep(0.6)
            evs = r.journal()
            st = r.state() or {}
            c.ck(f"{mode}: file unchanged", "DEFAULT_TAX_RATE)) if tax_rate is None" not in r.read_work("pricing.py"))
            c.ck(f"{mode}: no op.started/op.completed recorded for edit", not any(e.get("event") in ("op.started", "op.completed") and e.get("tool") == "edit" for e in evs))
            c.ck(f"{mode}: state reports journal failure", st.get("journal", {}).get("ok") is False and err_mark in (st.get("journal", {}).get("error") or ""), st.get("journal"))
            c.ck(f"{mode}: model received durable-record refusal", "durable execution record" in json.dumps(r.messages(sid)))
            c.ck(f"{mode}: runtime never reported verified/completed", last_verification(r) is None and final_state(r) not in ("verified", "completed"), (last_verification(r), final_state(r)))
            if mode == "interrupted_write":
                raw = (r.runtime / "journal.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()
                bad = 0
                for line in raw:
                    if not line.strip():
                        continue
                    try:
                        json.loads(line)
                    except Exception:
                        bad += 1
                c.ck("interrupted_write: torn trailing line present and not a valid record", bad >= 1, bad)
                old = (r.recovery() or {}).get("recoveredAt", 0)
                r.env.pop("ATHELIA_RUNTIME_FAULT", None)
                r.restart_serve()
                rec = H.wait_for(lambda: r.recovery() if r.recovery() and r.recovery().get("recoveredAt", 0) != old else None, timeout=15, interval=0.25)
                c.ck("interrupted_write: runtime restarts from torn journal", bool(rec) and r.recovery().get("inFlightOps") == [], r.recovery())
        except Exception as e:
            return c.finish(f"{e}\n{traceback.format_exc()}")
        finally:
            r.close()
    # Real access-denied: deny write on the journal file after the plugin started.
    name = "p02_jfail_acl"
    r = H.Run(name, script={"steps": [H.edit_step(), {"text": "never"}]}, policy=policy_doc(name)).setup()
    journal_file = r.runtime / "journal.jsonl"
    user = os.environ.get("USERNAME", "")
    try:
        H.wait_for(lambda: journal_file.exists() and any(e.get("event") == "runtime.start" for e in r.journal()), timeout=15, interval=0.2)
        ic = subprocess.run(["icacls", str(journal_file), "/deny", f"{user}:(W)"], capture_output=True, text=True)
        c.ck("access_denied: ACL deny write applied to journal", ic.returncode == 0, ic.stderr or ic.stdout)
        try:
            with open(journal_file, "a", encoding="utf-8") as fh:
                fh.write("probe")
            c.ck("access_denied: journal is genuinely unwritable", False, "append unexpectedly succeeded")
        except PermissionError:
            c.ck("access_denied: journal is genuinely unwritable", True)
        sid = r.create_session()
        r.prompt(sid, "Fix pricing.py.")
        r.wait_idle(sid, timeout=20)
        time.sleep(0.6)
        subprocess.run(["icacls", str(journal_file), "/remove:d", user], capture_output=True, text=True)
        st = r.state() or {}
        c.ck("access_denied: file unchanged", "DEFAULT_TAX_RATE)) if tax_rate is None" not in r.read_work("pricing.py"))
        c.ck("access_denied: no provider request dispatched", len([m for m in r.mock_requests() if m.get("primary")]) == 0, len(r.mock_requests()))
        c.ck("access_denied: state reports journal failure", st.get("journal", {}).get("ok") is False and bool(st.get("journal", {}).get("error")), st.get("journal"))
        c.ck("access_denied: no edit op recorded", not any(e.get("event") in ("op.started", "op.completed") and e.get("tool") == "edit" for e in r.journal()))
        c.ck("access_denied: never verified/completed", last_verification(r) is None and final_state(r) not in ("verified", "completed"))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        subprocess.run(["icacls", str(journal_file), "/remove:d", user], capture_output=True, text=True)
        r.close()
    return c.finish()


def t_p05_cancel_during_verification():
    c = Checker("p05_cancel_during_verification")
    name = "p05_cancel_verify"
    work = work_of(name)
    verify_cmd = ["python", "-c", "import time; open('verify_running.flag','w').write('1'); time.sleep(20)"]
    pol = policy_doc(name, verify={"command": verify_cmd, "timeoutMs": 30000})
    r = H.Run(name, script={"steps": [{"text": "done"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "Finish so verification starts.")
        started = H.wait_for(lambda: any(e.get("event") == "verification.started" for e in r.journal()) and (r.work / "verify_running.flag").exists(), timeout=20, interval=0.1)
        c.ck("verification started", bool(started))
        time.sleep(0.4)
        tasks = [e for e in r.journal() if e.get("event") == "task.started"]
        tid = tasks[-1]["taskID"] if tasks else None
        c.ck("task id known", bool(tid))
        t0 = time.time()
        (r.runtime / "cancel-verification").write_text(tid or "*", encoding="utf-8")
        fin = H.wait_for(lambda: any(e.get("event") == "task.finished" and e.get("taskID") == tid for e in r.journal()), timeout=12, interval=0.15)
        elapsed = time.time() - t0
        c.ck("task finalized quickly after verification cancel", bool(fin) and elapsed < 6.0, elapsed)
        time.sleep(0.5)
        evs = r.journal()
        fin_ev = [e for e in evs if e.get("event") == "task.finished" and e.get("taskID") == tid]
        c.ck("task state interrupted (not verified)", bool(fin_ev) and fin_ev[-1].get("state") == "interrupted", fin_ev)
        v = last_verification(r)
        c.ck("verification cancelled and not passed", v and v.get("state") == "interrupted" and v.get("verification", {}).get("cancelled") is True and v.get("verification", {}).get("passed") is False, v and v.get("verification"))
        c.ck("verification.cancelled event logged", any(e.get("event") == "verification.cancelled" for e in evs))
        ps = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*verify_running.flag*' } | Select-Object -ExpandProperty ProcessId"], capture_output=True, text=True)
        c.ck("verifier process tree terminated", ps.stdout.strip() == "", ps.stdout.strip())
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p06_reservation_ceiling():
    c = Checker("p06_reservation_estimated_ceiling")
    name = "p06_reserve"
    work = work_of(name)
    pol = policy_doc(name, budget={"maxRequests": 10, "maxCostUsd": 0.02, "reservePerRequestUsd": 0.012})
    script = {"steps": [
        {"tool": "read", "args": {"path": "settings.py"}, "usage": {"prompt_tokens": 10000, "cache_read": 0, "completion_tokens": 10}},
        {"tool": "read", "args": {"path": "pricing.py"}},
        {"text": "never"},
    ]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "Read under an estimated ceiling.")
        r.wait_idle(sid, timeout=25)
        time.sleep(0.6)
        evs = r.journal()
        reqs = [m for m in r.mock_requests() if m.get("primary")]
        ex = [e for e in evs if e.get("event") == "budget.exceeded"]
        res_c = [e for e in evs if e.get("event") == "budget.reservation_created"]
        res_s = [e for e in evs if e.get("event") == "budget.reservation_settled"]
        c.ck("first request reserved and settled", len(res_c) == 1 and len(res_s) == 1, (res_c, res_s))
        c.ck("first actual cost reconciled", res_s and abs(res_s[0]["actualCostUsd"] - 0.01002) < 1e-9 and res_s[0].get("varianceUsd", 0) < 0, res_s and res_s[0])
        c.ck("second request refused by estimated ceiling before dispatch", len(reqs) == 1, len(reqs))
        c.ck("refusal reason identifies estimated ceiling", ex and "estimated ceiling" in ex[0].get("reason", "") and ex[0].get("used", {}).get("reservedUsd") == 0 and ex[0].get("used", {}).get("committedUsd", 0) >= 0.01002 - 1e-9, ex)
        c.ck("task blocked", final_state(r) == "blocked", final_state(r))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p06_reservation_recovery():
    c = Checker("p06_reservation_unresolved_after_crash")
    name = "p06_res_crash"
    work = work_of(name)
    pol = policy_doc(name, budget={"maxRequests": 10, "maxCostUsd": 5.0, "reservePerRequestUsd": 0.01})
    script = {"steps": [{"text": "slow generation", "hold": 12.0}, {"text": "next"}]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "Start a slow model call.")
        started = H.wait_for(lambda: any(e.get("event") == "budget.reservation_created" for e in r.journal()) and any(e.get("event") == "usage.step_started" for e in r.journal()), timeout=15, interval=0.1)
        c.ck("reservation created before dispatch", bool(started))
        time.sleep(0.4)
        old = (r.recovery() or {}).get("recoveredAt", 0)
        r.stop_serve(hard=True)
        time.sleep(0.8)
        r.restart_serve()
        rec = H.wait_for(lambda: r.recovery() if r.recovery() and r.recovery().get("recoveredAt", 0) != old and r.recovery().get("unresolvedCharges", 0) >= 1 else None, timeout=15, interval=0.25)
        rec = r.recovery() or {}
        c.ck("recovery records unresolved charge + ambiguous usage", rec.get("unresolvedCharges") == 1 and rec.get("ambiguousCharges") == 1, {k: rec.get(k) for k in ("unresolvedCharges", "ambiguousCharges", "unresolvedReservations")})
        evs = r.journal()
        c.ck("budget.reservation_unresolved journaled for process restart", any(e.get("event") == "budget.reservation_unresolved" and e.get("reason") == "process_restarted" and e.get("reconciliation") == "pending" and e.get("estimatedCostUsd") == 0.01 for e in evs))
        c.ck("usage.ambiguous journaled for open step", any(e.get("event") == "usage.ambiguous" and e.get("reason") == "process_restarted" for e in evs))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p06_retry_reservation_accounting():
    c = Checker("p06_retry_reservation_accounting")
    # A) 429 then successful retry: one reservation reused, settled once with actual cost.
    name = "p06_retry_ok"
    work = work_of(name)
    pol = policy_doc(name, budget={"maxRequests": 5, "maxCostUsd": 5.0, "reservePerRequestUsd": 0.004}, maxModelRetries=2)
    r = H.Run(name, script={"steps": [{"http_error": {"status": 429, "message": "rl"}}, {"text": "recovered"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "go")
        r.wait_idle(sid, timeout=25)
        time.sleep(0.8)
        evs = r.journal()
        c.ck("retry: one reservation created", len([e for e in evs if e.get("event") == "budget.reservation_created"]) == 1)
        c.ck("retry: reservation reused for retry attempt", any(e.get("event") == "budget.reservation_reused_for_retry" for e in evs))
        c.ck("retry: reservation settled once with actual cost", len([e for e in evs if e.get("event") == "budget.reservation_settled"]) == 1 and not any(e.get("event") == "budget.reservation_unresolved" for e in evs))
        c.ck("retry: two physical requests, one settled usage step", len([m for m in r.mock_requests() if m.get("primary")]) == 2 and len([e for e in evs if e.get("event") == "usage.step"]) == 1)
        c.ck("retry: task completed", final_state(r) == "completed", final_state(r))
        tu = [e for e in evs if e.get("event") == "task.usage"][-1]["usage"]
        c.ck("retry: physicalAttempts=2, logicalSteps=1 distinguished", tu.get("physicalAttempts") == 2 and tu.get("logicalSteps") == 1, {k: tu.get(k) for k in ("requests", "steps", "physicalAttempts", "logicalSteps")})
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    # B) retry vetoed: reservation becomes an unresolved charge, task failed, one provider request.
    name = "p06_retry_veto"
    work = work_of(name)
    pol = policy_doc(name, budget={"maxRequests": 5, "maxCostUsd": 5.0, "reservePerRequestUsd": 0.004}, maxModelRetries=0)
    r = H.Run(name, script={"steps": [{"http_error": {"status": 429, "message": "rl"}}, {"text": "never"}]}, policy=pol).setup()
    try:
        sid = r.create_session()
        r.prompt(sid, "go")
        r.wait_idle(sid, timeout=25)
        time.sleep(0.8)
        evs = r.journal()
        unres = [e for e in evs if e.get("event") == "budget.reservation_unresolved"]
        c.ck("veto: reservation created once and unresolved with execution_failed", len([e for e in evs if e.get("event") == "budget.reservation_created"]) == 1 and len(unres) == 1 and unres[0].get("reason") == "execution_failed" and unres[0].get("reconciliation") == "pending", unres)
        c.ck("veto: only one provider request dispatched", len([m for m in r.mock_requests() if m.get("primary")]) == 1)
        c.ck("veto: task failed", final_state(r) == "failed", final_state(r))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p08_malformed_policy():
    c = Checker("p08_malformed_policy_fails_closed")
    name = "p08_malformed"
    r = H.Run(name, script={"steps": [{"tool": "read", "args": {"path": "settings.py"}}, H.edit_step(), {"text": "done"}]}, policy=None).setup()
    try:
        (r.runtime / "policy.json").write_text("{ this is not valid json", encoding="utf-8")
        sid = r.create_session()
        drive(r, sid, "Read and try edit under malformed policy.")
        evs = r.journal()
        c.ck("malformed policy does not crash plugin", any(e.get("event") == "task.finished" for e in evs))
        c.ck("malformed policy: read allowed, edit blocked untrusted", any(e.get("event") == "op.completed" and e.get("tool") == "read" for e in evs) and any(e.get("event") == "op.blocked" and e.get("tool") == "edit" and e.get("code") == "untrusted" for e in evs))
        c.ck("malformed policy: file unchanged", "DEFAULT_TAX_RATE)) if tax_rate is None" not in r.read_work("pricing.py"))
        st = r.state() or {}
        c.ck("malformed policy: default untrusted + healthy journal", st.get("journal", {}).get("ok") is True and st.get("policy", {}).get("trusted") is False and st.get("policy", {}).get("trustSource") == "default-untrusted", st.get("policy"))
        (r.runtime / "policy.json").write_text(json.dumps({"workspaces": [1, 2, 3], "defaults": "oops", "grants": "bad"}), encoding="utf-8")
        r.reset_script([H.edit_step(), {"text": "done"}])
        sid2 = r.create_session()
        drive(r, sid2, "Try edit under wrong-typed policy.")
        c.ck("wrong-typed policy stays fail-closed", not any(e.get("event") == "op.completed" and e.get("tool") == "edit" for e in r.journal()) and "DEFAULT_TAX_RATE)) if tax_rate is None" not in r.read_work("pricing.py"))
        c.ck("wrong-typed policy: runtime still healthy", (r.state() or {}).get("journal", {}).get("ok") is True)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p03_trust_revocation_authoritative():
    c = Checker("p03_trust_revocation_authoritative")
    name = "p03_trust_revoke"
    work = work_of(name)
    r = H.Run(name, script={"steps": [H.edit_step(), {"text": "edited"}]}, policy=policy_doc(name, trusted=True)).setup()
    try:
        sid = r.create_session()
        drive(r, sid, "Edit under policy trust.")
        c.ck("policy trust applies without desktop trust file", "DEFAULT_TAX_RATE)) if tax_rate is None" in r.read_work("pricing.py"))
        shutil.copy2(H.FIXTURE / "pricing.py", r.work / "pricing.py")
        r.write_trust([])
        r.reset_script([H.edit_step(), {"text": "should be blocked"}])
        sid2 = r.create_session()
        drive(r, sid2, "Edit after desktop revoke.")
        c.ck("desktop revoke overrides static policy trusted entry", "DEFAULT_TAX_RATE)) if tax_rate is None" not in r.read_work("pricing.py"))
        c.ck("revoked workspace edit blocked untrusted", any(e.get("event") == "op.blocked" and e.get("tool") == "edit" and e.get("code") == "untrusted" for e in r.journal()))
        st = r.state() or {}
        c.ck("state trustSource desktop-trust.json + untrusted", st.get("policy", {}).get("trustSource") == "desktop-trust.json" and st.get("policy", {}).get("trusted") is False, st.get("policy"))
        r.write_trust([work])
        r.reset_script([H.edit_step(), {"text": "edited again"}])
        sid3 = r.create_session()
        drive(r, sid3, "Edit after desktop trust.")
        c.ck("desktop trust enables edit again", "DEFAULT_TAX_RATE)) if tax_rate is None" in r.read_work("pricing.py"))
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


def t_p07_concurrent_sessions():
    c = Checker("p07_concurrent_sessions_isolated")
    name = "p07_concurrent"
    work = work_of(name)
    pol = policy_doc(name, verify=None,
                     budget={"maxRequests": 20, "maxCostUsd": 5.0, "reservePerRequestUsd": 0.005})
    edit_alpha = {"tool": "edit", "args": {"path": "pricing.py", "oldString": H.OLD, "newString": H.NEW}, "hold": 2.5,
                  "usage": {"prompt_tokens": 500, "cache_read": 100, "completion_tokens": 10}}
    script = {"scripts": [
        {"marker": "TASK_ALPHA", "steps": [edit_alpha, {"text": "ALPHA done", "hold": 0.8, "usage": {"prompt_tokens": 600, "cache_read": 200, "completion_tokens": 10}}]},
        {"marker": "TASK_BETA", "steps": [{"tool": "write", "args": {"path": "beta.txt", "content": "beta content\n"}, "hold": 1.2,
                                            "usage": {"prompt_tokens": 400, "cache_read": 0, "completion_tokens": 8}},
                                           {"text": "BETA done", "usage": {"prompt_tokens": 450, "cache_read": 100, "completion_tokens": 9}}]},
    ]}
    r = H.Run(name, script=script, policy=pol).setup()
    try:
        sidA = r.create_session(title="Alpha")
        sidB = r.create_session(title="Beta")
        r.prompt(sidA, "TASK_ALPHA fix pricing.py")
        time.sleep(0.3)
        r.prompt(sidB, "TASK_BETA write beta.txt")
        a_idle = r.wait_idle(sidA, timeout=45)
        b_idle = r.wait_idle(sidB, timeout=45)
        time.sleep(0.8)
        c.ck("both sessions finished", a_idle and b_idle, (a_idle, b_idle))
        evs = r.journal()
        finA = [e for e in evs if e.get("event") == "task.finished" and e.get("sessionID") == sidA]
        finB = [e for e in evs if e.get("event") == "task.finished" and e.get("sessionID") == sidB]
        c.ck("alpha session completed independently", bool(finA) and finA[-1].get("state") == "completed", finA[-1].get("state") if finA else None)
        c.ck("beta session completed independently", bool(finB) and finB[-1].get("state") == "completed", finB[-1].get("state") if finB else None)
        c.ck("pricing fixed by alpha", "DEFAULT_TAX_RATE)) if tax_rate is None" in r.read_work("pricing.py"))
        c.ck("beta.txt written independently", (r.work / "beta.txt").exists() and "beta content" in r.read_work("beta.txt"))
        stepsA = [e for e in evs if e.get("event") == "usage.step" and e.get("sessionID") == sidA]
        stepsB = [e for e in evs if e.get("event") == "usage.step" and e.get("sessionID") == sidB]
        c.ck("each session has 2 usage steps", len(stepsA) == 2 and len(stepsB) == 2, (len(stepsA), len(stepsB)))
        st = r.state() or {}
        tasks_state = st.get("tasks", {})
        ta = [v for v in tasks_state.values() if v.get("sessionID") == sidA]
        tb = [v for v in tasks_state.values() if v.get("sessionID") == sidB]
        c.ck("state.json tracks both sessions separately", bool(ta) and bool(tb) and ta[-1]["usage"]["steps"] == 2 and tb[-1]["usage"]["steps"] == 2, [(x.get("sessionID"), x.get("usage", {}).get("steps")) for x in tasks_state.values()])
        c.ck("alpha usage isolated from beta cost", abs(ta[-1]["usage"]["costUsd"] - tb[-1]["usage"]["costUsd"]) > 1e-9, (ta[-1]["usage"]["costUsd"], tb[-1]["usage"]["costUsd"]))
        reqs = [m for m in r.mock_requests() if m.get("primary")]
        c.ck("scripted mock served both task scripts", {m.get("script_id") for m in reqs} == {"TASK_ALPHA", "TASK_BETA"}, [m.get("script_id") for m in reqs])
        c.ck("four reservations created and settled", len([e for e in evs if e.get("event") == "budget.reservation_created"]) == 4 and len([e for e in evs if e.get("event") == "budget.reservation_settled"]) == 4)
    except Exception as e:
        return c.finish(f"{e}\n{traceback.format_exc()}")
    finally:
        r.close()
    return c.finish()


TESTS = [
    t_p02_journal_and_verified,
    t_p02_crash_after_edit,
    t_p02_crash_shell_unknown,
    t_p02_pending_approval_restore,
    t_p03_untrusted_and_trust_toggle,
    t_p03_readonly,
    t_p03_outside_boundary,
    t_p03_exact_approvals,
    t_p03_secrets_deny_network,
    t_p04_cancel_tree,
    t_p04_retry_veto,
    t_p04_failure_breaker,
    t_p04_shell_timeout,
    t_p05_false_completion_failed,
    t_p05_unverified,
    t_p05_completed,
    t_p06_usage_ledger,
    t_p06_budget_requests,
    t_p06_budget_cost,
    t_p06_ambiguous_cancel,
    t_p05_verification_respects_policy,
    t_p03_grant_workspace_binding,
    t_p03_journal_redaction,
    t_p02_journal_failures,
    t_p05_cancel_during_verification,
    t_p06_reservation_ceiling,
    t_p06_reservation_recovery,
    t_p06_retry_reservation_accounting,
    t_p07_concurrent_sessions,
    t_p08_malformed_policy,
    t_p03_trust_revocation_authoritative,
]

if __name__ == "__main__":
    only = sys.argv[1:]
    for t in TESTS:
        if only and not any(o in t.__name__ for o in only):
            continue
        try:
            t()
        except Exception as e:
            Checker(t.__name__).finish(f"UNCAUGHT {e}\n{traceback.format_exc()}")
    passed = sum(1 for r in RESULTS if r["ok"])
    summary = {"passed": passed, "total": len(RESULTS), "results": RESULTS, "finishedAt": time.time()}
    (OUT_DIR / "results.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(f"\nSUMMARY {passed}/{len(RESULTS)} passed; results -> {OUT_DIR / 'results.json'}")
    sys.exit(0 if passed == len(RESULTS) else 1)
