"""Integration contract for selecting a report before planning a notification.

This checks the serial, single-stream policy, not dispatch or storage. Each
tick ages the retained report even without a new arrival. A timeout is not a
global outage, and a delayed older success must not close a noticed timeout.
"""
from datetime import datetime, timedelta, timezone
import unittest

from apps.api.notification import Notice, plan_notice
from apps.api.observation import Outcome, Report, State, assess, select_current_report


ZERO = datetime(2026, 12, 18, tzinfo=timezone.utc)
MAX_AGE = timedelta(seconds=10)


def at(seconds):
    return ZERO + timedelta(seconds=seconds)


def report(outcome, observed, received):
    return Report(outcome, at(observed), at(received))


class NotificationFlowTests(unittest.TestCase):
    def test_older_success_cannot_clear_timeout_then_new_success_can(self):
        timeout = report(Outcome.TIMEOUT, 5, 5)
        current = select_current_report(None, timeout, now=at(5), max_age=MAX_AGE)
        self.assertIs(plan_notice(assess(current, now=at(5), max_age=MAX_AGE),
                                  timeout_notified=False), Notice.PROBE_TIMEOUT)

        # Deliver the timeout notice before feeding an older, still-fresh success.
        older = report(Outcome.SUCCESS, 4, 7)
        current = select_current_report(current, older, now=at(7), max_age=MAX_AGE)
        self.assertIs(current, timeout)
        self.assertIs(assess(current, now=at(7), max_age=MAX_AGE).state, State.DEGRADED)
        self.assertIsNone(plan_notice(assess(current, now=at(7), max_age=MAX_AGE),
                                      timeout_notified=True))

        # No arrival: the retained timeout expires and becomes unknown, not healthy.
        expired = assess(current, now=at(15), max_age=MAX_AGE)
        self.assertIs(expired.state, State.UNKNOWN)
        self.assertIsNone(plan_notice(expired, timeout_notified=True))

        fresh = report(Outcome.SUCCESS, 16, 16)
        current = select_current_report(current, fresh, now=at(16), max_age=MAX_AGE)
        self.assertIs(current, fresh)
        healthy = assess(current, now=at(16), max_age=MAX_AGE)
        self.assertIs(plan_notice(healthy, timeout_notified=True), Notice.PROBE_RECOVERED)
        # Once the recovery is delivered, the same observation is silent.
        self.assertIsNone(plan_notice(healthy, timeout_notified=False))

    def test_older_timeout_cannot_reopen_recovered_stream(self):
        current = report(Outcome.SUCCESS, 6, 6)
        older = report(Outcome.TIMEOUT, 5, 8)
        selected = select_current_report(current, older, now=at(8), max_age=MAX_AGE)
        self.assertIs(selected, current)
        self.assertIsNone(plan_notice(assess(selected, now=at(8), max_age=MAX_AGE),
                                      timeout_notified=False))

    def test_equal_timestamp_conflict_never_announces_recovery(self):
        timeout = report(Outcome.TIMEOUT, 5, 5)
        success = report(Outcome.SUCCESS, 5, 6)
        for first, second in ((timeout, success), (success, timeout)):
            with self.subTest(first=first.outcome):
                current = select_current_report(first, second, now=at(6), max_age=MAX_AGE)
                self.assertIs(current, timeout)
                state = assess(current, now=at(6), max_age=MAX_AGE)
                self.assertIsNone(plan_notice(state, timeout_notified=True))
