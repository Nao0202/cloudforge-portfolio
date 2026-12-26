"""Local synthetic notification receipts survive replay and competing processes."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, record, read_monitor_snapshot
from scripts.check_history_restore import copy_history
from scripts.check_synthetic_mvp import dashboard


class LocalReceiptTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "history.sqlite3"
        create_history(self.path, targets=("primary", "reference"))
        self.now = datetime.now(timezone.utc) - timedelta(minutes=1)

    def add(self, outcome, offset, target="primary"):
        observed = self.now + timedelta(seconds=offset)
        record(self.path, Report(outcome, observed, observed), target=target)

    def command(self, name="deliver-local", path=None):
        return [sys.executable, "-B", "-m", "apps.api.synthetic_monitor", name, str(path or self.path)]

    def run_delivery(self, path=None):
        result = subprocess.run(self.command(path=path), capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_replay_restart_recovery_and_restore_preserve_event_receipts(self):
        self.add(Outcome.TIMEOUT, 0)
        self.add(Outcome.TIMEOUT, 1)
        self.add(Outcome.SUCCESS, 0)  # Simultaneous success cannot close timeout.
        self.add(Outcome.SUCCESS, 2, "reference")
        before = read_monitor_snapshot(self.path)
        first = self.run_delivery()
        self.assertEqual(first["total_receipts"], 1)
        self.assertEqual(first["newly_recorded"][0]["kind"], "probe_timeout")
        self.assertEqual(self.run_delivery(), {"newly_recorded": [], "total_receipts": 1})
        self.assertEqual(read_monitor_snapshot(self.path), before)
        self.add(Outcome.SUCCESS, 3)
        self.add(Outcome.TIMEOUT, 4, "reference")
        self.add(Outcome.TIMEOUT, 5)
        next_batch = self.run_delivery()
        self.assertEqual(next_batch["total_receipts"], 4)
        self.assertEqual([(e["target"], e["kind"]) for e in next_batch["newly_recorded"]],
                         [("primary", "probe_recovered"), ("reference", "probe_timeout"),
                          ("primary", "probe_timeout")])
        before = self.path.read_bytes()
        dashboard(self.path, "/status.json")
        self.assertEqual(self.path.read_bytes(), before)
        restored = self.path.with_name("restored.sqlite3")
        copy_history(self.path, restored)
        self.assertEqual(self.run_delivery(restored), {"newly_recorded": [], "total_receipts": 4})

    def test_conflict_rolls_back_instead_of_recording_new_events(self):
        self.add(Outcome.TIMEOUT, 0)
        self.run_delivery()
        self.add(Outcome.SUCCESS, 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE local_notice_receipts SET kind = 'probe_recovered'")
        before = self.path.read_bytes()
        result = subprocess.run(self.command(), capture_output=True, text=True, timeout=8)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("receipt conflicts", result.stderr)
        self.assertEqual(self.path.read_bytes(), before)

    def test_competing_processes_record_only_one_receipt(self):
        self.add(Outcome.TIMEOUT, 0)
        processes = []
        try:
            for _ in range(2):
                processes.append(subprocess.Popen(self.command(), stdout=subprocess.PIPE,
                                                  stderr=subprocess.PIPE, text=True))
            results = []
            for process in processes:
                stdout, stderr = process.communicate(timeout=8)
                self.assertEqual(process.returncode, 0, stderr)
                results.append(json.loads(stdout))
            self.assertEqual(sum(len(result["newly_recorded"]) for result in results), 1)
            self.assertTrue(all(result["total_receipts"] == 1 for result in results))
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

    def test_missing_history_is_not_created(self):
        missing = self.path.with_name("missing.sqlite3")
        result = subprocess.run(self.command(path=missing), capture_output=True, text=True, timeout=8)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing.exists())
