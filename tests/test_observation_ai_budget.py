"""Real loopback admission, synthetic cost accounting, and concurrent budget caps."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
import unittest

from apps.api.ai_budget import Budget, max_cost, usage_cost
from apps.api.ai_gateway import gateway_demo, request, usage_snapshot


class BudgetTests(unittest.TestCase):
    def snapshot(self, port, token):
        status, result = usage_snapshot(port, token)
        self.assertEqual(status, 200)
        self.assertEqual(result["unit"], "fictional_credits")
        self.assertEqual(result["limit_credits"], result["available_credits"] +
                         result["spent_credits"] + result["reserved_credits"] +
                         result["uncertain_credits"])
        self.assertNotIn(token, json.dumps(result))
        return result

    def test_model_prices_and_exact_limit(self):
        with gateway_demo("success", budget_limit=62) as (port, token, fixture):
            status, quality = request(port, token, "quality")
            self.assertEqual((status, quality["simulated_cost_credits"]), (200, 46))
            status, fast = request(port, token, "fast")
            self.assertEqual((status, fast["simulated_cost_credits"]), (200, 16))
            status, denied = request(port, token, "fast")
            self.assertEqual((status, denied["status"], denied["attempts"]),
                             (429, "budget_exceeded", 0))
            self.assertEqual(fixture.calls, ["fixture-quality", "fixture-fast"])
            summary = self.snapshot(port, token)
            self.assertEqual(summary["spent_credits"], 62)
            self.assertEqual(summary["available_credits"], 0)
            self.assertEqual(summary["models"]["quality"]["output_tokens"], 10)
            self.assertEqual(summary["models"]["fast"]["budget_denied"], 1)

    def test_expensive_request_is_not_silently_downgraded(self):
        with gateway_demo("success", budget_limit=16) as (port, token, fixture):
            status, result = request(port, token, "quality")
            self.assertEqual((status, result["attempts"]), (429, 0))
            self.assertEqual(fixture.calls, [])
            status, _ = request(port, token, "fast")
            self.assertEqual(status, 200)

    def test_explicit_rejection_returns_reservation_and_tracks_attempts(self):
        for scenario, expected in [("rate-limit", 429), ("unavailable", 503)]:
            with self.subTest(scenario=scenario), gateway_demo(scenario, budget_limit=16) as (port, token, fixture):
                for _ in range(2):
                    status, result = request(port, token, "fast")
                    self.assertEqual((status, result["charge_state"]), (expected, "fixture_rejected"))
                summary = self.snapshot(port, token)
                self.assertEqual(summary["available_credits"], 16)
                self.assertEqual(summary["models"]["fast"]["upstream_rejected"], 2)
                self.assertEqual(summary["models"]["fast"]["attempts"], 4)
                self.assertEqual(len(fixture.calls), 4)

    def test_ambiguous_outcome_retains_budget_and_prevents_retry(self):
        for scenario, code in [("timeout", 504), ("invalid", 502)]:
            with self.subTest(scenario=scenario), gateway_demo(scenario, budget_limit=16) as (port, token, fixture):
                status, result = request(port, token, "fast")
                self.assertEqual((status, result["charge_state"]), (code, "uncertain"))
                self.assertIsNone(result["simulated_cost_credits"])
                status, denied = request(port, token, "fast")
                self.assertEqual((status, denied["attempts"]), (429, 0))
                summary = self.snapshot(port, token)
                self.assertEqual(summary["uncertain_credits"], 16)
                self.assertEqual(summary["spent_credits"], 0)
                self.assertEqual(summary["models"]["fast"]["unknown"], 1)
                self.assertEqual(fixture.calls, ["fixture-fast"])

    def test_recovered_request_counts_one_usage_not_two(self):
        with gateway_demo("recover", budget_limit=16) as (port, token, fixture):
            status, result = request(port, token, "fast")
            self.assertEqual((status, result["attempts"]), (200, 2))
            summary = self.snapshot(port, token)
            self.assertEqual(summary["spent_credits"], 16)
            self.assertEqual(summary["models"]["fast"]["input_tokens"], 8)
            self.assertEqual(summary["models"]["fast"]["attempts"], 2)

    def test_parallel_requests_cannot_overspend(self):
        with gateway_demo("success", budget_limit=16) as (port, token, fixture):
            ready = Barrier(4)
            def send(_):
                ready.wait(timeout=3)
                return request(port, token, "fast")[0]
            with ThreadPoolExecutor(max_workers=4) as pool:
                statuses = list(pool.map(send, range(4)))
            self.assertEqual(sorted(statuses), [200, 429, 429, 429])
            self.assertEqual(fixture.calls, ["fixture-fast"])
            self.assertEqual(self.snapshot(port, token)["available_credits"], 0)

    def test_snapshot_requires_authentication(self):
        with gateway_demo("success", budget_limit=16) as (port, token, fixture):
            self.assertEqual(usage_snapshot(port, "wrong")[0], 401)
            self.assertEqual(self.snapshot(port, token)["models"]["fast"]["admitted"], 0)
            self.assertEqual(fixture.calls, [])

    def test_pending_reservation_is_authoritative_and_duplicate_finish_fails(self):
        budget = Budget(16)
        ticket = budget.reserve("fast")
        self.assertIsNotNone(ticket)
        self.assertEqual(budget.snapshot()["reserved_credits"], 16)
        self.assertIsNone(budget.reserve("fast"))
        result = {"status": "ok", "attempts": 1, "duration_ms": 1,
                  "usage": {"input_tokens": 8, "output_tokens": 4}}
        budget.finish(ticket, 200, result)
        with self.assertRaises(KeyError):
            budget.finish(ticket, 200, result)
        self.assertEqual(budget.snapshot()["spent_credits"], 16)

    def test_invalid_cost_values_are_never_accepted(self):
        self.assertEqual(max_cost("fast"), 16)
        self.assertEqual(max_cost("quality"), 46)
        for invalid in [True, -1, 1_000_001, 1.0]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Budget(invalid)
        for invalid in [True, -1, 9, "8"]:
            self.assertIsNone(usage_cost("fast", {"input_tokens": invalid, "output_tokens": 4}))
        budget = Budget(16)
        ticket = budget.reserve("fast")
        state = budget.finish(ticket, 200, {"status": "ok", "attempts": 1, "duration_ms": 1,
                          "usage": {"input_tokens": 999, "output_tokens": 4}})
        self.assertEqual(state["charge_state"], "uncertain")
        self.assertEqual(budget.snapshot()["uncertain_credits"], 16)
