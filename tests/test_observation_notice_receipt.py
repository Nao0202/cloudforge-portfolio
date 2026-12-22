"""F-08 experiment: once-only recording with a cooperative test receiver."""
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from apps.api.notification import Notice, attempt_notice
from apps.api.observation import Assessment, State


TIMEOUT = Assessment(State.DEGRADED, "probe_timeout")
OK = Assessment(State.OK, "probe_succeeded")


class ReceiptReceiver:
    """An isolated sink; recording the receipt is its only side effect."""

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS receipts "
                "(event_id TEXT PRIMARY KEY NOT NULL, notice TEXT NOT NULL)"
            )

    def accept(self, event_id, notice):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO receipts VALUES (?, ?) ON CONFLICT(event_id) DO NOTHING",
                (event_id, notice.value),
            )
            row = db.execute(
                "SELECT notice FROM receipts WHERE event_id = ?", (event_id,)
            ).fetchone()
            if row != (notice.value,):
                raise ValueError("event id reused for a different notice")
        return True

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT * FROM receipts ORDER BY rowid").fetchall()


class ReceiptRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "receipts.sqlite3"
        self.receiver = ReceiptReceiver(self.path)

    def test_lost_ack_after_recording_retries_once_across_receiver_reopen(self):
        event_id = "fixture-event-1"

        def lost_ack(notice):
            self.receiver.accept(event_id, notice)
            raise TimeoutError("reply lost after commit")

        with self.assertRaises(TimeoutError):
            attempt_notice(TIMEOUT, timeout_notified=False, confirm_delivery=lost_ack)
        reopened = ReceiptReceiver(self.path)
        expected = [(event_id, Notice.PROBE_TIMEOUT.value)]
        self.assertEqual(reopened.rows(), expected)

        state = attempt_notice(
            TIMEOUT, timeout_notified=False,
            confirm_delivery=lambda notice: reopened.accept(event_id, notice),
        )
        self.assertIs(state, True)
        self.assertEqual(reopened.rows(), expected)

    def test_loss_before_recording_and_distinct_later_timeout(self):
        def no_connection(notice):
            raise TimeoutError("receiver was not reached")

        with self.assertRaises(TimeoutError):
            attempt_notice(TIMEOUT, timeout_notified=False, confirm_delivery=no_connection)
        self.assertEqual(self.receiver.rows(), [])

        state = False
        for event_id, assessment, expected in (
            ("episode-1-timeout", TIMEOUT, Notice.PROBE_TIMEOUT),
            ("episode-1-recovery", OK, Notice.PROBE_RECOVERED),
            ("episode-2-timeout", TIMEOUT, Notice.PROBE_TIMEOUT),
        ):
            with self.subTest(event_id=event_id):
                state = attempt_notice(
                    assessment, timeout_notified=state,
                    confirm_delivery=lambda notice: self.receiver.accept(event_id, notice),
                )
                self.assertEqual(self.receiver.rows()[-1], (event_id, expected.value))
        self.assertEqual(len(self.receiver.rows()), 3)
        self.assertIs(state, True)

    def test_conflicting_notice_does_not_replace_receipt(self):
        self.receiver.accept("fixture-event", Notice.PROBE_TIMEOUT)
        with self.assertRaisesRegex(ValueError, "different notice"):
            self.receiver.accept("fixture-event", Notice.PROBE_RECOVERED)
        self.assertEqual(
            self.receiver.rows(), [("fixture-event", Notice.PROBE_TIMEOUT.value)]
        )
