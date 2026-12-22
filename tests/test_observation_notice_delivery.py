"""Delivery acknowledgement contract, using only in-memory test doubles."""
import unittest
from unittest.mock import Mock, call

from apps.api.notification import Notice, attempt_notice
from apps.api.observation import Assessment, State


TIMEOUT = Assessment(State.DEGRADED, "probe_timeout")
OK = Assessment(State.OK, "probe_succeeded")
UNKNOWN = Assessment(State.UNKNOWN, "no_report")


class NoticeDeliveryTests(unittest.TestCase):
    def test_unconfirmed_timeout_is_not_marked_and_can_be_retried(self):
        confirm = Mock(side_effect=[False, True])
        state = attempt_notice(TIMEOUT, timeout_notified=False, confirm_delivery=confirm)
        self.assertIs(state, False)
        state = attempt_notice(TIMEOUT, timeout_notified=state, confirm_delivery=confirm)
        self.assertIs(state, True)
        self.assertIs(attempt_notice(TIMEOUT, timeout_notified=state,
                                     confirm_delivery=confirm), True)
        self.assertEqual(confirm.call_args_list, [call(Notice.PROBE_TIMEOUT)] * 2)

    def test_unconfirmed_recovery_keeps_timeout_open_through_unknown(self):
        confirm = Mock(side_effect=[False, True])
        state = attempt_notice(OK, timeout_notified=True, confirm_delivery=confirm)
        self.assertIs(state, True)
        state = attempt_notice(UNKNOWN, timeout_notified=state, confirm_delivery=confirm)
        self.assertIs(state, True)
        state = attempt_notice(OK, timeout_notified=state, confirm_delivery=confirm)
        self.assertIs(state, False)
        self.assertIs(attempt_notice(OK, timeout_notified=state,
                                     confirm_delivery=confirm), False)
        self.assertEqual(confirm.call_args_list, [call(Notice.PROBE_RECOVERED)] * 2)

    def test_unconfirmed_timeout_does_not_trigger_unpaired_recovery(self):
        confirm = Mock(return_value=False)
        state = attempt_notice(TIMEOUT, timeout_notified=False, confirm_delivery=confirm)
        state = attempt_notice(OK, timeout_notified=state, confirm_delivery=confirm)
        self.assertIs(state, False)
        self.assertEqual(confirm.call_args_list, [call(Notice.PROBE_TIMEOUT)])

    def test_transport_exception_is_visible_to_the_caller(self):
        for assessment, prior in ((TIMEOUT, False), (OK, True)):
            with self.subTest(prior=prior):
                confirm = Mock(side_effect=TimeoutError("no acknowledgement"))
                with self.assertRaisesRegex(TimeoutError, "no acknowledgement"):
                    attempt_notice(assessment, timeout_notified=prior,
                                   confirm_delivery=confirm)
