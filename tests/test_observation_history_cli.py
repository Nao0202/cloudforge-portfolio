"""Validate the real monitoring entry point and persisted history."""
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class ObservationHistoryCliTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history #1.sqlite3"

    def invoke(self, mode):
        return subprocess.run(
            [sys.executable, "-m", "apps.api.synthetic_monitor", mode, str(self.path)],
            capture_output=True, text=True, timeout=12,
        )

    def test_real_timeout_and_recovery_survive_separate_process(self):
        run = self.invoke("run")
        self.assertEqual(run.returncode, 0, run.stderr)
        reread = self.invoke("history")
        self.assertEqual(reread.returncode, 0, reread.stderr)
        rows = json.loads(reread.stdout)
        self.assertEqual(rows, json.loads(run.stdout))
        self.assertEqual([row["sequence"] for row in rows], [1, 2, 3])
        self.assertEqual(
            [(row["outcome"], row["state"], row["reason"]) for row in rows],
            [("success", "OK", "probe_succeeded"),
             ("timeout", "DEGRADED", "probe_timeout"),
             ("success", "OK", "probe_succeeded")],
        )
        timestamps = [datetime.fromisoformat(row["observed_at"]) for row in rows]
        self.assertEqual(timestamps, sorted(timestamps))
        for row in rows:
            self.assertEqual(row["observed_at"], row["received_at"])
            self.assertIsNotNone(datetime.fromisoformat(row["observed_at"]).utcoffset())

    def test_run_refuses_to_overwrite_existing_file(self):
        original = b"do not modify this file"
        self.path.write_bytes(original)
        result = self.invoke("run")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.path.read_bytes(), original)

    def test_history_does_not_create_a_missing_database(self):
        result = self.invoke("history")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.path.exists())
