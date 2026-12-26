"""Exercise the same independent Agent state via the real local viewer and CLI."""
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from apps.api.agent_heartbeat import FIXTURE, agent_view, create_fixture, open_receiver, send
from apps.api.observation import Outcome, Report
from apps.api.observation_dashboard import open_dashboard
from apps.api.observation_history import create_history, record, record_heartbeat


class AgentViewTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.history = Path(directory.name) / "history.sqlite3"
        self.agent = Path(directory.name) / "agent.sqlite3"
        create_history(self.history)
        self.now = datetime.now(timezone.utc)
        record(self.history, Report(Outcome.TIMEOUT, self.now, self.now))
        record_heartbeat(self.history, self.now)
        self.viewer = open_dashboard(self.history, 0, agent_path=self.agent)
        self.addCleanup(self.viewer.server_close)
        worker = Thread(target=self.viewer.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.viewer.shutdown)

    def http(self, route):
        connection = HTTPConnection("127.0.0.1", self.viewer.server_port, timeout=3)
        try:
            connection.request("GET", route)
            with connection.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                return response.read().decode()
        finally:
            connection.close()

    def cli(self, *, configured=True):
        command = [sys.executable, "-B", "-m", "apps.api.synthetic_monitor", "status", str(self.history)]
        if configured:
            command += ["--agent-db", str(self.agent)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_state(self, state, sequence=None):
        history_bytes = self.history.read_bytes()
        agent_bytes = self.agent.read_bytes() if self.agent.exists() else None
        view = json.loads(self.http("/status.json"))
        self.assertEqual(view["agent"], self.cli()["agent"])
        self.assertEqual(view["agent"]["state"], state)
        self.assertEqual(view["agent"]["sequence"], sequence)
        self.assertEqual(view["agent"]["agent_id"], FIXTURE)
        self.assertEqual(view["collector"]["state"], "fresh")
        self.assertEqual(view["targets"][0]["state"], "DEGRADED")
        html = self.http("/")
        self.assertIn(f'data-agent-heartbeat="{state}"', html)
        self.assertIn('data-heartbeat="fresh"', html)
        self.assertIn('<p class="state DEGRADED">', html)
        self.assertNotIn(str(self.agent), html)
        self.assertNotIn(str(self.agent), json.dumps(view))
        self.assertEqual(self.history.read_bytes(), history_bytes)
        self.assertEqual(self.agent.read_bytes() if self.agent.exists() else None, agent_bytes)
        return view["agent"]

    def test_independent_receipts_and_refresh(self):
        self.assertEqual(self.cli(configured=False)["agent"]["state"], "not_configured")
        self.assert_state("unavailable")
        self.assertFalse(self.agent.exists())
        create_fixture(self.agent)
        self.assert_state("missing")
        clock = [self.now - timedelta(seconds=45)]
        token = secrets.token_hex(32)
        with open_receiver(self.agent, token, clock=lambda: clock[0]) as receiver:
            worker = Thread(target=receiver.serve_forever, kwargs={"poll_interval": 0.05})
            worker.start()
            try:
                old = {"agent_id": FIXTURE, "sequence": 1, "observed_at": clock[0].isoformat()}
                self.assertEqual(send(receiver.server_port, "wrong", old), 401)
                self.assert_state("missing")
                self.assertEqual(send(receiver.server_port, token, old), 204)
                previous = self.assert_state("stale", 1)
                clock[0] += timedelta(seconds=1)
                self.assertEqual(send(receiver.server_port, token, old), 409)
                self.assertEqual(self.assert_state("stale", 1), previous)
                clock[0] = datetime.now(timezone.utc)
                new = {**old, "sequence": 2, "observed_at": clock[0].isoformat()}
                self.assertEqual(send(receiver.server_port, token, new), 204)
                current = self.assert_state("fresh", 2)
                self.assertEqual(current["observed_at"], new["observed_at"])
                self.assertEqual(current["received_at"], clock[0].isoformat())
                self.assertEqual(send(receiver.server_port, token, old), 422)
                self.assertEqual(self.assert_state("fresh", 2), current)
            finally:
                receiver.shutdown()
                worker.join()

    def test_invalid_and_unreadable_receipt_do_not_affect_service_status(self):
        create_fixture(self.agent)
        with sqlite3.connect(self.agent) as db:
            db.execute("INSERT INTO heartbeat VALUES (1, 1, ?, ?)", ("malformed-private-value", self.now.isoformat()))
        agent = self.assert_state("invalid")
        self.assertNotIn("malformed-private-value", json.dumps(agent))
        self.agent.write_text("not sqlite")
        self.assert_state("unavailable")

    def test_demo_cli_creates_a_new_receipt_without_overwriting(self):
        command = [sys.executable, "-B", "-m", "apps.api.agent_heartbeat", "--demo-db", str(self.agent)]
        first = subprocess.run(command, capture_output=True, text=True, timeout=5)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assert_state("fresh", 1)
        before = self.agent.read_bytes()
        second = subprocess.run(command, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(second.returncode, 0)
        self.assertEqual(self.agent.read_bytes(), before)

    def test_observation_age_and_invalid_timestamp_order(self):
        create_fixture(self.agent)
        received = self.now + timedelta(seconds=1)
        with sqlite3.connect(self.agent) as db:
            db.execute("INSERT INTO heartbeat VALUES (1, 1, ?, ?)",
                       (self.now.isoformat(), received.isoformat()))
        self.assertEqual(agent_view(self.agent, now=self.now + timedelta(seconds=29))["state"], "fresh")
        self.assertEqual(agent_view(self.agent, now=self.now + timedelta(seconds=30))["state"], "stale")
        self.assertEqual(agent_view(self.agent, now=self.now)["state"], "invalid")
        with sqlite3.connect(self.agent) as db:
            db.execute("UPDATE heartbeat SET observed_at = ?", ((received + timedelta(seconds=1)).isoformat(),))
        self.assertEqual(agent_view(self.agent, now=self.now + timedelta(seconds=3))["state"], "invalid")
