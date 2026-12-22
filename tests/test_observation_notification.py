from datetime import datetime, timedelta, timezone
import unittest

from apps.api.notification import Notice, plan_notice
from apps.api.observation import Outcome, Report, assess


class NotificationTests(unittest.TestCase):
    def test_all_assessment_and_delivery_state_combinations(self):
        now = datetime(2026, 12, 17, tzinfo=timezone.utc)
        cases = [
            (None, False, None),
            (None, True, None),
            (Outcome.SUCCESS, False, None),
            (Outcome.SUCCESS, True, Notice.PROBE_RECOVERED),
            (Outcome.TIMEOUT, False, Notice.PROBE_TIMEOUT),
            (Outcome.TIMEOUT, True, None),
        ]
        for outcome, notified, expected in cases:
            with self.subTest(outcome=outcome, notified=notified):
                report = None if outcome is None else Report(outcome, now, now)
                state = assess(report, now=now, max_age=timedelta(seconds=5))
                self.assertIs(plan_notice(state, timeout_notified=notified), expected)

    def test_timeout_then_stale_then_fresh_success(self):
        t = datetime(2026, 12, 17, tzinfo=timezone.utc)
        age = timedelta(seconds=5)
        timeout = Report(Outcome.TIMEOUT, t, t)
        assess_at = lambda report, now: assess(report, now=now, max_age=age)
        first = assess_at(timeout, t)
        self.assertIs(plan_notice(first, timeout_notified=False), Notice.PROBE_TIMEOUT)
        # No acknowledgement: still eligible to dispatch on the next evaluation.
        self.assertIs(plan_notice(first, timeout_notified=False), Notice.PROBE_TIMEOUT)
        self.assertIsNone(plan_notice(first, timeout_notified=True))
        later = t + age
        stale = assess_at(timeout, later)
        self.assertIsNone(plan_notice(stale, timeout_notified=True))
        late_success = Report(Outcome.SUCCESS, t, later)
        self.assertIsNone(plan_notice(assess_at(late_success, later), timeout_notified=True))
        fresh = assess_at(Report(Outcome.SUCCESS, later, later), later)
        self.assertIs(plan_notice(fresh, timeout_notified=True), Notice.PROBE_RECOVERED)
        self.assertIsNone(plan_notice(fresh, timeout_notified=False))
