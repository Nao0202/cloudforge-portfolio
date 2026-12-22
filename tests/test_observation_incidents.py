"""Check the local incident timeline through persisted data and real HTTP."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.request import urlopen

from apps.api.observation import Outcome, Report
from apps.api.observation_dashboard import dashboard_html, open_dashboard
from apps.api.observation_history import create_history, incident_events, read_history, record


class IncidentTimelineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite3"

    def cli(self, command, *args):
        result = subprocess.run(
            [sys.executable, "-m", "apps.api.synthetic_monitor", command, str(self.path), *args],
            capture_output=True, text=True, timeout=12, check=True,
        )
        return json.loads(result.stdout)

    def test_separate_cli_process_and_live_http_show_same_events(self):
        self.cli("run", "--compare", "--cycles", "2", "--interval", "0")
        original = self.path.read_bytes()
        events = self.cli("events")
        self.assertEqual([(e["target"], e["kind"]) for e in events],
                         [("primary", "probe_timeout"), ("primary", "probe_recovered")] * 2)
        self.assertEqual(events, self.cli("events"))
        windows = self.cli("incidents")
        self.assertEqual([w["incident_id"] for w in windows], [events[0]["event_id"], events[2]["event_id"]])
        for window in windows:
            self.assertGreater(window["observation_gap_seconds"], 0)
        with open_dashboard(self.path, 0) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    page = response.read().decode("utf-8")
                self.assertIn("観測時刻の差", page)
                self.assertNotIn("応答再確認なし", page)
                self.assertEqual(page.count('data-event="probe_timeout"'), 2)
                self.assertEqual(page.count('data-event="probe_recovered"'), 2)
                for event in events:
                    self.assertIn(f'#{event["event_id"]} primary /', page)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(self.path.read_bytes(), original)

    def test_duplicate_stale_old_and_simultaneous_success_do_not_close_incident(self):
        create_history(self.path, targets=("primary", "reference"))
        start = datetime(2026, 12, 19, tzinfo=timezone.utc)

        def add(outcome, observed, received=None, target="primary"):
            record(self.path, Report(
                outcome, start + timedelta(seconds=observed),
                start + timedelta(seconds=observed if received is None else received),
            ), target=target)

        add(Outcome.TIMEOUT, 10)
        add(Outcome.TIMEOUT, 11)
        add(Outcome.SUCCESS, 12, 42)
        add(Outcome.SUCCESS, 8, 13)
        add(Outcome.SUCCESS, 11, 14)
        add(Outcome.SUCCESS, 15, target="reference")
        self.assertEqual([e["event_id"] for e in incident_events(read_history(self.path))], [1])
        add(Outcome.SUCCESS, 16)
        add(Outcome.SUCCESS, 17)
        self.assertEqual([(e["event_id"], e["kind"]) for e in self.cli("events")],
                         [(1, "probe_timeout"), (7, "probe_recovered")])

    def test_unconfirmed_response_remains_open_even_when_current_is_unknown(self):
        create_history(self.path, targets=("primary", "reference"))
        start = datetime(2026, 12, 19, tzinfo=timezone.utc)
        record(self.path, Report(Outcome.TIMEOUT, start, start))
        later = start + timedelta(seconds=30)
        record(self.path, Report(Outcome.SUCCESS, later, later), target="reference")
        window, = self.cli("incidents")
        self.assertEqual((window["target"], window["incident_id"]), ("primary", 1))
        self.assertIsNone(window["response_observed_at"])
        self.assertIsNone(window["observation_gap_seconds"])
        page = dashboard_html(read_history(self.path), now=later, targets=("primary", "reference"))
        self.assertIn('class="state UNKNOWN">UNKNOWN', page)
        self.assertIn("応答再確認なし", page)
        recovered = start + timedelta(seconds=35)
        record(self.path, Report(Outcome.SUCCESS, recovered, recovered))
        window, = self.cli("incidents")
        self.assertEqual(window["observation_gap_seconds"], 35.0)
        self.assertEqual(window["response_observed_at"], recovered.isoformat())
