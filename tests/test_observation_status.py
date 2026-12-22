"""Check current-state JSON against saved history and the real HTTP dashboard."""
from datetime import datetime, timedelta, timezone
from json import loads
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, read_history, record, record_heartbeat
from apps.api.observation_status import current_status
from scripts.check_synthetic_mvp import dashboard


class StatusTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "observations.sqlite3"
        create_history(self.database, targets=("primary", "reference"))

    def run_cli(self, command):
        return subprocess.run(
            [sys.executable, "-m", "apps.api.synthetic_monitor", command, str(self.database)],
            capture_output=True, text=True, timeout=8,
        )

    def test_current_state_and_history_have_different_purposes(self):
        now = datetime.now(timezone.utc)
        old = now - timedelta(minutes=1)
        record(self.database, Report(Outcome.SUCCESS, old, old))
        record(self.database, Report(Outcome.TIMEOUT, now, now), target="reference")
        record_heartbeat(self.database, now)
        original = self.database.read_bytes()
        result = self.run_cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        status = loads(result.stdout)
        self.assertEqual(status["collector"]["state"], "fresh")
        self.assertEqual(status["targets"], [
            {"target": "primary", "state": "UNKNOWN", "reason": "stale_report", "last_observed_at": old.isoformat()},
            {"target": "reference", "state": "DEGRADED", "reason": "probe_timeout", "last_observed_at": now.isoformat()},
        ])
        page = dashboard(self.database)
        self.assertIn('data-heartbeat="fresh"', page)
        self.assertIn('<h3>primary</h3><p class="state UNKNOWN">', page)
        self.assertIn('<h3>reference</h3><p class="state DEGRADED">', page)
        self.assertEqual([row["state"] for row in loads(self.run_cli("history").stdout)], ["OK", "DEGRADED"])
        self.assertEqual(self.database.read_bytes(), original)

    def test_missing_heartbeat_and_missing_target_are_reported_separately(self):
        status = loads(self.run_cli("status").stdout)
        self.assertEqual(status["collector"], {"state": "missing", "last_reported_at": None})
        self.assertEqual([item["reason"] for item in status["targets"]], ["no_report", "no_report"])

    def test_missing_database_is_an_error_and_does_not_create_file(self):
        self.database = self.database.with_name("does-not-exist.sqlite3")
        result = self.run_cli("status")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.database.exists())

    def test_delayed_success_cannot_mask_newer_timeout_in_cli_or_http(self):
        now = datetime.now(timezone.utc)
        timeout = now - timedelta(seconds=3)
        older = now - timedelta(seconds=6)
        record(self.database, Report(Outcome.TIMEOUT, timeout, timeout))
        record(self.database, Report(Outcome.SUCCESS, older, now))
        result = self.run_cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(loads(result.stdout)["targets"][0]["last_observed_at"], timeout.isoformat())
        self.assertEqual(loads(result.stdout)["targets"][0]["state"], "DEGRADED")
        self.assertIn('<h3>primary</h3><p class="state DEGRADED">', dashboard(self.database))
        history = loads(self.run_cli("history").stdout)
        self.assertEqual([row["state"] for row in history], ["DEGRADED", "OK"])
        record(self.database, Report(Outcome.SUCCESS, now, now))
        self.assertEqual(loads(self.run_cli("status").stdout)["targets"][0]["state"], "OK")

    def test_same_time_success_does_not_refresh_timeout_and_it_still_expires(self):
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        record(self.database, Report(Outcome.TIMEOUT, now, now))
        record(self.database, Report(Outcome.SUCCESS, now, now + timedelta(seconds=1)))

        def state(age):
            return current_status(read_history(self.database), targets=("primary",), heartbeat=None,
                                  now=now + timedelta(seconds=age))["targets"][0]

        self.assertEqual(state(29)["state"], "DEGRADED")
        self.assertEqual(state(30)["reason"], "stale_report")
        self.assertEqual(state(30)["last_observed_at"], now.isoformat())

    def test_heartbeat_expires_at_exact_boundary(self):
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        view = current_status([], targets=("primary",), heartbeat=now - timedelta(seconds=30), now=now)
        self.assertEqual(view["collector"]["state"], "stale")
