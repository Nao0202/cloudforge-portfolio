"""Verify actual loopback HTTP 503 responses independently of network timeout."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from apps.api.notification import Notice, plan_notice, attempt_notice
from apps.api.observation import Outcome, Report, assess, select_current_report
from apps.api.observation_history import create_history, record, read_history, incident_events, incident_windows
from apps.api.observation_status import current_status
from scripts.check_history_restore import copy_history, read_backup_snapshot, verify_restored
from scripts.check_synthetic_mvp import monitor, dashboard


class Http503Tests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "history.sqlite3"
        self.now = datetime.now(timezone.utc)

    def test_actual_503_and_200_recovery_uses_specific_event_and_receipt(self):
        rows = monitor(self.path, "run", "--compare", "--scenario", "http-503-recovery")
        self.assertEqual([(r["outcome"], r["state"], r["reason"]) for r in rows if r["target"] == "primary"], [
            ("success", "OK", "probe_succeeded"),
            ("http_503", "DEGRADED", "probe_http_503"),
            ("success", "OK", "probe_succeeded"),
        ])
        self.assertEqual([r["state"] for r in rows if r["target"] == "reference"], ["OK"] * 3)
        events = monitor(self.path, "events")
        self.assertEqual([e["kind"] for e in events], ["probe_http_503", "probe_recovered"])
        window, = monitor(self.path, "incidents")
        self.assertEqual(window["opening_kind"], "probe_http_503")
        self.assertIsNone(window["timeout_observed_at"])
        self.assertEqual(window["failure_observed_at"], rows[2]["observed_at"])
        self.assertIsNotNone(window["response_observed_at"])
        self.assertIn('data-event="probe_http_503"', dashboard(self.path))
        self.assertIn("HTTP 200応答を再確認", dashboard(self.path))
        first = monitor(self.path, "deliver-local")
        self.assertEqual([r["kind"] for r in first["newly_recorded"]], ["probe_http_503", "probe_recovered"])
        self.assertEqual(monitor(self.path, "deliver-local"), {"newly_recorded": [], "total_receipts": 2})

    def test_persistent_503_remains_open_and_restore_retains_reason(self):
        rows = monitor(self.path, "run", "--compare", "--scenario", "persistent-http-503")
        status = json.loads(dashboard(self.path, "/status.json"))
        self.assertEqual([(v["target"], v["state"], v["reason"]) for v in status["targets"]],
                         [("primary", "DEGRADED", "probe_http_503"), ("reference", "OK", "probe_succeeded")])
        self.assertEqual([r["kind"] for r in monitor(self.path, "deliver-local")["newly_recorded"]],
                         ["probe_http_503"])
        saved = read_backup_snapshot(self.path)
        restored = self.path.with_name("restored.sqlite3")
        copy_history(self.path, restored)
        verify_restored(restored, saved)
        self.assertEqual(monitor(restored, "deliver-local"), {"newly_recorded": [], "total_receipts": 1})
        window, = monitor(restored, "incidents")
        self.assertIsNone(window["response_observed_at"])
        later = datetime.fromisoformat(rows[-1]["received_at"]) + timedelta(seconds=30)
        view = current_status(read_history(restored), targets=["primary", "reference"], heartbeat=None, now=later)
        self.assertEqual(view["targets"][0]["state"], "UNKNOWN")
        self.assertEqual(monitor(restored, "incidents"), [window])

    def test_timeout_after_503_is_not_recovery_or_second_incident(self):
        create_history(self.path)
        for seconds, outcome in ((0, Outcome.HTTP_503), (1, Outcome.TIMEOUT),
                                 (1, Outcome.SUCCESS), (2, Outcome.HTTP_503)):
            at = self.now + timedelta(seconds=seconds)
            record(self.path, Report(outcome, at, at))
        events = incident_events(read_history(self.path))
        self.assertEqual([e["kind"] for e in events], ["probe_http_503"])
        self.assertIsNone(incident_windows(events)[0]["response_observed_at"])
        later = self.now + timedelta(seconds=3)
        record(self.path, Report(Outcome.SUCCESS, later, later))
        self.assertEqual([e["kind"] for e in incident_events(read_history(self.path))],
                         ["probe_http_503", "probe_recovered"])

    def test_simultaneous_success_cannot_override_503_and_notice_is_specific(self):
        good = Report(Outcome.SUCCESS, self.now, self.now)
        bad = Report(Outcome.HTTP_503, self.now, self.now)
        age = timedelta(seconds=30)
        for old, new in ((good, bad), (bad, good)):
            self.assertEqual(select_current_report(old, new, now=self.now, max_age=age), bad)
        result = assess(bad, now=self.now, max_age=age)
        self.assertIs(plan_notice(result, timeout_notified=False), Notice.PROBE_HTTP_503)
        self.assertTrue(attempt_notice(result, timeout_notified=False, confirm_delivery=lambda _: True))
        self.assertIsNone(plan_notice(result, timeout_notified=True))
        stale = assess(bad, now=self.now + age, max_age=age)
        self.assertIsNone(plan_notice(stale, timeout_notified=True))
