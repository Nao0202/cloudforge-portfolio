"""Exercise a sustained local timeout and the persisted open incident."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation_dashboard import dashboard_html
from apps.api.observation_history import read_monitor_snapshot


class ObservationScenarioTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite3"

    def invoke(self, command, *options):
        return subprocess.run(
            [sys.executable, "-B", "-m", "apps.api.synthetic_monitor", command, str(self.path), *options],
            capture_output=True, text=True, timeout=15,
        )

    def checked_json(self, command, *options):
        result = self.invoke(command, *options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_persistent_timeout_leaves_one_open_incident_across_cycles(self):
        rows = self.checked_json("run", "--compare", "--scenario", "persistent-timeout",
                                 "--cycles", "2", "--interval", "0")
        self.assertEqual([row["state"] for row in rows if row["target"] == "primary"],
                         ["OK"] + ["DEGRADED"] * 5)
        self.assertEqual([row["state"] for row in rows if row["target"] == "reference"], ["OK"] * 6)
        events = self.checked_json("events")
        self.assertEqual([(event["target"], event["kind"]) for event in events],
                         [("primary", "probe_timeout")])
        window, = self.checked_json("incidents")
        self.assertIsNone(window["response_observed_at"])
        self.assertIsNone(window["observation_gap_seconds"])
        targets, saved, heartbeat = read_monitor_snapshot(self.path)
        now = datetime.fromisoformat(rows[-1]["received_at"]) + timedelta(seconds=30)
        page = dashboard_html(saved, targets=targets, heartbeat=heartbeat, now=now)
        self.assertIn('<h3>primary</h3><p class="state UNKNOWN">', page)
        self.assertIn("応答再確認なし", page)
        self.assertIn('data-heartbeat="stale"', page)
        self.assertNotIn('data-event="probe_recovered"', page)

    def test_read_only_commands_reject_scenario_option(self):
        result = self.invoke("status", "--scenario", "persistent-timeout")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--scenario apply only", result.stderr)
        self.assertFalse(self.path.exists())
