"""Real loopback operational metrics and explicit sample scope."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import json
import unittest
from unittest.mock import patch

from apps.api.ai_budget import Budget
from apps.api.ai_budget_store import SQLiteBudget, BudgetStorageError
from apps.api.ai_gateway import gateway_demo, request, metrics_snapshot, usage_snapshot
from apps.api.ai_metrics import GatewayMetrics


class MetricsTests(unittest.TestCase):
    def row(self, port, token, model="fast"):
        status, snapshot = metrics_snapshot(port, token)
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["scope"], "gateway_process_session")
        self.assertNotIn(token, json.dumps(snapshot))
        row = snapshot["models"][model]
        self.assertEqual(row["started"], row["in_flight"] + row["completed"])
        self.assertEqual(sum(row["outcomes"].values()), row["completed"])
        self.assertEqual(row["duration_buckets_le_ms"]["+Inf"], row["completed"])
        self.assertEqual(list(row["duration_buckets_le_ms"].values()),
                         sorted(row["duration_buckets_le_ms"].values()))
        return row

    def test_zero_samples_not_healthy(self):
        with gateway_demo("success") as (port, token, fixture):
            row = self.row(port, token)
            self.assertIsNone(row["service_sample"]["success_ratio"])
            self.assertEqual(row["completed"], 0)
            self.assertEqual(fixture.calls, [])

    def test_retry_one_request_two_attempts_and_model_isolation(self):
        with gateway_demo("recover", budget_limit=16) as (port, token, fixture):
            self.assertEqual(request(port, token, "fast")[0], 200)
            self.assertEqual(request(port, token, "fast")[0], 429)
            self.assertEqual(request(port, token, "quality")[0], 429)
            row = self.row(port, token)
            self.assertEqual(row["completed"], 2)
            self.assertEqual(row["known_upstream_attempts"], 2)
            self.assertEqual(row["outcomes"]["ok"], 1)
            self.assertEqual(row["outcomes"]["budget_exceeded"], 1)
            self.assertEqual(row["service_sample"]["eligible"], 1)
            self.assertEqual(row["service_sample"]["success_ratio"], 1)
            self.assertIsNone(self.row(port, token, "quality")["service_sample"]["success_ratio"])
            self.assertEqual(len(fixture.calls), 2)

    def test_failure_classification_and_attempts(self):
        for scenario, reason, code, attempts in (
                ("rate-limit", "rate_limited", 429, 2),
                ("unavailable", "unavailable", 503, 2),
                ("timeout", "upstream_timeout", 504, 1),
                ("invalid", "invalid_response", 502, 1)):
            with self.subTest(scenario=scenario), gateway_demo(scenario) as (port, token, _):
                self.assertEqual(request(port, token, "fast")[0], code)
                row = self.row(port, token)
                self.assertEqual(row["outcomes"][reason], 1)
                self.assertEqual(row["known_upstream_attempts"], attempts)
                self.assertEqual(row["service_sample"]["failure"], 1)
                self.assertEqual(row["service_sample"]["success_ratio"], 0)

    def test_auth_and_invalid_requests_not_in_population(self):
        with gateway_demo("success") as (port, token, fixture):
            self.assertEqual(metrics_snapshot(port, "wrong")[0], 401)
            self.assertEqual(request(port, "wrong", "fast")[0], 401)
            with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as c:
                c.request("POST", "/v1/generate", b"{}", {
                    "Authorization": "Bearer " + token, "Content-Type": "application/json"})
                self.assertEqual(c.getresponse().status, 400)
            self.assertEqual(self.row(port, token)["started"], 0)
            self.assertEqual(fixture.calls, [])

    def test_storage_unavailable_is_distinct_and_no_dispatch(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "budget.sqlite"
            budget = SQLiteBudget(path, 16, create=True)
            path.write_bytes(b"not a database")
            with gateway_demo("success", budget=budget) as (port, token, fixture):
                self.assertEqual(request(port, token, "fast")[0], 503)
                row = self.row(port, token)
                self.assertEqual(row["outcomes"]["budget_storage_unavailable"], 1)
                self.assertEqual(row["known_upstream_attempts"], 0)
                self.assertEqual(fixture.calls, [])
                self.assertEqual(usage_snapshot(port, token)[0], 503)

    def test_settlement_failure_is_not_success(self):
        class Failed(Budget):
            def finish(self, ticket, status, result):
                raise BudgetStorageError("synthetic")
        with gateway_demo("success", budget=Failed(16)) as (port, token, fixture):
            self.assertEqual(request(port, token, "fast")[0], 503)
            row = self.row(port, token)
            self.assertEqual(row["outcomes"]["budget_settlement_unavailable"], 1)
            self.assertEqual(row["known_upstream_attempts"], 1)
            self.assertEqual(fixture.calls, ["fixture-fast"])

    def test_unexpected_error_is_unknown_not_zero_attempts(self):
        with patch("apps.api.ai_gateway.route", side_effect=RuntimeError("synthetic")):
            with gateway_demo("success", budget_limit=16) as (port, token, _):
                self.assertEqual(request(port, token, "fast")[0], 500)
                row = self.row(port, token)
                self.assertEqual(row["outcomes"]["gateway_error"], 1)
                self.assertEqual(row["unknown_attempt_requests"], 1)
                self.assertEqual(usage_snapshot(port, token)[1]["reserved_credits"], 16)

    def test_pending_and_completed_are_consistent_during_concurrency(self):
        class Blocking(Budget):
            def reserve(self, model):
                entered.set()
                self.assert_released()
                return super().reserve(model)

            def assert_released(self):
                if not release.wait(3):
                    raise RuntimeError("test_timeout")
        entered, release = Event(), Event()
        with gateway_demo("success", budget=Blocking()) as (port, token, _):
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = [pool.submit(request, port, token, "fast") for _ in range(2)]
                try:
                    self.assertTrue(entered.wait(2))
                    row = self.row(port, token)
                    self.assertGreaterEqual(row["in_flight"], 1)
                    self.assertEqual(row["completed"], 0)
                    self.assertIsNone(row["service_sample"]["success_ratio"])
                finally:
                    release.set()
                self.assertEqual([f.result()[0] for f in pending], [200, 200])
            row = self.row(port, token)
            self.assertEqual((row["in_flight"], row["completed"]), (0, 2))

    def test_restart_resets_metrics_but_not_persistent_budget(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "budget.sqlite"
            with gateway_demo("success", budget=SQLiteBudget(path, 16, create=True)) as (p,t,_):
                self.assertEqual(request(p,t,"fast")[0],200)
                self.assertEqual(self.row(p,t)["completed"],1)
            with gateway_demo("success", budget=SQLiteBudget(path,16)) as (p,t,_):
                self.assertEqual(self.row(p,t)["completed"],0)
                self.assertEqual(usage_snapshot(p,t)[1]["spent_credits"],16)

    def test_latency_buckets_round_up_and_service_sample(self):
        metrics = GatewayMetrics()
        with patch("apps.api.ai_metrics.time.monotonic_ns", side_effect=[0, 250_000_001, 0, 250_000_000]):
            metrics.end("fast", metrics.begin("fast"), "ok", 1)
            metrics.end("fast", metrics.begin("fast"), "ok", 1)
        row = metrics.snapshot()["models"]["fast"]
        self.assertEqual(row["duration_buckets_le_ms"]["250"], 1)
        self.assertEqual(row["duration_buckets_le_ms"]["500"], 2)
        self.assertEqual(row["duration_ms_total"], 501)
        self.assertEqual(row["service_sample"]["success_within_250ms_ratio"], .5)
