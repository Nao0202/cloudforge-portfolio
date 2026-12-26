"""F-04: fixed process allowlist and end-to-end local fixture."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation_history import create_history, read_full_snapshot
from apps.api.process_observation import collect_process_round, process_status
from scripts.check_history_restore import copy_history, read_backup_snapshot, verify_restored
from scripts.check_synthetic_mvp import dashboard


class ProcessTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite3"
        self.now = datetime(2026, 12, 23, tzinfo=timezone.utc)

    def cli(self, *args):
        result = subprocess.run([sys.executable, "-B", "-m", "apps.api.synthetic_monitor",
                                 args[0], str(self.path), *args[1:]], capture_output=True,
                                text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_owned_child_and_read_only_views(self):
        self.cli("run", "--compare", "--process-fixture")
        before = self.path.read_bytes()
        history = self.cli("process-history")
        self.assertEqual([(row["process_id"], row["outcome"]) for row in history], [
            ("fixture-worker", "running"), ("fixture-unreadable", "unavailable"),
            ("fixture-worker", "exited"), ("fixture-unreadable", "unavailable"),
        ])
        self.assertTrue(all(set(row) == {"sequence", "process_id", "outcome", "observed_at"} for row in history))
        status = self.cli("status")
        http = json.loads(dashboard(self.path, "/status.json"))
        self.assertEqual(http["processes"], status["processes"])
        self.assertEqual([r["state"] for r in status["processes"]], ["DOWN", "UNKNOWN"])
        self.assertEqual([r["state"] for r in status["targets"]], ["OK", "OK"])
        page = dashboard(self.path)
        self.assertIn('data-process="fixture-worker"><h3>fixture-worker</h3><p class="state DOWN">', page)
        self.assertIn('data-process="fixture-unreadable"><h3>fixture-unreadable</h3><p class="state UNKNOWN">', page)
        self.assertEqual(self.path.read_bytes(), before)

    def test_allowlist_is_checked_before_probe_invocation(self):
        create_history(self.path, process_fixture=True)
        invoked = []
        def denied():
            invoked.append("allowed")
            raise PermissionError("synthetic secret detail")
        def forbidden():
            self.fail("non-allowlisted probe invoked")
        collect_process_round(self.path, {"fixture-worker": denied, "unauthorized": forbidden}, clock=lambda: self.now)
        rows = read_full_snapshot(self.path)[3]
        self.assertEqual(invoked, ["allowed"])
        self.assertEqual([r["outcome"] for r in rows], ["unavailable", "unavailable"])
        self.assertNotIn("secret detail", json.dumps(rows))
        self.assertEqual([v["reason"] for v in process_status(rows, now=self.now)],
                         ["process_unavailable", "process_unavailable"])

    def test_missing_stale_invalid_and_unavailable_are_not_exit(self):
        create_history(self.path, process_fixture=True)
        self.assertEqual([v["reason"] for v in process_status(read_full_snapshot(self.path)[3], now=self.now)],
                         ["no_report", "no_report"])
        collect_process_round(self.path, {"fixture-worker": lambda: True, "fixture-unreadable": lambda: False},
                              clock=lambda: self.now)
        rows = read_full_snapshot(self.path)[3]
        self.assertEqual([v["state"] for v in process_status(rows, now=self.now+timedelta(seconds=29))], ["OK", "DOWN"])
        self.assertEqual([v["reason"] for v in process_status(rows, now=self.now+timedelta(seconds=30))],
                         ["stale_report", "stale_report"])
        self.assertEqual([v["reason"] for v in process_status(rows, now=self.now-timedelta(seconds=1))],
                         ["invalid_report", "invalid_report"])
        collect_process_round(self.path, {"fixture-worker": lambda: 0}, clock=lambda: self.now+timedelta(seconds=1))
        self.assertEqual([v["state"] for v in process_status(read_full_snapshot(self.path)[3],
                                                             now=self.now+timedelta(seconds=1))], ["UNKNOWN", "UNKNOWN"])

    def test_old_db_and_missing_history_remain_read_only(self):
        create_history(self.path)
        before = self.path.read_bytes()
        self.assertEqual(self.cli("status")["processes"], [])
        self.assertEqual(self.cli("process-history"), [])
        self.assertEqual(self.path.read_bytes(), before)

    def test_restored_history_detects_lost_process_rows(self):
        create_history(self.path, process_fixture=True)
        collect_process_round(self.path, {"fixture-worker": lambda: True}, clock=lambda: self.now)
        expected = read_backup_snapshot(self.path)
        dest = self.path.with_name("restored.sqlite3")
        copy_history(self.path, dest)
        verify_restored(dest, expected)
        with sqlite3.connect(dest) as db:
            db.execute("DELETE FROM process_observations WHERE process_id = 'fixture-worker'")
        with self.assertRaises(RuntimeError):
            verify_restored(dest, expected)
