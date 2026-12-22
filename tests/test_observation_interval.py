"""Run repeated observations and exercise shutdown through the real CLI."""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest


class ObservationIntervalTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "history.sqlite3"

    def command(self, mode, *args):
        return [sys.executable, "-m", "apps.api.synthetic_monitor",
                mode, str(self.file), *args]

    def run_cli(self, mode, *args):
        return subprocess.run(self.command(mode, *args), capture_output=True,
                              text=True, timeout=12)

    def test_repeated_observations_are_ordered_and_spaced(self):
        result = self.run_cli("run", "--cycles", "2", "--interval", "0.12")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        self.assertEqual([row["sequence"] for row in rows], list(range(1, 7)))
        self.assertEqual([row["state"] for row in rows], ["OK", "DEGRADED", "OK"] * 2)
        times = [datetime.fromisoformat(row["observed_at"]) for row in rows]
        self.assertTrue(all((right-left).total_seconds() >= 0.10
                            for left, right in zip(times, times[1:])))
        self.assertEqual(json.loads(self.run_cli("history").stdout), rows)

    def test_invalid_options_do_not_create_history(self):
        for args in (("--cycles", "0"), ("--cycles", "11"),
                     ("--interval", "nan"), ("--interval", "inf"),
                     ("--interval", "-1"), ("--interval", "11")):
            with self.subTest(args=args):
                self.assertNotEqual(self.run_cli("run", *args).returncode, 0)
                self.assertFalse(self.file.exists())
        self.assertNotEqual(self.run_cli("history", "--cycles", "2").returncode, 0)
        self.assertFalse(self.file.exists())

    @unittest.skipUnless(os.name == "posix", "SIGINT subprocess test")
    def test_interrupt_preserves_completed_history_and_blocks_duplicate_run(self):
        with subprocess.Popen(
            self.command("run", "--cycles", "2", "--interval", "5"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as worker:
            try:
                deadline = monotonic() + 4
                while monotonic() < deadline:
                    if self.file.exists():
                        try:
                            with closing(sqlite3.connect(self.file)) as db:
                                if db.execute("SELECT count(*) FROM observations").fetchone()[0]:
                                    break
                        except sqlite3.OperationalError:
                            pass
                    sleep(0.03)
                else:
                    self.fail("first observation did not persist")
                duplicate = self.run_cli("run")
                self.assertNotEqual(duplicate.returncode, 0)
                worker.send_signal(signal.SIGINT)
                _, error = worker.communicate(timeout=4)
                self.assertEqual(worker.returncode, 130, error)
                rows = json.loads(self.run_cli("history").stdout)
                self.assertEqual([(r["sequence"], r["state"]) for r in rows], [(1, "OK")])
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate(timeout=4)
