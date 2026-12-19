"""Synthetic unit checks: python -m unittest discover -s tests -p test_observation.py."""
from datetime import datetime, timedelta, timezone
import unittest

from apps.api.observation import Assessment, Outcome, Report, State, assess


NOW = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)
LIMIT = timedelta(seconds=60)
ONE = timedelta(seconds=1)


class ObservationTests(unittest.TestCase):
    def check(self, report, state, reason):
        self.assertEqual(assess(report, now=NOW, max_age=LIMIT), Assessment(state, reason))

    def test_fresh_success_with_different_timezone_is_ok(self):
        observed = (NOW - ONE).astimezone(timezone(timedelta(hours=9)))
        self.check(Report(Outcome.SUCCESS, observed, NOW), State.OK, "probe_succeeded")

    def test_fresh_timeout_is_degraded_not_definitive_outage(self):
        self.check(Report(Outcome.TIMEOUT, NOW - ONE, NOW), State.DEGRADED, "probe_timeout")

    def test_no_report_is_unknown(self):
        self.check(None, State.UNKNOWN, "no_report")

    def test_late_arrival_does_not_refresh_an_old_result(self):
        for outcome in Outcome:
            with self.subTest(outcome=outcome):
                self.check(Report(outcome, NOW - LIMIT, NOW), State.UNKNOWN, "stale_report")

    def test_just_inside_the_limit_is_fresh(self):
        self.check(Report(Outcome.SUCCESS, NOW - LIMIT + ONE, NOW), State.OK, "probe_succeeded")

    def test_future_or_reversed_timestamps_are_unknown(self):
        for observed, received in ((NOW, NOW + ONE), (NOW, NOW - ONE)):
            with self.subTest(observed=observed, received=received):
                self.check(Report(Outcome.SUCCESS, observed, received),
                           State.UNKNOWN, "invalid_timestamp_order")

    def test_naive_report_timestamp_is_unknown(self):
        self.check(Report(Outcome.SUCCESS, NOW.replace(tzinfo=None), NOW),
                   State.UNKNOWN, "invalid_timestamp")

    def test_wrong_outcome_does_not_become_ok(self):
        self.check(Report("typo", NOW, NOW), State.UNKNOWN, "unsupported_outcome")

    def test_invalid_limit_fails(self):
        with self.assertRaises(ValueError):
            assess(None, now=NOW, max_age=timedelta(0))


if __name__ == "__main__":
    unittest.main()
