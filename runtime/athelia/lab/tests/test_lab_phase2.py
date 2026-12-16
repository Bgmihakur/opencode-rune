"""ATH-ELIA-IEF-Phase-02 tests: Velona adapter, INR ledger/proxy, qualification, frozen arms, IEF-02."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB_DIR))

from athelia_lab import SCRIPTED_MOCK, phase2, velona_proxy  # noqa: E402
from athelia_lab.config import (  # noqa: E402
    ConfigError,
    VELONA_LIVE_AUTHORIZATION_ENV,
    ensure_provider_authorized,
    load_experiment_document,
    normalize_experiment,
    resolve_experiment,
)
from athelia_lab.engine import EngineTrial, build_provider_config  # noqa: E402
from athelia_lab.economics import inr  # noqa: E402
from athelia_lab.runner import run_experiment  # noqa: E402
from athelia_lab.storage import collect_trials, load_run  # noqa: E402
from athelia_lab.util import free_port, remove_tree  # noqa: E402

INTEGRATION = os.environ.get("ATHELIA_LAB_SKIP_INTEGRATION") != "1"
DUMMY_KEY = "dummy-velona-test-key-not-real-8f21"
DUMMY_LOCAL_TOKEN = "local-proxy-token-0123456789abcdef"

PROTECTED_ENV = [
    "ATHELIA_LAB_ALLOW_LIVE", "VELONA_API_KEY", VELONA_LIVE_AUTHORIZATION_ENV,
    "ATHELIA_LAB_ALLOW_VELONA_BENCHMARK",
]


@contextmanager
def env_guard(values: dict[str, str | None]):
    saved = {k: os.environ.get(k) for k in set(PROTECTED_ENV) | set(values)}
    try:
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextmanager
def scripted_mock(steps: list[dict]):
    root = Path(tempfile.mkdtemp(prefix="velona-test-mock-"))
    port = free_port()
    script_path = root / "script.json"
    script_path.write_text(json.dumps({"steps": steps}), encoding="utf-8")
    log = root / "mock.jsonl"
    env = dict(os.environ, MOCK_PORT=str(port), MOCK_LOG=str(log), SCRIPT_FILE=str(script_path), PYTHONUNBUFFERED="1")
    proc = subprocess.Popen([sys.executable, str(SCRIPTED_MOCK)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.05)
        yield port, root, log
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        remove_tree(root)


def base_velona_doc() -> dict:
    doc = phase2._common_experiment_fields()
    doc.update({
        "id": "velona-unit-test", "title": "Velona unit test", "harness": "athelia", "ief_components": [],
        "task_suite": "pricing-suite", "task_suite_version": "1.0.0",
        "repository_fixture_revision": "pricing_repo-r1", "tasks": ["pricing_tax_fix"],
        "limits": {"max_steps": 8, "max_execution_duration_s": 45.0, "max_requests": 8, "max_tokens": None},
        "accounting": phase2._default_accounting(2.0, 36.0),
    })
    return doc


class VelonaConfigAndFreezeTests(unittest.TestCase):
    def test_prepared_arms_validate_identically_and_freeze_six_smoke_tasks(self):
        arms = phase2.build_arms()
        self.assertEqual(set(arms), {"A_baseline", "B_runtime_no_ief", "C_ief01_context"})
        resolved = {k: resolve_experiment(v) for k, v in arms.items()}
        fingerprints = {k: r["config_fingerprint"] for k, r in resolved.items()}
        self.assertEqual(len(set(fingerprints.values())), 3)
        for field in ("tasks", "provider", "accounting", "model", "limits", "evaluation", "tool_permissions"):
            self.assertEqual(resolved["A_baseline"]["experiment"][field], resolved["B_runtime_no_ief"]["experiment"][field], field)
            self.assertEqual(resolved["B_runtime_no_ief"]["experiment"][field], resolved["C_ief01_context"]["experiment"][field], field)
        self.assertEqual(resolved["A_baseline"]["experiment"]["harness"], "opencode")
        self.assertEqual(resolved["B_runtime_no_ief"]["experiment"]["harness"], "athelia")
        self.assertEqual(resolved["C_ief01_context"]["experiment"]["harness"], "athelia")
        self.assertEqual(resolved["A_baseline"]["experiment"]["ief_components"], [])
        self.assertEqual(resolved["B_runtime_no_ief"]["experiment"]["ief_components"], [])
        self.assertEqual([c["id"] for c in resolved["C_ief01_context"]["experiment"]["ief_components"]],
                         phase2.CONTEXT_COMPONENT_IDS)
        exp = resolved["A_baseline"]["experiment"]
        self.assertEqual(exp["provider"]["base_url"], "https://velona.in/v1")
        self.assertEqual(exp["provider"]["api_key_env"], "VELONA_API_KEY")
        self.assertEqual(exp["model"]["id"], "deepseek/deepseek-v4.1-flash-1214")
        self.assertEqual(exp["model"]["variant"], "default")
        self.assertFalse(exp["model"]["reasoning"]["enabled"])
        self.assertEqual(exp["accounting"]["currency"], "INR")
        self.assertEqual(exp["accounting"]["rates_per_million_tokens"]["input"], 3.367)
        self.assertEqual(exp["accounting"]["rates_per_million_tokens"]["output"], 43.567)
        self.assertIsNone(exp["accounting"]["rates_per_million_tokens"]["cached_input"])
        frozen = phase2.frozen_smoke_doc()
        self.assertEqual(frozen["task_count"], 6)
        self.assertEqual(frozen["task_ids"], phase2.SMOKE_TASK_IDS)
        self.assertEqual(frozen["manifest_sha256"], phase2.sha256_file(phase2.BENCH_MANIFEST))
        self.assertTrue(frozen["protected_files_verified"])
        self.assertTrue(all(t["fixture_digest"].startswith("sha256:") for t in frozen["tasks"]))
        order = phase2.build_execution_order()
        self.assertEqual(order["total_runs"], 18)
        self.assertEqual(len(order["entries"]), 18)
        pairs = [(e["task_id"], e["arm_key"]) for e in order["entries"]]
        self.assertEqual(len(set(pairs)), 18, "18 unique task-arm entries")
        self.assertEqual([e["sequence"] for e in order["entries"]], list(range(1, 19)))
        for tid in phase2.SMOKE_TASK_IDS:
            rows = [e for e in order["entries"] if e["task_id"] == tid]
            self.assertEqual([e["arm_key"] for e in rows], [e["arm_key"] for e in order["entries"] if e["task_id"] == tid])
            self.assertEqual({e["arm_key"] for e in rows}, {"A_baseline", "B_runtime_no_ief", "C_ief01_context"})
            self.assertEqual(len(rows), 3)
        for arm in ("A_baseline", "B_runtime_no_ief", "C_ief01_context"):
            self.assertEqual(sum(1 for e in order["entries"] if e["arm_key"] == arm), 6)
        self.assertTrue(order["method"].startswith("deterministic_counterbalanced"))
        rep = phase2.preflight_report()
        conf = rep["reviewer_preflight_confirmations"]
        self.assertTrue(conf["exactly_18_task_arm_entries"]["confirmed"])
        self.assertEqual(set(conf), {
            "exactly_18_task_arm_entries", "separate_qualification_and_benchmark_spending_authorization",
            "immediate_refusal_when_reservations_exceed_remaining_budget",
            "no_duplicate_dispatch_after_interrupted_execution",
            "actual_usage_reconciliation_and_billing_uncertainty_handling",
            "fresh_credential_isolation", "zero_intervention_controller_behavior_on_small_tasks",
            "independent_validation_of_all_five_ief02_components",
        })
        self.assertTrue(all(v["confirmed"] for v in conf.values()), conf)
        self.assertFalse(rep["observed_synthetic_workload_profile"]["full_volume_paid_replay_authorized"])

    def test_velona_config_fail_closed(self):
        base = base_velona_doc()
        normalize_experiment(base)
        bad_mutations = [
            lambda d: d["provider"].__setitem__("base_url", "https://evil.example/v1"),
            lambda d: d["provider"].__setitem__("base_url", "http://velona.in/v1"),
            lambda d: d["provider"].__setitem__("base_url", "https://velona.in/gateway/v1"),
            lambda d: d["provider"].__setitem__("route", "wrong"),
            lambda d: d["provider"].__setitem__("api_key_env", "OTHER_API_KEY"),
            lambda d: d.pop("accounting"),
            lambda d: d["accounting"].__setitem__("currency", "USD"),
            lambda d: d["accounting"]["rates_per_million_tokens"].__setitem__("input", -1),
            lambda d: d["accounting"]["rates_per_million_tokens"].__setitem__("cached_input", -1),
            lambda d: d["accounting"].__setitem__("unknown_rate_policy", "assume_zero"),
            lambda d: d["accounting"]["limits"].__setitem__("max_cumulative_spend_inr", 40.0),
            lambda d: d["accounting"]["limits"].__setitem__("stop_buffer_inr", 2.0),
            lambda d: d["accounting"]["limits"].__setitem__("max_per_request_inr", 0.0),
            lambda d: d["accounting"]["limits"].__setitem__("require_usage_reporting", False),
            lambda d: d["accounting"]["limits"].__setitem__("max_retries", 1),
            lambda d: d["accounting"]["limits"].__setitem__("max_concurrent_paid_requests", 2),
            lambda d: d["accounting"]["limits"].__setitem__("initial_spending_target_inr", 3.0),
            lambda d: d["accounting"]["limits"].__setitem__("default_max_output_tokens", 4096),
            lambda d: d["model"].__setitem__("variant", "low"),
            lambda d: d["model"]["reasoning"].__setitem__("enabled", True),
            lambda d: d["model"].__setitem__("cost", {"input_usd_per_million": 1.0, "output_usd_per_million": 2.0}),
            lambda d: d["limits"].__setitem__("max_estimated_cost_usd", 1.0),
            lambda d: d.__setitem__("provider_routing", {"mode": "simulated_offline", "policy": "sticky", "failover_on_http_error": False, "providers": [{"id": "a1", "input_usd_per_million": 1, "output_usd_per_million": 2}, {"id": "b1", "input_usd_per_million": 1, "output_usd_per_million": 2}]}),
        ]
        for i, mutate in enumerate(bad_mutations):
            doc = copy.deepcopy(base)
            mutate(doc)
            with self.subTest(i=i), self.assertRaises(ConfigError):
                normalize_experiment(doc)

    def test_velona_gates_and_credential_isolation_design(self):
        exp = normalize_experiment(base_velona_doc())
        with env_guard({"ATHELIA_LAB_ALLOW_LIVE": None, "VELONA_API_KEY": None, VELONA_LIVE_AUTHORIZATION_ENV: None}):
            with self.assertRaises(ConfigError) as cm:
                ensure_provider_authorized(exp)
            self.assertIn("separate authorization", str(cm.exception))
        with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", "VELONA_API_KEY": None, VELONA_LIVE_AUTHORIZATION_ENV: None}):
            with self.assertRaises(ConfigError) as cm:
                ensure_provider_authorized(exp)
            self.assertIn(VELONA_LIVE_AUTHORIZATION_ENV, str(cm.exception))
        with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", "VELONA_API_KEY": None, VELONA_LIVE_AUTHORIZATION_ENV: "1"}):
            with self.assertRaises(ConfigError) as cm:
                ensure_provider_authorized(exp)
            self.assertIn("credentials missing", str(cm.exception))
        with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", "VELONA_API_KEY": DUMMY_KEY, VELONA_LIVE_AUTHORIZATION_ENV: "1"}):
            ensure_provider_authorized(exp)
        pid, entry = build_provider_config(exp, None, 43210, DUMMY_LOCAL_TOKEN)
        self.assertEqual(pid, "velona")
        self.assertEqual(entry["settings"]["baseURL"], "http://127.0.0.1:43210/v1")
        self.assertEqual(entry["settings"]["apiKey"], DUMMY_LOCAL_TOKEN)
        blob = json.dumps(entry)
        self.assertNotIn(DUMMY_KEY, blob)
        self.assertNotIn("velona.in", blob)
        m = entry["models"]["deepseek/deepseek-v4.1-flash-1214"]
        self.assertFalse(m["capabilities"]["reasoning"]["supported"])
        self.assertEqual(m["variants"], [])
        self.assertEqual(m["cost"]["input"], 0.0)

    def test_qualification_plan_q1_to_q6_and_cost_under_target(self):
        plan = phase2.qualification_plan()
        self.assertEqual([s["order"] for s in plan["sequence"]], ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"])
        self.assertEqual([p["id"] for p in plan["probes"]], [
            "Q1_text_generation", "Q2_streaming", "Q3_tool_calling",
            "Q4_multi_turn_tool_result", "Q5_repeated_prefix_cache_reporting",
        ])
        self.assertLess(plan["estimated_max_qualification_cost_inr"], 0.50)
        self.assertLess(plan["estimated_max_qualification_cost_inr"], 2.0)
        self.assertTrue(plan["fits_under_ceiling"])
        self.assertTrue(plan["fits_under_initial_target"])
        self.assertTrue(all(p["estimated_worst_case_cost_inr"] > 0 for p in plan["probes"]))
        self.assertEqual(plan["max_retries"], 0)
        self.assertEqual(plan["max_concurrent_paid_requests"], 1)
        self.assertIn("utf8_byte_upper_bound", plan["input_reservation_method"])
        # Q3 includes tool definitions, Q4 includes conversation history; estimates include entire body
        q3 = next(p for p in plan["probes"] if p["id"] == "Q3_tool_calling")
        self.assertEqual(q3["estimate_detail"]["input_estimate"]["tool_count"], 1)
        q4 = next(p for p in plan["probes"] if p["id"] == "Q4_multi_turn_tool_result")
        self.assertGreaterEqual(q4["estimate_detail"]["input_estimate"]["message_count"], 4)
        rep = phase2.preflight_report()
        self.assertFalse(rep["live_execution_performed"])
        self.assertEqual(rep["spend_inr"], 0.0)
        self.assertEqual(rep["currently_authorized_expenditure_inr"], 0.0)
        self.assertIn("treated_as_compromised", rep["credential_injection"]["shared_chat_credential_status"])
        self.assertEqual(rep["arms_identical_conditions_errors"], [])
        self.assertEqual(rep["arm_errors"], {})


class InrAccountingTests(unittest.TestCase):
    def test_input_upper_bound_includes_system_tools_history_and_scales(self):
        small = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}
        big = copy.deepcopy(small)
        big["messages"] = [
            {"role": "system", "content": "S" * 5000},
            {"role": "user", "content": "U" * 5000},
            {"role": "assistant", "content": "A" * 5000},
        ]
        big["tools"] = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
        a = inr.estimate_input_tokens_upper_bound(small)
        b = inr.estimate_input_tokens_upper_bound(big)
        self.assertIn("utf8_byte_upper_bound", a["method"])
        self.assertEqual(b["tool_count"], 1)
        self.assertEqual(b["message_count"], 3)
        self.assertGreater(b["estimated_input_tokens"], a["estimated_input_tokens"])
        self.assertGreaterEqual(b["estimated_input_tokens"], b["request_utf8_bytes"])
        # More history or tool definitions increases reservation
        acct = inr.accounting_defaults_for_velona()
        e1 = inr.estimate_request_cost_inr(small, acct)
        e2 = inr.estimate_request_cost_inr(big, acct)
        self.assertGreater(e2["reservation_inr"], e1["reservation_inr"])
        self.assertTrue(e1["billing_uncertainty_disclosed"])
        self.assertTrue(e1["input_estimate"]["includes_system_prompts_tools_history"])

    def test_usage_cost_unknown_cached_rate_and_reasoning_no_double_count(self):
        acct = inr.accounting_defaults_for_velona()
        u1 = {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050,
              "prompt_tokens_details": {"cached_tokens": 200},
              "completion_tokens_details": {"reasoning_tokens": 10}}
        u2 = copy.deepcopy(u1)
        u2["completion_tokens_details"]["reasoning_tokens"] = 0
        c1 = inr.calculate_usage_cost_inr(u1, acct)
        c2 = inr.calculate_usage_cost_inr(u2, acct)
        self.assertEqual(c1["status"], "ok")
        self.assertEqual(c1["fresh_input_tokens"], 800)
        self.assertEqual(c1["cached_input_tokens"], 200)
        self.assertEqual(c1["output_billed_tokens"], 50)  # reasoning included, not 60
        self.assertEqual(c1["cost_inr"], c2["cost_inr"])
        expected = max(round((1000 * 3.367 + 50 * 43.567) / 1_000_000, 6), 0.01)
        self.assertAlmostEqual(c1["cost_inr"], expected, places=6)
        self.assertTrue(c1["minimum_charge_applied"])
        self.assertAlmostEqual(c1["raw_usage_cost_inr"], round((1000 * 3.367 + 50 * 43.567) / 1_000_000, 6), places=6)
        self.assertIn("cached_input_rate_unknown_charged_at_input_rate_conservatively", c1["assumptions"])
        self.assertIn("reasoning_tokens_assumed_included_in_completion_tokens_not_double_counted", c1["assumptions"])
        # Inconsistent usage must suspend, not be guessed.
        bad_total = copy.deepcopy(u1); bad_total["total_tokens"] = 9999
        bad_cached = copy.deepcopy(u1); bad_cached["prompt_tokens_details"]["cached_tokens"] = 2000
        bad_reason = copy.deepcopy(u1); bad_reason["completion_tokens_details"]["reasoning_tokens"] = 80
        for idx, u in enumerate((bad_total, bad_cached, bad_reason)):
            with self.subTest(i=idx):
                r = inr.calculate_usage_cost_inr(u, acct)
                self.assertEqual(r["status"], "unavailable")
                self.assertEqual(r["reason"], "inconsistent_usage")
        miss = inr.calculate_usage_cost_inr({"prompt_tokens": 10}, acct)
        self.assertEqual(miss["status"], "unavailable")

    def test_ledger_persistence_atomicity_refusals_and_wallet_reconciliation(self):
        root = Path(tempfile.mkdtemp(prefix="velona-ledger-test-"))
        try:
            path = root / "ledger.json"
            ledger = inr.SpendLedger(path, ceiling_inr=0.20, wallet_balance_inr=36.0, stop_buffer_inr=0.02, max_per_request_inr=0.12)
            r1 = ledger.reserve("req-1", 0.10)
            self.assertTrue(r1["allowed"])
            # Cross-instance persistent open reservation blocks concurrent paid request (limit 1).
            ledger2 = inr.SpendLedger(path, ceiling_inr=0.20, wallet_balance_inr=36.0, stop_buffer_inr=0.02, max_per_request_inr=0.12)
            r2 = ledger2.reserve("req-2", 0.02)
            self.assertFalse(r2["allowed"])
            self.assertEqual(r2["reason"], "concurrent_paid_request_limit_1")
            # Per-request cap refusal after first settles.
            ledger.settle("req-1", actual_inr=0.05)
            r3 = ledger2.reserve("req-3", 0.13)
            self.assertFalse(r3["allowed"])
            self.assertEqual(r3["reason"], "max_per_request_exceeded")
            r4 = ledger2.reserve("req-4", 0.10)
            self.assertTrue(r4["allowed"])
            s4 = ledger2.settle("req-4", actual_inr=0.09)
            self.assertTrue(s4["ok"])
            # Committed = 0.14; ceiling-buffer = 0.18; next 0.05 would exceed 0.18 -> refuse.
            r5 = ledger.reserve("req-5", 0.05)
            self.assertFalse(r5["allowed"])
            self.assertEqual(r5["reason"], "cumulative_ceiling_or_stop_buffer_reached")
            # Unknown usage conservative charge + stop.
            r6 = ledger.reserve("req-6", 0.02)
            self.assertTrue(r6["allowed"])
            s6 = ledger.settle("req-6", actual_inr=None, outcome="usage_unavailable", reason="missing_usage")
            self.assertTrue(s6["summary"]["stopped"])
            self.assertEqual(s6["summary"]["unresolved_conservative_charge_inr"], 0.02)
            r7 = ledger.reserve("req-7", 0.01)
            self.assertFalse(r7["allowed"])
            self.assertTrue(r7["reason"].startswith("ledger_stopped"))
            # Wallet reconciliation from explicit snapshots.
            entries = ledger.snapshot()["entries"]
            cost = sum(e["actual_inr"] for e in entries if e.get("status") == "settled")
            rec = inr.reconcile_wallet(entries, wallet_before_inr=36.0, wallet_after_inr=round(36.0 - cost, 6))
            self.assertEqual(rec["status"], "reconciled")
            self.assertAlmostEqual(rec["variance_inr"], 0.0, places=6)
            mismatch = inr.reconcile_wallet(entries, wallet_before_inr=36.0, wallet_after_inr=35.0)
            self.assertEqual(mismatch["status"], "mismatch")
            unavail = inr.reconcile_wallet(entries)
            self.assertEqual(unavail["status"], "unavailable_no_wallet_statement")
        finally:
            remove_tree(root)

    def test_ledger_stops_on_over_reservation_and_rejects_negative_actual(self):
        root = Path(tempfile.mkdtemp(prefix="velona-ledger-over-"))
        try:
            path = root / "ledger.json"
            ledger = inr.SpendLedger(path, ceiling_inr=2.0, wallet_balance_inr=36.0, stop_buffer_inr=0.05, max_per_request_inr=0.20)
            self.assertTrue(ledger.reserve("req-1", 0.05)["allowed"])
            s = ledger.settle("req-1", actual_inr=0.07)
            self.assertTrue(s["ok"])
            self.assertTrue(s["summary"]["stopped"])
            self.assertIn("over_reservation", s["summary"]["stop_reason"])
            self.assertEqual(s["entry"]["over_reservation_inr"], 0.02)
            r2 = ledger.reserve("req-2", 0.01)
            self.assertFalse(r2["allowed"])
            self.assertTrue(r2["reason"].startswith("ledger_stopped"))
            # Negative actual usage cost is rejected; reservation remains open and can still settle.
            path2 = root / "ledger2.json"
            ledger2 = inr.SpendLedger(path2, ceiling_inr=2.0, wallet_balance_inr=36.0, stop_buffer_inr=0.05, max_per_request_inr=0.20)
            self.assertTrue(ledger2.reserve("req-3", 0.02)["allowed"])
            with self.assertRaises(inr.InrAccountingError):
                ledger2.settle("req-3", actual_inr=-0.01)
            self.assertEqual(ledger2.summary()["open_reservations"], 1)
            s3 = ledger2.settle("req-3", actual_inr=0.01)
            self.assertTrue(s3["ok"])
            self.assertFalse(s3["summary"]["stopped"])
        finally:
            remove_tree(root)


def make_proxy_config(root: Path, upstream_base: str, *, ceiling=2.0, per_request=0.20, buffer=0.05) -> dict:
    acct = phase2._default_accounting(ceiling, 36.0)
    acct["limits"]["max_per_request_inr"] = per_request
    acct["limits"]["stop_buffer_inr"] = buffer
    return {
        "provider": "velona", "route": "velona-gateway-v1", "upstream_base_url": upstream_base,
        "upstream_model_id": phase2.VELONA_DEFAULT_MODEL_ID, "api_key_env": "VELONA_API_KEY",
        "accounting": acct, "ledger_file": str(root / "ledger.json"), "event_log": str(root / "events.jsonl"),
        "timeout_seconds": 10, "inject_stream_options_include_usage": True,
        "automatic_fallback": False, "upstream_retries": 0,
    }


@contextmanager
def running_proxy(cfg: dict):
    with env_guard({"VELONA_API_KEY": DUMMY_KEY}):
        # create_server reads key/token from env or args
        os.environ["VELONA_PROXY_TOKEN"] = DUMMY_LOCAL_TOKEN
        srv = velona_proxy.create_server(cfg, host="127.0.0.1", port=0, local_token=DUMMY_LOCAL_TOKEN)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            yield srv.server_address[1], srv.state
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)


def http_call(port: int, body: dict, *, token: str | None = DUMMY_LOCAL_TOKEN, timeout: float = 10) -> tuple[int, bytes, dict]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                 data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), {k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}


class VelonaProxyTests(unittest.TestCase):
    def test_proxy_auth_forwarding_model_force_usage_cost_and_no_secret_logging(self):
        root = Path(tempfile.mkdtemp(prefix="velona-proxy-test-"))
        try:
            with scripted_mock([{"text": "OK"}]) as (up_port, up_root, up_log):
                cfg = make_proxy_config(root, f"http://127.0.0.1:{up_port}/v1")
                with running_proxy(cfg) as (port, state):
                    body = {
                        "model": "wrong-model-name", "max_tokens": 16, "stream": False,
                        "messages": [{"role": "system", "content": "SYS"}, {"role": "user", "content": "hello"}],
                        "tools": [{"type": "function", "function": {"name": "noop", "parameters": {"type": "object"}}}],
                    }
                    # Local auth required
                    st0, raw0, _ = http_call(port, body, token=None)
                    self.assertEqual(st0, 401)
                    st0b, _, _ = http_call(port, body, token="wrong-local-token")
                    self.assertEqual(st0b, 401)
                    self.assertFalse(up_log.exists() and up_log.read_text(encoding="utf-8").strip(), "unauthorized request must not reach upstream")
                    # Valid request forwarded with forced model id; full request is reserved.
                    st, raw, headers = http_call(port, body)
                    self.assertEqual(st, 200, raw[:300])
                    obj = json.loads(raw.decode("utf-8"))
                    self.assertEqual(obj["choices"][0]["message"]["content"], "OK")
                    ups = [json.loads(l) for l in up_log.read_text(encoding="utf-8").splitlines() if l.strip()]
                    self.assertEqual(len(ups), 1)
                    self.assertEqual(ups[0]["model"], phase2.VELONA_DEFAULT_MODEL_ID)
                    evs = [json.loads(l) for l in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                    reserved = next(e for e in evs if e["event"] == "request_reserved")
                    self.assertEqual(reserved["estimate"]["input_estimate"]["tool_count"], 1)
                    self.assertEqual(reserved["estimate"]["input_estimate"]["message_count"], 2)
                    self.assertGreater(reserved["estimate"]["input_estimate"]["request_utf8_bytes"], 200)
                    self.assertIn("model_forced_to_upstream_model_id", reserved["request_modified"])
                    completed = next(e for e in evs if e["event"] == "request_completed")
                    self.assertEqual(completed["cost"]["status"], "ok")
                    self.assertGreater(completed["cost"]["cost_inr"], 0)
                    self.assertTrue(completed["usage"]["fresh_input_tokens"] > 0)
                    summary = state.ledger.summary()
                    self.assertEqual(summary["settled_requests"], 1)
                    self.assertFalse(summary["stopped"])
                    # No credential or local token persisted in event log/ledger.
                    for p in (root / "events.jsonl", root / "ledger.json"):
                        txt = p.read_text(encoding="utf-8")
                        self.assertNotIn(DUMMY_KEY, txt)
                        self.assertNotIn(DUMMY_LOCAL_TOKEN, txt)
                        self.assertNotIn("Authorization", txt)
        finally:
            remove_tree(root)

    def test_proxy_streaming_injects_usage_option_and_records_terminal_usage(self):
        root = Path(tempfile.mkdtemp(prefix="velona-proxy-stream-"))
        try:
            with scripted_mock([{"text": "one two three"}]) as (up_port, up_root, up_log):
                cfg = make_proxy_config(root, f"http://127.0.0.1:{up_port}/v1")
                with running_proxy(cfg) as (port, state):
                    body = {"model": phase2.VELONA_DEFAULT_MODEL_ID, "stream": True, "max_tokens": 16, "messages": [{"role": "user", "content": "count"}]}
                    st, raw, headers = http_call(port, body)
                    self.assertEqual(st, 200)
                    text = raw.decode("utf-8", errors="replace")
                    self.assertIn("data:", text)
                    self.assertIn("[DONE]", text)
                    evs = [json.loads(l) for l in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                    reserved = next(e for e in evs if e["event"] == "request_reserved")
                    self.assertIn("stream_options_include_usage_injected", reserved["request_modified"])
                    comp = next(e for e in evs if e["event"] == "request_completed")
                    self.assertTrue(comp["response_streamed"])
                    self.assertEqual(comp["cost"]["status"], "ok")
                    self.assertEqual(state.ledger.summary()["settled_requests"], 1)
        finally:
            remove_tree(root)

    def test_proxy_budget_refusal_before_dispatch_per_request_and_ceiling(self):
        root = Path(tempfile.mkdtemp(prefix="velona-proxy-budget-"))
        try:
            with scripted_mock([{"text": "OK"}, {"text": "OK"}]) as (up_port, up_root, up_log):
                cfg = make_proxy_config(root, f"http://127.0.0.1:{up_port}/v1", per_request=0.001)
                with running_proxy(cfg) as (port, state):
                    body = {"model": phase2.VELONA_DEFAULT_MODEL_ID, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
                    st, raw, _ = http_call(port, body)
                    self.assertEqual(st, 402, raw[:300])
                    err = json.loads(raw.decode("utf-8"))["error"]
                    self.assertEqual(err["code"], "max_per_request_exceeded")
                    self.assertFalse(up_log.exists() and up_log.read_text(encoding="utf-8").strip(), "refused request must not reach upstream")
                    evs = [json.loads(l) for l in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                    self.assertTrue(any(e["event"] == "budget_rejected" for e in evs))
                    self.assertEqual(state.ledger.summary()["committed_inr"], 0.0)
                    self.assertEqual(state.ledger.summary()["rejections"], 1)
            # Cumulative ceiling refusal: min reservation 0.01 > ceiling 0.011 - buffer 0.002 = 0.009.
            root2 = Path(tempfile.mkdtemp(prefix="velona-proxy-ceiling-"))
            try:
                with scripted_mock([{"text": "OK"}]) as (up_port2, up_root2, up_log2):
                    cfg2 = make_proxy_config(root2, f"http://127.0.0.1:{up_port2}/v1", ceiling=0.011, per_request=0.02, buffer=0.002)
                    with running_proxy(cfg2) as (port2, state2):
                        body = {"model": phase2.VELONA_DEFAULT_MODEL_ID, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
                        st, raw, _ = http_call(port2, body)
                        self.assertEqual(st, 402, raw[:300])
                        err = json.loads(raw.decode("utf-8"))["error"]
                        self.assertIn("cumulative_ceiling", err["code"])
                        self.assertFalse(up_log2.exists() and up_log2.read_text(encoding="utf-8").strip())
                        self.assertEqual(state2.ledger.summary()["committed_inr"], 0.0)
            finally:
                remove_tree(root2)
        finally:
            remove_tree(root)

    def test_proxy_output_cap_refusal_and_default_binding_before_dispatch(self):
        root = Path(tempfile.mkdtemp(prefix="velona-proxy-cap-"))
        try:
            with scripted_mock([{"text": "OK"}]) as (up_port, up_root, up_log):
                cfg = make_proxy_config(root, f"http://127.0.0.1:{up_port}/v1")
                with running_proxy(cfg) as (port, state):
                    too_big = {"model": phase2.VELONA_DEFAULT_MODEL_ID, "max_tokens": 4096, "messages": [{"role": "user", "content": "hi"}]}
                    st, raw, _ = http_call(port, too_big)
                    self.assertEqual(st, 400, raw[:300])
                    self.assertEqual(json.loads(raw.decode("utf-8"))["error"]["code"], "output_token_cap_exceeded")
                    self.assertFalse(up_log.exists() and up_log.read_text(encoding="utf-8").strip(), "over-cap request must not be dispatched")
                    # Missing max_tokens is defaulted to the lab default (512) before reservation/dispatch.
                    no_max = {"model": phase2.VELONA_DEFAULT_MODEL_ID, "messages": [{"role": "user", "content": "hi"}]}
                    st2, raw2, _ = http_call(port, no_max)
                    self.assertEqual(st2, 200, raw2[:300])
                    ups = [json.loads(l) for l in up_log.read_text(encoding="utf-8").splitlines() if l.strip()]
                    self.assertEqual(len(ups), 1)
                    self.assertEqual(ups[0]["max_tokens"], 512)
                    evs = [json.loads(l) for l in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                    reserved = next(e for e in evs if e["event"] == "request_reserved")
                    self.assertIn("max_tokens_defaulted_for_cost_bound", reserved["request_modified"])
                    self.assertEqual(reserved["estimate"]["requested_max_output_tokens"], 512)
                    self.assertEqual(state.ledger.summary()["settled_requests"], 1)
        finally:
            remove_tree(root)

    def test_proxy_concurrent_paid_request_limit_one(self):
        root = Path(tempfile.mkdtemp(prefix="velona-proxy-conc-"))
        try:
            with scripted_mock([{"text": "OK"}]) as (up_port, up_root, up_log):
                cfg = make_proxy_config(root, f"http://127.0.0.1:{up_port}/v1")
                ledger = inr.SpendLedger(cfg["ledger_file"], ceiling_inr=2.0, wallet_balance_inr=36.0, stop_buffer_inr=0.05, max_per_request_inr=0.20)
                self.assertTrue(ledger.reserve("other-open-request", 0.01)["allowed"])
                with running_proxy(cfg) as (port, state):
                    body = {"model": phase2.VELONA_DEFAULT_MODEL_ID, "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
                    st, raw, _ = http_call(port, body)
                    self.assertEqual(st, 429, raw[:300])
                    self.assertEqual(json.loads(raw.decode("utf-8"))["error"]["code"], "concurrent_paid_request_limit_1")
                    self.assertFalse(up_log.exists() and up_log.read_text(encoding="utf-8").strip())
        finally:
            remove_tree(root)

    def test_proxy_missing_usage_conservative_charge_and_stop(self):
        root = Path(tempfile.mkdtemp(prefix="velona-proxy-nousage-"))
        hits = {"n": 0}

        class NoUsageHandler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                hits["n"] += 1
                n = int(self.headers.get("Content-Length") or 0); self.rfile.read(n)
                raw = json.dumps({"id": "x", "model": phase2.VELONA_DEFAULT_MODEL_ID,
                                  "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), NoUsageHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
        try:
            cfg = make_proxy_config(root, f"http://127.0.0.1:{srv.server_address[1]}/v1")
            with running_proxy(cfg) as (port, state):
                body = {"model": phase2.VELONA_DEFAULT_MODEL_ID, "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
                st1, raw1, _ = http_call(port, body)
                self.assertEqual(st1, 200, raw1[:200])
                s = state.ledger.summary()
                self.assertTrue(s["stopped"])
                self.assertEqual(s["settled_inr"], 0.0)
                self.assertGreater(s["unresolved_conservative_charge_inr"], 0.0)
                evs = [json.loads(l) for l in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertTrue(any(e["event"] == "request_usage_unavailable_conservative_charge" for e in evs))
                # Next request is refused locally; upstream not called again.
                st2, raw2, _ = http_call(port, body)
                self.assertEqual(st2, 503, raw2[:200])
                self.assertEqual(hits["n"], 1)
        finally:
            srv.shutdown(); srv.server_close(); remove_tree(root)

    def test_proxy_model_identity_missing_or_unexpected_stops_conservatively(self):
        root = Path(tempfile.mkdtemp(prefix="velona-proxy-model-"))
        hits = {"n": 0}

        class WrongModelHandler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                hits["n"] += 1
                n = int(self.headers.get("Content-Length") or 0); self.rfile.read(n)
                raw = json.dumps({
                    "id": "x", "model": "some/other-model",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                }).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), WrongModelHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
        try:
            cfg = make_proxy_config(root, f"http://127.0.0.1:{srv.server_address[1]}/v1")
            with running_proxy(cfg) as (port, state):
                body = {"model": phase2.VELONA_DEFAULT_MODEL_ID, "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
                st, raw, _ = http_call(port, body)
                self.assertEqual(st, 200)  # response already created upstream; proxy stops future paid requests
                s = state.ledger.summary()
                self.assertTrue(s["stopped"])
                self.assertEqual(s["settled_inr"], 0.0)
                self.assertGreater(s["unresolved_conservative_charge_inr"], 0.0)
                evs = [json.loads(l) for l in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertTrue(any(e["event"] == "request_model_identity_invalid_conservative_charge" for e in evs))
                st2, raw2, _ = http_call(port, body)
                self.assertEqual(st2, 503)
                self.assertEqual(hits["n"], 1)
        finally:
            srv.shutdown(); srv.server_close(); remove_tree(root)

    def test_proxy_summary_classifies_conservative_model_and_stream_stops(self):
        from athelia_lab.runner import summarize_velona_proxy
        acct = phase2._default_accounting(2.0, 36.0)
        evs = [
            {"event": "request_reserved", "request_id": "r1", "stream_requested": True},
            {"event": "request_model_identity_invalid_conservative_charge", "request_id": "r1", "model_returned": "wrong", "latency_ms": 10},
            {"event": "request_reserved", "request_id": "r2", "stream_requested": True},
            {"event": "request_streaming_ambiguous_conservative_charge", "request_id": "r2", "stream_chunks": 0, "latency_ms": 12, "response_streamed": True},
        ]
        ledger_doc = {"schema_version": inr.LEDGER_SCHEMA, "currency": "INR", "max_cumulative_spend_inr": 2.0, "wallet_balance_inr": 36.0,
                      "stop_buffer_inr": 0.05, "max_per_request_inr": 0.2, "stopped": True, "stop_reason": "conservative",
                      "entries": [{"request_id": "r1", "status": "unresolved_conservative", "unresolved_charge_inr": 0.01},
                                  {"request_id": "r2", "status": "unresolved_conservative", "unresolved_charge_inr": 0.02}]}
        s = summarize_velona_proxy(evs, acct, ledger_doc)
        self.assertEqual(s["requests"]["model_identity_invalid_conservative"], 1)
        self.assertEqual(s["requests"]["streaming_ambiguous_conservative"], 1)
        self.assertEqual(s["requests"]["proxy_upstream_attempts"], 2)
        self.assertEqual(s["cost_totals"]["conservative_unresolved_charge_inr"], 0.03)
        self.assertEqual(len(s["requests_detail"]), 2)
        # Conservative charges include full reservation when present in event estimate.
        evs2 = [
            {"event": "request_reserved", "request_id": "r9", "estimate": {"reservation_inr": 0.04}},
            {"event": "request_usage_unavailable_conservative_charge", "request_id": "r9", "estimate": {"reservation_inr": 0.04}, "latency_ms": 5},
        ]
        s2 = summarize_velona_proxy(evs2, acct, None)
        self.assertEqual(s2["cost_totals"]["conservative_charge_from_events_inr"], 0.04)
        self.assertEqual(s2["cost_totals"]["total_inference_expenditure_inr"], 0.04)

    def test_proxy_no_redirect_follow_and_error_payload_credential_sanitization(self):
        root = Path(tempfile.mkdtemp(prefix="velona-proxy-err-"))
        followed = {"n": 0}

        class TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                followed["n"] += 1
                self.send_response(200); self.end_headers()

        target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        tt = threading.Thread(target=target.serve_forever, daemon=True); tt.start()
        mode = {"kind": "redirect"}

        class ErrHandler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0); self.rfile.read(n)
                if mode["kind"] == "redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/redirected")
                    self.send_header("Content-Length", "0"); self.end_headers()
                else:
                    body = json.dumps({"error": {"message": f"bad credential {DUMMY_KEY} Bearer leak-token-998877"}}).encode()
                    self.send_response(500); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

        err = ThreadingHTTPServer(("127.0.0.1", 0), ErrHandler)
        et = threading.Thread(target=err.serve_forever, daemon=True); et.start()
        try:
            body = {"model": phase2.VELONA_DEFAULT_MODEL_ID, "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}
            # Redirect: not followed, conservative stop.
            cfg = make_proxy_config(root, f"http://127.0.0.1:{err.server_address[1]}/v1")
            with running_proxy(cfg) as (port, state):
                st, raw, headers = http_call(port, body)
                self.assertEqual(st, 302)
                self.assertEqual(followed["n"], 0, "proxy must not follow upstream redirects")
                self.assertTrue(state.ledger.summary()["stopped"])
            # Error payload sanitized: credential/Bearer token stripped from response and logs.
            root2 = Path(tempfile.mkdtemp(prefix="velona-proxy-err2-"))
            try:
                mode["kind"] = "error"
                cfg2 = make_proxy_config(root2, f"http://127.0.0.1:{err.server_address[1]}/v1")
                with running_proxy(cfg2) as (port2, state2):
                    st, raw, _ = http_call(port2, body)
                    self.assertEqual(st, 500)
                    txt = raw.decode("utf-8", errors="replace")
                    self.assertNotIn(DUMMY_KEY, txt)
                    self.assertNotIn("leak-token-998877", txt)
                    self.assertIn("[REDACTED]", txt)
                    self.assertTrue(state2.ledger.summary()["stopped"])
                    logtxt = (root2 / "events.jsonl").read_text(encoding="utf-8")
                    self.assertNotIn(DUMMY_KEY, logtxt)
                    self.assertNotIn("leak-token-998877", logtxt)
            finally:
                remove_tree(root2)
        finally:
            err.shutdown(); err.server_close(); target.shutdown(); target.server_close(); remove_tree(root)


def live_qualification_report() -> dict:
    checks = {k: True for k in phase2.QUALIFICATION_REQUIRED_CHECKS}
    checks["Q6_wallet_reconciliation"] = True
    return {
        "schema_version": phase2.QUAL_SCHEMA,
        "qualification_finalized": True,
        "data_classification": "live_provider_qualification",
        "live_provider_contacted": True,
        "model_identity_expected": phase2.VELONA_DEFAULT_MODEL_ID,
        "provider": phase2.provider_config(),
        "probes_passed": True,
        "qualification_passed": True,
        "checks": checks,
        "wallet_reconciliation": {"status": "reconciled", "reconciled": True},
        "stop_condition_triggered": False,
    }


class ArmGateAndSequenceTests(unittest.TestCase):
    def test_qualification_report_gate_rejects_unqualified_or_offline_reports(self):
        root = Path(tempfile.mkdtemp(prefix="velona-qual-gate-"))
        try:
            good = root / "good.json"
            good.write_text(json.dumps(live_qualification_report()), encoding="utf-8")
            self.assertTrue(phase2.validate_qualification_report(good)["qualification_passed"])
            bad_cases = {
                "missing": None,
                "loopback": {**live_qualification_report(), "data_classification": "offline_loopback_validation_of_live_path", "live_provider_contacted": False},
                "not_finalized": {**live_qualification_report(), "qualification_finalized": False},
                "not_passed": {**live_qualification_report(), "qualification_passed": False},
                "weak_q3_args": {**live_qualification_report(), "checks": {**live_qualification_report()["checks"], "Q3_tool_arguments_exact_match_single_call": False}},
                "weak_q4_result": {**live_qualification_report(), "checks": {**live_qualification_report()["checks"], "Q4_tool_result_ack_exact_structured": False}},
                "q6_missing": {**live_qualification_report(), "checks": {"Q6_wallet_reconciliation": False}, "wallet_reconciliation": {"status": "unavailable_no_wallet_statement", "reconciled": None}},
                "wallet_mismatch": {**live_qualification_report(), "wallet_reconciliation": {"status": "mismatch", "reconciled": False}},
                "wrong_model": {**live_qualification_report(), "model_identity_expected": "other/model"},
                "wrong_provider": {**live_qualification_report(), "provider": phase2.provider_config(base_url="https://evil.example/v1")},
                "stopped": {**live_qualification_report(), "stop_condition_triggered": True},
            }
            for name, doc in bad_cases.items():
                p = root / f"{name}.json"
                if doc is not None:
                    p.write_text(json.dumps(doc), encoding="utf-8")
                with self.subTest(name=name):
                    with self.assertRaises(ConfigError):
                        phase2.validate_qualification_report(p)
        finally:
            remove_tree(root)

    def test_run_sequence_executes_each_counterbalanced_entry_for_one_task_and_stops_on_guard(self):
        root = Path(tempfile.mkdtemp(prefix="velona-seq-"))
        try:
            qpath = root / "qual.json"
            qpath.write_text(json.dumps(live_qualification_report()), encoding="utf-8")
            calls = []

            def fake_run_experiment(doc, *, runs_dir, run_id=None, task_filter=None, **kwargs):
                calls.append({"experiment_id": doc["id"], "run_id": run_id, "task_filter": task_filter, "tasks": doc["tasks"]})
                rd = root / "runs" / run_id
                rd.mkdir(parents=True)
                return rd, {"counts": {"success": 1}, "failures": {"infrastructure": 0}, "totals": {"cost_inr": 0.01}}

            with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", VELONA_LIVE_AUTHORIZATION_ENV: "1",
                            "ATHELIA_LAB_ALLOW_VELONA_BENCHMARK": "1"}), \
                    mock.patch("athelia_lab.runner.run_experiment", side_effect=fake_run_experiment):
                res = phase2.run_sequence(runs_dir=root / "runs", qualification_report=qpath, run_id_prefix="seq")
            self.assertFalse(res["stopped_early"])
            self.assertEqual(res["total_planned_runs"], 18)
            self.assertEqual(res["runs_executed"], 18)
            order = phase2.build_execution_order()["entries"]
            self.assertEqual(len(calls), 18)
            for call, entry in zip(calls, order):
                self.assertEqual(call["task_filter"], [entry["task_id"]])
                self.assertEqual(call["run_id"], f"seq-{entry['sequence']:02d}")
                self.assertEqual(len(call["tasks"]), 6, "arm config retains frozen 6 tasks; task_filter restricts each run")
            # Guard stop ends the sequence early instead of spending on further entries.
            calls.clear()

            def fake_guard_stop(doc, *, runs_dir, run_id=None, task_filter=None, **kwargs):
                calls.append(run_id)
                rd = root / "runs2" / run_id
                rd.mkdir(parents=True)
                return rd, {"counts": {"budget_exhausted": 1}, "failures": {"infrastructure": 0}, "totals": {"cost_inr": 0.01}}

            with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", VELONA_LIVE_AUTHORIZATION_ENV: "1",
                            "ATHELIA_LAB_ALLOW_VELONA_BENCHMARK": "1"}), \
                    mock.patch("athelia_lab.runner.run_experiment", side_effect=fake_guard_stop):
                res2 = phase2.run_sequence(runs_dir=root / "runs2", qualification_report=qpath, run_id_prefix="stop")
            self.assertTrue(res2["stopped_early"])
            self.assertEqual(res2["runs_executed"], 1)
            self.assertIn("budget_exhausted", res2["stop_reason"])
        finally:
            remove_tree(root)

    def test_cli_requires_qualification_report_and_both_live_gates(self):
        cli = LAB_DIR / "run_velona_phase2.py"
        with env_guard({"ATHELIA_LAB_ALLOW_LIVE": None, VELONA_LIVE_AUTHORIZATION_ENV: None}):
            r1 = subprocess.run([sys.executable, str(cli), "run-arm", "--arm", "A_baseline", "--runs-dir", str(LAB_DIR / "no-such-runs"), "--confirm-live-spend"],
                                capture_output=True, text=True, timeout=30)
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("--qualification-report", r1.stderr + r1.stdout)
            root = Path(tempfile.mkdtemp(prefix="velona-cli-gate-"))
            try:
                qpath = root / "qual.json"
                qpath.write_text(json.dumps(live_qualification_report()), encoding="utf-8")
                r2 = subprocess.run([sys.executable, str(cli), "run-arm", "--arm", "A_baseline", "--runs-dir", str(root / "runs"),
                                     "--qualification-report", str(qpath), "--confirm-live-spend"],
                                    capture_output=True, text=True, timeout=30)
                self.assertNotEqual(r2.returncode, 0)
                self.assertIn("ATHELIA_LAB_ALLOW_LIVE=1", r2.stderr + r2.stdout)
                self.assertIn("ATHELIA_LAB_ALLOW_VELONA_LIVE=1", r2.stderr + r2.stdout)
                self.assertFalse((root / "runs").exists(), "no paid request/run directory should be created when gates are absent")
                # Qualification gates alone are insufficient: separate benchmark authorization is required.
                with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", VELONA_LIVE_AUTHORIZATION_ENV: "1",
                                "ATHELIA_LAB_ALLOW_VELONA_BENCHMARK": None}):
                    r3 = subprocess.run([sys.executable, str(cli), "run-arm", "--arm", "A_baseline", "--runs-dir", str(root / "runs"),
                                         "--qualification-report", str(qpath), "--confirm-live-spend"],
                                        capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(r3.returncode, 0)
                    self.assertIn("ATHELIA_LAB_ALLOW_VELONA_BENCHMARK=1", r3.stderr + r3.stdout)
                    self.assertFalse((root / "runs").exists())
            finally:
                remove_tree(root)


class QualificationOfflineTests(unittest.TestCase):
    def test_q3_tool_argument_and_q4_tool_result_validation_helpers(self):
        good = [{"id": "call_1", "type": "function", "function": {"name": "record_qualification_probe", "arguments": json.dumps({"value": "athelia-phase2"})}}]
        info = phase2._tool_call_checks(good)
        self.assertEqual(info["tool_call_count"], 1)
        self.assertTrue(info["tool_call_exactly_one"])
        self.assertTrue(info["tool_call_present"])
        self.assertTrue(info["tool_call_structured"])
        self.assertTrue(info["tool_arguments_valid"])
        self.assertTrue(info["tool_arguments_match_expected"])
        # Duplicate identical valid calls must be rejected (Q3 requires exactly one call).
        dup = phase2._tool_call_checks([good[0], {**good[0], "id": "call_2"}])
        self.assertEqual(dup["tool_call_count"], 2)
        self.assertFalse(dup["tool_call_exactly_one"])
        self.assertFalse(dup["tool_call_structured"])
        self.assertFalse(dup["tool_arguments_match_expected"])
        wrong = [{"id": "call_1", "type": "function", "function": {"name": "record_qualification_probe", "arguments": json.dumps({"value": "wrong-value"})}}]
        wi = phase2._tool_call_checks(wrong)
        self.assertTrue(wi["tool_arguments_valid"])
        self.assertFalse(wi["tool_arguments_match_expected"])
        extra = [{"id": "call_1", "type": "function", "function": {"name": "record_qualification_probe", "arguments": json.dumps({"value": "athelia-phase2", "extra": True})}}]
        ei = phase2._tool_call_checks(extra)
        self.assertTrue(ei["tool_arguments_valid"])
        self.assertFalse(ei["tool_arguments_match_expected"], "exact expected arguments only; extra keys rejected")
        malformed = [{"id": "call_1", "type": "function", "function": {"name": "record_qualification_probe", "arguments": "{not-json"}}]
        mi = phase2._tool_call_checks(malformed)
        self.assertFalse(mi["tool_arguments_valid"])
        self.assertFalse(mi["tool_call_structured"])
        self.assertFalse(mi["tool_arguments_match_expected"])
        untyped = [{"id": "call_1", "function": {"name": "record_qualification_probe", "arguments": {"value": "athelia-phase2"}}}]
        self.assertFalse(phase2._tool_call_checks(untyped)["tool_call_structured"])
        ack = json.dumps({"status": "ok", "confirmation_value": phase2.QUALIFICATION_TOOL_CONFIRMATION_VALUE})
        ai = phase2._tool_result_ack_check(ack)
        self.assertTrue(ai["tool_result_ack_exact_structured"])
        self.assertTrue(ai["tool_result_confirmation_value_matches"])
        for bad in (
            "I could not record athelia-phase2.",
            "I could not record " + phase2.QUALIFICATION_TOOL_CONFIRMATION_VALUE + ".",
            json.dumps({"status": "error", "confirmation_value": phase2.QUALIFICATION_TOOL_CONFIRMATION_VALUE}),
            json.dumps({"status": "ok", "confirmation_value": "wrong"}),
            json.dumps({"status": "ok", "confirmation_value": phase2.QUALIFICATION_TOOL_CONFIRMATION_VALUE, "extra": 1}),
            "```json\n" + ack + "\n```",
            "",
        ):
            with self.subTest(bad=bad):
                bi = phase2._tool_result_ack_check(bad)
                self.assertFalse(bi["tool_result_ack_exact_structured"])
                self.assertFalse(bi["tool_result_confirmation_value_matches"])

    def test_qualification_duplicate_tool_calls_fail_q3(self):
        good = [{"id": "call_1", "type": "function", "function": {"name": "record_qualification_probe", "arguments": json.dumps({"value": "athelia-phase2"})}}]
        info = phase2._tool_call_checks([good[0], {**good[0], "id": "call_2"}])
        self.assertFalse(info["tool_call_exactly_one"])
        self.assertFalse(info["tool_call_structured"])
        self.assertFalse(info["tool_arguments_match_expected"])

    def test_qualification_two_stage_probes_and_deferred_wallet_finalization(self):
        root = Path(tempfile.mkdtemp(prefix="velona-qual-test-"))
        try:
            steps = [
                {"tool": "record_qualification_probe", "args": {"value": "athelia-phase2"}},
                {"text": json.dumps({"status": "ok", "confirmation_value": phase2.QUALIFICATION_TOOL_CONFIRMATION_VALUE})},
            ]
            with scripted_mock(steps) as (up_port, up_root, up_log):
                with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", VELONA_LIVE_AUTHORIZATION_ENV: "1", "VELONA_API_KEY": DUMMY_KEY}):
                    rep = phase2.run_qualification(out_dir=root / "out", upstream_base_url=f"http://127.0.0.1:{up_port}/v1",
                                                   wallet_before_inr=36.0, timeout=20)
            # Stage 1: Q1-Q5 pass, immutable evidence written, Q6 pending, not yet passed/finalized.
            self.assertTrue(rep["probes_passed"], rep["checks"])
            self.assertFalse(rep["qualification_finalized"])
            self.assertFalse(rep["qualification_passed"])
            self.assertEqual(rep["wallet_reconciliation"]["status"], "pending_after_balance")
            self.assertEqual(rep["checks"]["Q6_wallet_reconciliation"], False)
            self.assertIn("finalize-qualification", rep["next_step"])
            evidence_path = root / "out" / "qualification-evidence.json"
            self.assertTrue(evidence_path.is_file())
            evidence_before = evidence_path.read_bytes()
            ledger_before = (root / "out" / "velona-qualification-ledger.json").read_bytes()
            proxy_log_before = (root / "out" / "velona-qualification-proxy.jsonl").read_bytes()
            with self.assertRaises(ConfigError):
                phase2.validate_qualification_report(root / "out" / "qualification-report.json")
            # Stage 2: finalize with actual observed after balance; no paid requests repeated.
            expected_after = round(36.0 - rep["actual_calculated_cost_inr"], 6)
            fin = phase2.finalize_qualification(root / "out", wallet_after_inr=expected_after)
            self.assertTrue(fin["qualification_finalized"])
            self.assertTrue(fin["qualification_passed"], fin["checks"])
            self.assertEqual(fin["wallet_reconciliation"]["status"], "reconciled")
            self.assertEqual(fin["checks"]["Q6_wallet_reconciliation"], True)
            self.assertEqual(evidence_path.read_bytes(), evidence_before, "evidence must remain immutable")
            self.assertEqual((root / "out" / "velona-qualification-ledger.json").read_bytes(), ledger_before,
                             "finalize must not repeat paid requests or alter ledger")
            self.assertEqual((root / "out" / "velona-qualification-proxy.jsonl").read_bytes(), proxy_log_before)
            # Idempotent repeat with identical observed values returns same finalized report.
            fin2 = phase2.finalize_qualification(root / "out", wallet_after_inr=expected_after)
            self.assertEqual(fin2["finalized_at"], fin["finalized_at"])
            # Different wallet values cannot overwrite immutable final report.
            with self.assertRaises(ConfigError):
                phase2.finalize_qualification(root / "out", wallet_after_inr=35.0)
            self.assertEqual([p["id"] for p in fin["probes"]], [
                "Q1_text_generation", "Q2_streaming", "Q3_tool_calling",
                "Q4_multi_turn_tool_result", "Q5_repeated_prefix_cache_reporting",
            ])
            self.assertTrue(fin["checks"]["Q2_ttft_measured"])
            self.assertTrue(fin["checks"]["Q2_generation_throughput_measured"])
            self.assertTrue(fin["checks"]["Q3_structured_tool_calling"])
            self.assertTrue(fin["checks"]["Q3_tool_arguments_exact_match_single_call"])
            self.assertTrue(fin["checks"]["Q4_multi_turn_tool_result"])
            self.assertTrue(fin["checks"]["Q4_tool_result_ack_exact_structured"])
            q3 = next(p for p in fin["probes"] if p["id"] == "Q3_tool_calling")
            self.assertTrue(q3["checks"]["tool_call_exactly_one"])
            self.assertEqual(q3["checks"]["tool_call_count"], 1)
            self.assertTrue(q3["checks"]["tool_call_structured"])
            self.assertTrue(q3["checks"]["tool_arguments_valid"])
            self.assertTrue(q3["checks"]["tool_arguments_match_expected"])
            q4 = next(p for p in fin["probes"] if p["id"] == "Q4_multi_turn_tool_result")
            self.assertTrue(q4["checks"]["tool_result_ack_exact_structured"])
            self.assertTrue(q4["checks"]["tool_result_confirmation_value_matches"])
            q2 = next(p for p in fin["probes"] if p["id"] == "Q2_streaming")
            self.assertIsNotNone(q2.get("time_to_first_token_ms"))
            self.assertIsNotNone(q2.get("generation_throughput_tokens_per_s"))
            req_ev = fin["actual_request_evidence"]
            self.assertEqual(req_ev["successful_requests"], 6)
            self.assertEqual(req_ev["failed_requests_conservative"], 0)
            self.assertGreater(req_ev["token_totals"]["fresh_input_tokens"], 0)
            self.assertEqual(req_ev["actual_model_identities_returned"], [phase2.VELONA_DEFAULT_MODEL_ID])
            self.assertAlmostEqual(req_ev["observed_wallet_deduction_inr"], rep["actual_calculated_cost_inr"], places=6)
            self.assertEqual(req_ev["remaining_balance_inr"], expected_after)
            self.assertTrue(req_ev["tool_call_correctness"]["Q3_tool_call_exactly_one"])
            self.assertTrue(req_ev["tool_call_correctness"]["Q3_tool_arguments_match_expected"])
            self.assertTrue(req_ev["tool_call_correctness"]["Q4_tool_result_ack_exact_structured"])
            self.assertTrue(req_ev["tool_call_correctness"]["Q4_tool_result_confirmation_value_matches"])
            rec = fin["first_paired_experiment_recommendation"]
            self.assertEqual(rec["suggested_pilot_ceiling_inr"], 0.5)
            self.assertIn("not_authorized", rec["status"])
            self.assertFalse(fin["qualification_finalized"] and fin["data_classification"] == "live_provider_qualification")
            # Offline loopback reports still cannot authorize arms.
            with self.assertRaises(ConfigError):
                phase2.validate_qualification_report(root / "out" / "qualification-report.json")
            self.assertEqual(fin["max_retries"], 0)
            self.assertTrue(fin["checks"]["model_identity_all_probes"])
            self.assertTrue(fin["checks"]["usage_reporting_all_probes_complete_consistent"])
            self.assertLess(fin["actual_calculated_cost_inr"], fin["initial_spending_target_inr"])
            self.assertLessEqual(fin["estimated_max_qualification_cost_inr"], 2.0)
            # No credential/local token persisted in qualification outputs.
            for p in (root / "out").rglob("*"):
                if p.is_file():
                    txt = p.read_text(encoding="utf-8", errors="replace")
                    self.assertNotIn(DUMMY_KEY, txt, p.name)
                    self.assertNotIn("Authorization", txt, p.name)
        finally:
            remove_tree(root)

    def test_qualification_without_wallet_statement_requires_q6_before_pass(self):
        root = Path(tempfile.mkdtemp(prefix="velona-qual-nowallet-"))
        try:
            steps = [
                {"tool": "record_qualification_probe", "args": {"value": "athelia-phase2"}},
                {"text": json.dumps({"status": "ok", "confirmation_value": phase2.QUALIFICATION_TOOL_CONFIRMATION_VALUE})},
            ]
            with scripted_mock(steps) as (up_port, up_root, up_log):
                with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", VELONA_LIVE_AUTHORIZATION_ENV: "1", "VELONA_API_KEY": DUMMY_KEY}):
                    rep = phase2.run_qualification(out_dir=root / "out", upstream_base_url=f"http://127.0.0.1:{up_port}/v1", timeout=20)
            self.assertTrue(rep["probes_passed"])
            self.assertFalse(rep["qualification_passed"])
            self.assertEqual(rep["wallet_reconciliation"]["status"], "unavailable_no_wallet_statement")
            self.assertIn("wallet", rep["next_step"].lower())
            # Missing before/after wallet evidence cannot finalize and leaves report unverified.
            with self.assertRaises(ConfigError):
                phase2.finalize_qualification(root / "out", wallet_after_inr=36.0)
            with self.assertRaises(ConfigError):
                phase2.finalize_qualification(root / "out", wallet_before_inr=36.0)
            still = json.loads((root / "out" / "qualification-report.json").read_text(encoding="utf-8"))
            self.assertFalse(still["qualification_finalized"])
            self.assertFalse(still["qualification_passed"])
            # Finalize rejecting wrong-before when stage-1 recorded a different before balance.
            with scripted_mock(steps) as (up_port2, up_root2, up_log2):
                with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", VELONA_LIVE_AUTHORIZATION_ENV: "1", "VELONA_API_KEY": DUMMY_KEY}):
                    rep2 = phase2.run_qualification(out_dir=root / "out2", upstream_base_url=f"http://127.0.0.1:{up_port2}/v1",
                                                    wallet_before_inr=36.0, timeout=20)
            with self.assertRaises(ConfigError):
                phase2.finalize_qualification(root / "out2", wallet_before_inr=30.0, wallet_after_inr=36.0)
            # Wallet mismatch produces a finalized but failed report (no arms authorized).
            mm = phase2.finalize_qualification(root / "out2", wallet_after_inr=35.0)
            self.assertTrue(mm["qualification_finalized"])
            self.assertFalse(mm["qualification_passed"])
            self.assertEqual(mm["wallet_reconciliation"]["status"], "mismatch")
            with self.assertRaises(ConfigError):
                phase2.validate_qualification_report(root / "out2" / "qualification-report.json")
        finally:
            remove_tree(root)

    def test_qualification_wrong_tool_arguments_fails_q3(self):
        root = Path(tempfile.mkdtemp(prefix="velona-qual-badq3-"))
        try:
            steps = [{"tool": "record_qualification_probe", "args": {"value": "wrong-value"}}]
            with scripted_mock(steps) as (up_port, up_root, up_log):
                with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", VELONA_LIVE_AUTHORIZATION_ENV: "1", "VELONA_API_KEY": DUMMY_KEY}):
                    rep = phase2.run_qualification(out_dir=root / "out", upstream_base_url=f"http://127.0.0.1:{up_port}/v1",
                                                   wallet_before_inr=36.0, timeout=20)
            self.assertFalse(rep["probes_passed"])
            self.assertEqual([p["id"] for p in rep["probes"]], ["Q1_text_generation", "Q2_streaming", "Q3_tool_calling"])
            q3 = rep["probes"][-1]
            self.assertTrue(q3["checks"]["tool_call_exactly_one"])
            self.assertTrue(q3["checks"]["tool_call_structured"])
            self.assertTrue(q3["checks"]["tool_arguments_valid"])
            self.assertFalse(q3["checks"]["tool_arguments_match_expected"])
            self.assertFalse(rep["checks"]["Q3_tool_arguments_exact_match_single_call"])
            expected_after = round(36.0 - rep["actual_calculated_cost_inr"], 6)
            fin = phase2.finalize_qualification(root / "out", wallet_after_inr=expected_after)
            self.assertFalse(fin["qualification_passed"])
            with self.assertRaises(ConfigError):
                phase2.validate_qualification_report(root / "out" / "qualification-report.json")
        finally:
            remove_tree(root)

    def test_qualification_negative_q4_statement_fails(self):
        root = Path(tempfile.mkdtemp(prefix="velona-qual-badq4-"))
        try:
            steps = [
                {"tool": "record_qualification_probe", "args": {"value": "athelia-phase2"}},
                {"text": "I could not record athelia-phase2."},
            ]
            with scripted_mock(steps) as (up_port, up_root, up_log):
                with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", VELONA_LIVE_AUTHORIZATION_ENV: "1", "VELONA_API_KEY": DUMMY_KEY}):
                    rep = phase2.run_qualification(out_dir=root / "out", upstream_base_url=f"http://127.0.0.1:{up_port}/v1",
                                                   wallet_before_inr=36.0, timeout=20)
            self.assertFalse(rep["probes_passed"])
            self.assertEqual([p["id"] for p in rep["probes"]], [
                "Q1_text_generation", "Q2_streaming", "Q3_tool_calling", "Q4_multi_turn_tool_result",
            ])
            q3 = next(p for p in rep["probes"] if p["id"] == "Q3_tool_calling")
            self.assertTrue(q3["checks"]["tool_call_exactly_one"])
            self.assertTrue(q3["checks"]["tool_arguments_match_expected"])
            q4 = rep["probes"][-1]
            self.assertFalse(q4["checks"]["tool_result_ack_exact_structured"])
            self.assertFalse(q4["checks"]["tool_result_confirmation_value_matches"])
            self.assertFalse(rep["checks"]["Q4_tool_result_ack_exact_structured"])
            expected_after = round(36.0 - rep["actual_calculated_cost_inr"], 6)
            fin = phase2.finalize_qualification(root / "out", wallet_after_inr=expected_after)
            self.assertFalse(fin["qualification_passed"])
            with self.assertRaises(ConfigError):
                phase2.validate_qualification_report(root / "out" / "qualification-report.json")
        finally:
            remove_tree(root)

    def test_node_ief02_component_and_adversarial_selftests(self):
        selftest = LAB_DIR / "ief" / "ief02_selftest.mjs"
        r = subprocess.run(["node", str(selftest), "--json"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        doc = json.loads(r.stdout)
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["failed"], 0)
        self.assertGreaterEqual(doc["passed"], 7)
        names = [t["name"] for t in doc["tests"]]
        self.assertTrue(any("task_manager" in n for n in names))
        self.assertTrue(any("loop prevention" in n for n in names))
        self.assertTrue(any("verification guard" in n for n in names))
        self.assertTrue(any("failure recovery" in n for n in names))
        self.assertTrue(any("effort allocation" in n for n in names))
        self.assertTrue(any("zero-intervention on small simple task" in n for n in names))

    def test_offline_observed_workload_profile_synthetic_prefix_and_economics(self):
        from athelia_lab import workload_profile
        prof = workload_profile.build_real_workload_profile()
        obs = prof["observed_deepseek_workload"]
        self.assertEqual(obs["requests"], 29832)
        self.assertEqual(obs["avg_fresh_input_tokens_per_request"], 3416)
        self.assertEqual(obs["avg_cached_input_tokens_per_request"], 408890)
        self.assertEqual(obs["avg_output_tokens_per_request"], 751)
        self.assertEqual(obs["reported_input_cache_hit_rate_percent"], 99.17)
        self.assertTrue(prof["synthetic_content_only"])
        self.assertFalse(prof["live_requests_performed"])
        self.assertEqual(prof["spend_inr"], 0.0)
        self.assertFalse(prof["full_volume_paid_replay_authorized"])
        pre = prof["prefix_stability_and_cache_preservation"]
        self.assertEqual(pre["stable_prefix_dynamic_tail"]["mean_strict_byte_prefix_retention_fraction"], 1.0)
        self.assertLess(pre["dynamic_content_in_first_system_block_risk"]["mean_strict_byte_prefix_retention_fraction"], 0.9)
        self.assertEqual(pre["stable_prefix_dynamic_tail"]["static_system_tools_prefix_retained_pairs"], 7)
        self.assertEqual(pre["dynamic_content_in_first_system_block_risk"]["static_system_tools_prefix_retained_pairs"], 0)
        self.assertEqual(pre["dynamic_content_in_first_system_block_risk"]["static_base_instructions_prefix_retained_pairs"], 7)
        econ = prof["economic_sensitivity"]
        self.assertFalse(econ["price_verified"])
        self.assertTrue(econ["full_volume_projection_exceeds_wallet"])
        self.assertGreater(econ["conservative_full_observed_volume_projection_inr"], econ["wallet_balance_inr"])
        self.assertTrue(econ["average_request_would_be_refused_by_proxy_before_dispatch"])
        self.assertGreater(econ["synthetic_average_request_reservation"]["estimated_reservation_inr"], econ["average_request_exceeds_max_per_request_cap_inr"])
        self.assertTrue(all(s["authorized"] is False for s in econ["sensitivity_scenarios"]))
        self.assertTrue(any("hypothetical" in s["rate_status"] for s in econ["sensitivity_scenarios"]))
        # Write assets/CLI path (offline) and confirm no credential text appears.
        root = Path(tempfile.mkdtemp(prefix="velona-workload-"))
        try:
            cli = LAB_DIR / "run_velona_phase2.py"
            out_j = root / "profile.json"
            out_m = root / "profile.md"
            r = subprocess.run([sys.executable, str(cli), "workload-profile", "--out-json", str(out_j), "--out-md", str(out_m)],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            txt = out_j.read_text(encoding="utf-8") + out_m.read_text(encoding="utf-8")
            for forbidden in ("VELONA_API_KEY=", "Bearer ", "live_requests_performed=True", "spend_inr=1"):
                self.assertNotIn(forbidden, txt)
        finally:
            remove_tree(root)


class Phase2EnginePolicyTests(unittest.TestCase):
    def test_runtime_verification_placeholders_are_expanded_outside_workspace(self):
        root = Path(tempfile.mkdtemp(prefix="velona-policy-test-"))
        try:
            from athelia_lab.config import load_suite
            resolved = resolve_experiment(base_velona_doc())
            task = copy.deepcopy(load_suite("pricing-suite", "1.0.0").tasks_by_id["pricing_tax_fix"])
            task["acceptance"]["command"] = [
                "python", "verify.py", "{{WORKSPACE}}", "{{TRIAL_ID}}", "{{CHECK_RESULTS}}",
                "{{CONTEXT_FILE}}", "{{PYTHON}}", "{{LAB_ROOT}}", "{{BENCH_ROOT}}", "{{TASK_ID}}",
            ]
            trial_dir = root / "trial"
            workspace = root / "ws"
            workspace.mkdir(parents=True)
            trial = EngineTrial(
                trial_id="t1", trial_dir=trial_dir, workspace=workspace, task=task,
                experiment=resolved["experiment"], fixture_root=resolved["fixture_root"], run_dir=root / "run",
            )
            trial.runtime.mkdir(parents=True)
            trial._write_runtime_policy()
            policy = json.loads((trial.runtime / "policy.json").read_text(encoding="utf-8"))
            verify = policy["workspaces"][str(workspace.resolve())]["verify"]
            self.assertIsNotNone(verify)
            command = verify["command"]
            self.assertFalse(any("{{" in part for part in command), command)
            self.assertIn(str(trial_dir / "bench-check-results.json"), command)
            self.assertIn(str(trial_dir / "eval-context.json"), command)
            # Runtime placeholders substitute the workspace path as provided (which on Windows
            # runners may be an 8.3 short path); policy keys use the resolved canonical path.
            self.assertIn(str(workspace), command)
            self.assertNotIn("{{CHECK_RESULTS}}", " ".join(command))
        finally:
            remove_tree(root)


@unittest.skipUnless(INTEGRATION, "integration tests skipped")
class Phase2EngineIntegrationTests(unittest.TestCase):
    def test_velona_live_path_end_to_end_offline_loopback_with_inr_ledger(self):
        root = Path(tempfile.mkdtemp(prefix="velona-engine-test-"))
        try:
            base = resolve_experiment(base_velona_doc())
            task = resolve_experiment(base_velona_doc())  # suite loaded below
            from athelia_lab.config import load_suite
            suite_task = load_suite("pricing-suite", "1.0.0").tasks_by_id["pricing_tax_fix"]
            with scripted_mock(suite_task["mock_script"]["steps"]) as (up_port, up_root, up_log):
                doc = base_velona_doc()
                doc["provider"] = phase2.provider_config(base_url=f"http://127.0.0.1:{up_port}/v1")
                with env_guard({"ATHELIA_LAB_ALLOW_LIVE": "1", VELONA_LIVE_AUTHORIZATION_ENV: "1", "VELONA_API_KEY": DUMMY_KEY}):
                    rdir, summary = run_experiment(doc, runs_dir=root / "runs", run_id="engine-test-1")
                t = collect_trials(rdir, load_run(rdir))[0]
                self.assertEqual(t["classification"], "success", t.get("infra_error") or t.get("error"))
                self.assertTrue(t["acceptance"]["passed"])
                self.assertEqual(t["verification"]["runtime_task_state"], "verified")
                va = t["measurements"]["velona_accounting"]
                self.assertEqual(va["status"], "measured_velona_proxy_inr_accounting")
                self.assertEqual(va["requests"]["proxy_upstream_attempts"], 4)
                self.assertEqual(va["requests"]["completed_with_usage"], 4)
                self.assertEqual(va["requests"]["proxy_upstream_retries"], 0)
                self.assertFalse(va["requests"]["automatic_provider_fallback"])
                self.assertGreater(va["cost_totals"]["calculated_provider_usage_cost_inr"], 0)
                self.assertTrue(va["token_totals"]["fresh_input_tokens"] > 0)
                self.assertGreater(va["latency_ms"]["count"], 0)
                self.assertIn("velona-proxy.jsonl", t["artifacts"]["files"])
                self.assertIn("velona-proxy-config.json", t["artifacts"]["files"])
                self.assertIn("velona-spend-ledger-snapshot.json", t["artifacts"]["files"])
                self.assertEqual(summary["totals"]["cost_inr"], va["cost_totals"]["calculated_provider_usage_cost_inr"])
                self.assertFalse(summary["offline_mock_only"])
                # Upstream received exact model identity; provider credential never persisted anywhere.
                ups = [json.loads(l) for l in up_log.read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertTrue(ups and all(u.get("model") == phase2.VELONA_DEFAULT_MODEL_ID for u in ups if u.get("primary")))
                for p in (root / "runs").rglob("*"):
                    if p.is_file() and p.suffix in (".json", ".jsonl", ".txt"):
                        txt = p.read_text(encoding="utf-8", errors="replace")
                        self.assertNotIn(DUMMY_KEY, txt, str(p))
                        self.assertNotIn("Authorization", txt, str(p))
        finally:
            remove_tree(root)

    def test_ief02_adaptive_and_zero_intervention_engine_integration(self):
        root = Path(tempfile.mkdtemp(prefix="ief02-engine-test-"))
        try:
            for example, mode in (("example-ief02-adaptive", "adaptive"), ("example-ief02-adaptive-zero", "zero_intervention")):
                _, doc = load_experiment_document(example)
                doc = copy.deepcopy(doc)
                doc["tasks"] = ["pricing_audit"]
                rdir, _ = run_experiment(doc, runs_dir=root, run_id=f"ief02-{mode}", experiment_path=example, experiment_file_sha256="0" * 64)
                t = collect_trials(rdir, load_run(rdir))[0]
                self.assertEqual(t["classification"], "success", t.get("infra_error") or t.get("error"))
                self.assertTrue(t["acceptance"]["passed"])
                ev = t["measurements"]["ief"]["events"]
                self.assertFalse([e for e in ev if e.get("event") == "ief.error"], [e for e in ev if e.get("event") == "ief.error"])
                dec = [e for e in ev if e.get("event") == "adaptive_controller.decision" and e.get("scope") == "context"]
                self.assertTrue(dec and dec[-1]["mode"] == mode, dec[-1] if dec else "no decisions")
                names = [e.get("event") for e in ev]
                if mode == "zero_intervention":
                    self.assertTrue(all(d.get("allowed") is False and d.get("reason") == "zero_intervention_baseline" for d in dec[-1]["decisions"].values()))
                    for forbidden in ("task_memory.snapshot", "tool_reduction.applied", "execution_task_manager.injected", "verification_guard.injected", "failure_recovery.injected", "loop_prevention.redundant_result_suppressed", "execution_effort_allocation.selected"):
                        self.assertNotIn(forbidden, names)
                else:
                    self.assertIn("execution_task_manager.injected", names)
                    self.assertIn("execution_effort_allocation.selected", names)
                    self.assertIn("tool_reduction.applied", names)
                summary = t["measurements"]["ief"]["summary"]["execution_intelligence"]
                self.assertGreater(summary["controller_context_decisions"], 0)
                self.assertEqual(summary["controller_last_mode"], mode)
        finally:
            remove_tree(root)


if __name__ == "__main__":
    unittest.main()
