"""Real HTTP transport for one fixed synthetic Agent; no remote device."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from apps.api.agent_heartbeat import FIXTURE, create_fixture, open_receiver, read_heartbeat, send


class AgentHeartbeatTests(unittest.TestCase):
    def test_authorization_sequence_freshness_and_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "agent.sqlite3"
            create_fixture(path)
            now = datetime(2026, 12, 22, tzinfo=timezone.utc)
            clock = [now]
            first_token = secrets.token_hex(32)
            self.assertEqual(read_heartbeat(path, now=now)["state"], "missing")

            def exercise(token, operations):
                with open_receiver(path, token, clock=lambda: clock[0]) as receiver:
                    thread = Thread(target=receiver.serve_forever, kwargs={"poll_interval": 0.05})
                    thread.start()
                    try:
                        for credential, report, expected in operations:
                            self.assertEqual(send(receiver.server_port, credential, report), expected)
                    finally:
                        receiver.shutdown()
                        thread.join()

            report = {"agent_id": FIXTURE, "sequence": 1, "observed_at": now.isoformat()}
            exercise(first_token, [
                ("wrong", report, 401),
                (first_token, {**report, "agent_id": "different"}, 400),
                (first_token, {**report, "sequence": True}, 400),
                (first_token, {**report, "extra": "unsupported"}, 400),
                (first_token, {**report, "observed_at": (now - timedelta(seconds=30)).isoformat()}, 422),
                (first_token, {**report, "observed_at": (now + timedelta(seconds=1)).isoformat()}, 422),
                (first_token, report, 204),
            ])
            initial = read_heartbeat(path, now=now)
            before = path.read_bytes()
            clock[0] += timedelta(seconds=5)
            second_token = secrets.token_hex(32)
            exercise(second_token, [
                (first_token, report, 401),
                (second_token, report, 409),
                (second_token, {**report, "sequence": 2}, 409),
            ])
            self.assertEqual(read_heartbeat(path, now=clock[0]), initial)
            self.assertEqual(path.read_bytes(), before)
            clock[0] += timedelta(seconds=25)
            self.assertEqual(read_heartbeat(path, now=clock[0])["state"], "stale")
            exercise(second_token, [
                (second_token, {**report, "sequence": 2, "observed_at": clock[0].isoformat()}, 204),
            ])
            self.assertEqual(read_heartbeat(path, now=clock[0])["sequence"], 2)
            self.assertEqual(read_heartbeat(path, now=clock[0])["state"], "fresh")
