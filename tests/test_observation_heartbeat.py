"""Separate local collector evidence from the HTTP service's state."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_dashboard import dashboard_html
from apps.api.observation_history import (
    create_history, read_monitor_snapshot, record, record_heartbeat,
)
from apps.api.synthetic_monitor import run_observations


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite3"
        self.now = datetime(2026, 12, 20, tzinfo=timezone.utc)

    def render(self, now):
        targets, rows, pulse = read_monitor_snapshot(self.path)
        return dashboard_html(rows, targets=targets, heartbeat=pulse, now=now)

    def test_missing_fresh_stale_and_resumed_report_without_service_probe(self):
        create_history(self.path)
        self.assertIn('data-heartbeat="missing"', self.render(self.now))
        record_heartbeat(self.path, self.now)
        later = self.now + timedelta(seconds=30)
        page = self.render(later - timedelta(microseconds=1))
        self.assertIn('data-heartbeat="fresh"', page)
        self.assertIn('class="state UNKNOWN"', page)
        self.assertIn('data-heartbeat="stale"', self.render(later))
        record_heartbeat(self.path, later)
        record_heartbeat(self.path, self.now)
        resumed = self.render(later)
        self.assertIn('data-heartbeat="fresh"', resumed)
        self.assertIn('class="state UNKNOWN"', resumed)
        self.assertIn('data-heartbeat="invalid"', self.render(self.now))

    def test_service_timeout_and_collector_fresh_are_independent(self):
        create_history(self.path)
        record_heartbeat(self.path, self.now)
        record(self.path, Report(Outcome.TIMEOUT, self.now, self.now))
        page = self.render(self.now)
        self.assertIn('data-heartbeat="fresh"', page)
        self.assertIn('class="state DEGRADED"', page)

    def test_real_rounds_persist_collector_receipt_separately(self):
        run_observations(self.path, compare=True)
        _, rows, pulse = read_monitor_snapshot(self.path)
        primary = [row for row in rows if row["target"] == "primary"]
        self.assertEqual([row["state"] for row in primary], ["OK", "DEGRADED", "OK"])
        self.assertLess(datetime.fromisoformat(primary[1]["received_at"]), pulse)
        self.assertLessEqual(pulse, datetime.fromisoformat(primary[2]["received_at"]))
