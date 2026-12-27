"""Exercise persisted fictional budget across distinct gateways and connections."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from apps.api.ai_budget_store import SQLiteBudget, BudgetStorageError
from apps.api.ai_gateway import gateway_demo, request, usage_snapshot


class PersistentBudgetTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "budget.sqlite3"

    def test_restart_preserves_confirmed_and_denied(self):
        budget = SQLiteBudget(self.path, 16, create=True)
        with gateway_demo("success", budget=budget) as (port, token, _):
            self.assertEqual(request(port, token, "fast")[0], 200)
        budget = SQLiteBudget(self.path, 16)
        with gateway_demo("success", budget=budget) as (port, token, fixture):
            self.assertEqual(request(port, token, "fast")[0], 429)
            self.assertEqual(fixture.calls, [])
            snapshot = usage_snapshot(port, token)[1]
            self.assertEqual(snapshot["spent_credits"], 16)
            self.assertEqual(snapshot["models"]["fast"]["budget_denied"], 1)

    def test_pending_survives_interruption_and_settles_only_once(self):
        first = SQLiteBudget(self.path, 16, create=True)
        ticket = first.reserve("fast")
        second = SQLiteBudget(self.path, 16)
        self.assertEqual(second.snapshot()["reserved_credits"], 16)
        self.assertIsNone(second.reserve("fast"))
        result = {"attempts": 1, "duration_ms": 3, "status": "ok",
                  "usage": {"input_tokens": 8, "output_tokens": 4}}
        second.finish(ticket, 200, result)
        with self.assertRaises(KeyError):
            first.finish(ticket, 200, result)
        self.assertEqual(first.snapshot()["spent_credits"], 16)

    def test_ambiguous_outcome_and_explicit_rejection_have_distinct_restart_state(self):
        budget = SQLiteBudget(self.path, 16, create=True)
        with gateway_demo("rate-limit", budget=budget) as (port, token, _):
            self.assertEqual(request(port, token, "fast")[0], 429)
        budget = SQLiteBudget(self.path, 16)
        self.assertEqual(budget.snapshot()["available_credits"], 16)
        with gateway_demo("timeout", budget=budget) as (port, token, _):
            self.assertEqual(request(port, token, "fast")[0], 504)
        budget = SQLiteBudget(self.path, 16)
        self.assertEqual(budget.snapshot()["uncertain_credits"], 16)
        self.assertIsNone(budget.reserve("fast"))

    def test_parallel_distinct_gateways_share_cap(self):
        budget = SQLiteBudget(self.path, 16, create=True)
        peer = SQLiteBudget(self.path, 16)
        with gateway_demo("success", budget=budget) as a, gateway_demo("success", budget=peer) as b:
            ready = Barrier(4)
            def send(i):
                port, token, _ = (a, b)[i % 2]
                ready.wait(timeout=3)
                return request(port, token, "fast")[0]
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(sorted(pool.map(send, range(4))), [200, 429, 429, 429])
            self.assertEqual(len(a[2].calls) + len(b[2].calls), 1)
        self.assertEqual(peer.snapshot()["available_credits"], 0)

    def test_missing_corrupt_and_wrong_limit_fail_closed(self):
        with self.assertRaises(BudgetStorageError):
            SQLiteBudget(self.path, 16)
        self.assertFalse(self.path.exists())
        budget = SQLiteBudget(self.path, 16, create=True)
        with self.assertRaises(BudgetStorageError):
            SQLiteBudget(self.path, 32)
        with self.assertRaises(BudgetStorageError):
            SQLiteBudget(self.path, 16, create=True)
        self.path.write_bytes(b"not a budget")
        with gateway_demo("success", budget=budget) as (port, token, fixture):
            self.assertEqual(request(port, token, "fast"), (503, {
                "error": "budget_storage_unavailable", "attempts": 0}))
            self.assertEqual(usage_snapshot(port, token)[0], 503)
            self.assertEqual(fixture.calls, [])

    def test_invalid_ledger_state_refuses_dispatch(self):
        budget = SQLiteBudget(self.path, 16, create=True)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO tickets (id,model,state) VALUES ('synthetic','quality','pending')")
        with self.assertRaises(BudgetStorageError):
            budget.reserve("fast")

    def test_failed_settlement_retains_reservation(self):
        class FailedSettlement(SQLiteBudget):
            def finish(self, ticket, status, result):
                raise BudgetStorageError("synthetic_failure")
        budget = FailedSettlement(self.path, 16, create=True)
        with gateway_demo("success", budget=budget) as (port, token, fixture):
            status, result = request(port, token, "fast")
            self.assertEqual((status, result["charge_state"]), (503, "uncertain"))
            self.assertEqual(fixture.calls, ["fixture-fast"])
            self.assertEqual(request(port, token, "fast")[0], 429)
        self.assertEqual(SQLiteBudget(self.path, 16).snapshot()["reserved_credits"], 16)

    def test_process_exit_after_reservation_is_not_a_free_reset(self):
        subprocess.run([sys.executable, "-B", "-c",
                        "from apps.api.ai_budget_store import SQLiteBudget; "
                        "import sys, os; b=SQLiteBudget(sys.argv[1],16,create=True); "
                        "assert b.reserve('fast'); os._exit(0)", str(self.path)], check=True)
        budget = SQLiteBudget(self.path, 16)
        self.assertEqual(budget.snapshot()["reserved_credits"], 16)
        self.assertIsNone(budget.reserve("fast"))
