"""F-05: fixed scheduler snapshots, no task discovery, execution or changes."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.job_observation import JOB_IDS, collect_job_round, job_status
from apps.api.observation_history import create_history, read_full_snapshot
from scripts.check_history_restore import copy_history, read_backup_snapshot, verify_restored
from scripts.check_synthetic_mvp import dashboard


class JobTests(unittest.TestCase):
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

    def report(self, result="success", next_seconds=60):
        return {"result": result,
                "last_run_at": None if result == "never_run" else (self.now - timedelta(minutes=5)).isoformat(),
                "next_run_at": None if next_seconds is None else (self.now + timedelta(seconds=next_seconds)).isoformat()}

    def test_cli_and_dashboard_keep_jobs_independent(self):
        self.cli("run", "--compare", "--process-fixture", "--job-fixture")
        before = self.path.read_bytes()
        rows = self.cli("job-history")
        self.assertEqual([r["job_id"] for r in rows], list(JOB_IDS))
        self.assertEqual([r["result"] for r in rows], ["success", "failure", "never_run", "unavailable"])
        self.assertTrue(all(set(r) == {"sequence", "job_id", "result", "observed_at", "last_run_at", "next_run_at"} for r in rows))
        cli = self.cli("status")
        http = json.loads(dashboard(self.path, "/status.json"))
        self.assertEqual(cli["jobs"], http["jobs"])
        self.assertEqual([r["state"] for r in cli["jobs"]], ["OK", "DEGRADED", "UNKNOWN", "UNKNOWN"])
        self.assertEqual([r["state"] for r in cli["targets"]], ["OK", "OK"])
        self.assertEqual([r["state"] for r in cli["processes"]], ["DOWN", "UNKNOWN"])
        self.assertEqual(cli["jobs"][1]["last_run_at"], rows[1]["last_run_at"])
        self.assertEqual(cli["jobs"][1]["next_run_at"], rows[1]["next_run_at"])
        page = dashboard(self.path)
        self.assertIn('data-job="fixture-failure"><h3>fixture-failure</h3><p class="state DEGRADED">', page)
        self.assertIn("次回予定（観測時点）", page)
        self.assertIn(rows[0]["next_run_at"], page)
        self.assertEqual(self.path.read_bytes(), before)

    def test_allowlist_and_minimum_fields(self):
        create_history(self.path, job_fixture=True)
        def forbidden():
            self.fail("unapproved probe called")
        def denied():
            raise PermissionError("private detail")
        collect_job_round(self.path, {"fixture-success": lambda: {**self.report(), "secret": "private-value"},
                                      "fixture-failure": denied, "unapproved": forbidden},
                          clock=lambda: self.now)
        rows = read_full_snapshot(self.path)[4]
        self.assertEqual([r["result"] for r in rows], ["invalid", "unavailable", "unavailable", "unavailable"])
        self.assertNotIn("private", json.dumps(rows))
        self.assertEqual([r["state"] for r in job_status(rows, now=self.now)], ["UNKNOWN"]*4)

    def test_schedule_due_is_not_failure_and_expiry_is_not_success(self):
        create_history(self.path, job_fixture=True)
        collect_job_round(self.path, {JOB_IDS[0]: lambda: self.report(next_seconds=10),
                                      JOB_IDS[1]: lambda: self.report("failure"),
                                      JOB_IDS[2]: lambda: self.report("never_run"),
                                      JOB_IDS[3]: lambda: self.report(next_seconds=None)}, clock=lambda: self.now)
        rows = read_full_snapshot(self.path)[4]
        early = job_status(rows, now=self.now+timedelta(seconds=9))
        self.assertEqual([r["reason"] for r in early],
                         ["last_run_succeeded", "last_run_failed", "never_run", "next_run_unknown"])
        due = job_status(rows, now=self.now+timedelta(seconds=10))
        self.assertEqual(due[0]["state"], "UNKNOWN")
        self.assertEqual(due[0]["reason"], "schedule_due_needs_observation")
        self.assertEqual(due[0]["last_result"], "success")
        stale = job_status(rows, now=self.now+timedelta(seconds=30))
        self.assertEqual([r["reason"] for r in stale], ["stale_report"]*4)

    def test_invalid_time_and_newer_unavailable(self):
        create_history(self.path, job_fixture=True)
        self.assertEqual([r["reason"] for r in job_status(read_full_snapshot(self.path)[4], now=self.now)], ["no_report"]*4)
        collect_job_round(self.path, {JOB_IDS[0]: lambda: self.report(),
                                      JOB_IDS[1]: lambda: {**self.report(), "last_run_at": (self.now+timedelta(seconds=1)).isoformat()},
                                      JOB_IDS[2]: lambda: {**self.report("never_run"), "last_run_at": self.now.isoformat()},
                                      JOB_IDS[3]: lambda: {**self.report(), "next_run_at": "2026-12-23T00:00:01"}},
                          clock=lambda: self.now)
        rows = read_full_snapshot(self.path)[4]
        self.assertEqual([r["result"] for r in rows], ["success", "invalid", "invalid", "invalid"])
        self.assertEqual(job_status(rows, now=self.now)[0]["state"], "OK")
        collect_job_round(self.path, {}, clock=lambda: self.now+timedelta(seconds=1))
        self.assertEqual(job_status(read_full_snapshot(self.path)[4], now=self.now+timedelta(seconds=1))[0]["reason"],
                         "job_unavailable")

    def test_old_history_unchanged_and_restore_comparison(self):
        create_history(self.path)
        before = self.path.read_bytes()
        self.assertEqual(self.cli("job-history"), [])
        self.assertEqual(self.cli("status")["jobs"], [])
        self.assertEqual(before, self.path.read_bytes())
        new = self.path.with_name("new.sqlite3")
        create_history(new, job_fixture=True)
        collect_job_round(new, {JOB_IDS[0]: lambda: self.report()}, clock=lambda: self.now)
        expected = read_backup_snapshot(new)
        restored = self.path.with_name("restored.sqlite3")
        copy_history(new, restored)
        verify_restored(restored, expected)
        with sqlite3.connect(restored) as db:
            db.execute("UPDATE job_observations SET next_run_at = NULL WHERE job_id = ?", (JOB_IDS[0],))
        with self.assertRaises(RuntimeError):
            verify_restored(restored, expected)
