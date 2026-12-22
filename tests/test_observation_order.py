"""Verify how one probe stream handles reports arriving out of order."""
from datetime import datetime, timedelta, timezone
import unittest

from apps.api.observation import Outcome, Report, State, assess, select_current_report


NOW = datetime(2026, 12, 17, 12, 56, tzinfo=timezone.utc)
LIMIT = timedelta(seconds=60)


def report(outcome, observed_ago, received_ago=0):
    return Report(outcome, NOW - timedelta(seconds=observed_ago),
                  NOW - timedelta(seconds=received_ago))


class ReportOrderingTests(unittest.TestCase):
    def select(self, current, incoming):
        return select_current_report(current, incoming, now=NOW, max_age=LIMIT)

    def test_late_success_cannot_overwrite_newer_timeout(self):
        timeout = report(Outcome.TIMEOUT, 4, 2)
        delayed_success = report(Outcome.SUCCESS, 15)
        self.assertIs(self.select(timeout, delayed_success), timeout)

    def test_genuinely_new_success_replaces_timeout(self):
        timeout = report(Outcome.TIMEOUT, 4, 2)
        success = report(Outcome.SUCCESS, 1)
        self.assertIs(self.select(timeout, success), success)

    def test_older_timeout_cannot_overwrite_newer_success(self):
        success = report(Outcome.SUCCESS, 3, 1)
        late_timeout = report(Outcome.TIMEOUT, 10)
        self.assertIs(self.select(success, late_timeout), success)

    def test_duplicate_does_not_refresh_report(self):
        current = report(Outcome.SUCCESS, 40, 30)
        duplicate = report(Outcome.SUCCESS, 40)
        self.assertIs(self.select(current, duplicate), current)
        expiry = NOW + timedelta(seconds=20)
        self.assertIs(assess(current, now=expiry, max_age=LIMIT).state, State.UNKNOWN)

    def test_equal_observation_time_prefers_timeout_in_both_orders(self):
        success = report(Outcome.SUCCESS, 5)
        timeout = report(Outcome.TIMEOUT, 5, 1)
        self.assertIs(self.select(success, timeout), timeout)
        self.assertIs(self.select(timeout, success), timeout)

    def test_future_and_stale_reports_do_not_replace_valid_current(self):
        current = report(Outcome.TIMEOUT, 3)
        for invalid in (report(Outcome.SUCCESS, -1), report(Outcome.SUCCESS, 60)):
            with self.subTest(report=invalid):
                self.assertIs(self.select(current, invalid), current)
                self.assertIsNone(self.select(None, invalid))

    def test_new_valid_report_can_replace_expired_current(self):
        expired = report(Outcome.TIMEOUT, 80)
        success = report(Outcome.SUCCESS, 1)
        self.assertIs(self.select(expired, success), success)
