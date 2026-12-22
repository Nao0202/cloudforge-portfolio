"""Exercise the runnable dashboard and current-vs-history distinction."""
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.client import HTTPConnection
import json
from pathlib import Path
import queue
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from apps.api.observation_dashboard import dashboard_html


class TableStates(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_cell = False
        self.states = []

    def handle_starttag(self, tag, attrs):
        if tag == "td":
            self.in_cell = True

    def handle_endtag(self, tag):
        if tag == "td":
            self.in_cell = False

    def handle_data(self, data):
        if self.in_cell and data in {"OK", "DEGRADED", "UNKNOWN"}:
            self.states.append(data)


class DashboardTests(unittest.TestCase):
    def test_stale_success_is_unknown_but_history_stays_ok(self):
        now = datetime(2026, 12, 19, tzinfo=timezone.utc)
        old = (now - timedelta(seconds=30)).isoformat()
        page = dashboard_html([{
            "sequence": 1, "outcome": "success", "state": "OK",
            "reason": "probe_succeeded", "observed_at": old, "received_at": old,
        }], now=now)
        table = TableStates()
        table.feed(page)
        self.assertEqual(table.states, ["OK"])
        self.assertIn('class="state UNKNOWN"', page)

    def test_demo_and_reopened_history_over_http(self):
        with TemporaryDirectory() as directory:
            history = Path(directory) / "observations.sqlite3"
            for mode in ("demo", "serve"):
                with self.subTest(mode=mode):
                    self.check_server(mode, history)

    def check_server(self, mode, history):
        with subprocess.Popen(
            [sys.executable, "-m", "apps.api.synthetic_monitor", mode,
             str(history), "--port", "0"], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
        ) as server:
            try:
                output = queue.Queue()
                Thread(target=lambda: output.put(server.stdout.readline()), daemon=True).start()
                line = output.get(timeout=10)
                match = re.fullmatch(r"CloudForge: http://127\.0\.0\.1:(\d+)/\n", line)
                self.assertIsNotNone(match, line)
                connection = HTTPConnection("127.0.0.1", int(match[1]), timeout=3)
                try:
                    connection.request("GET", "/")
                    with connection.getresponse() as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.getheader("Cache-Control"), "no-store")
                        table = TableStates()
                        page = response.read().decode("utf-8")
                        self.assertIn('data-heartbeat="fresh"', page)
                        table.feed(page)
                        self.assertEqual(table.states, ["OK", "DEGRADED", "OK"])
                    original = history.read_bytes()
                    connection.request("GET", "/status.json")
                    with connection.getresponse() as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.getheader("Content-Type"), "application/json; charset=utf-8")
                        self.assertEqual(response.getheader("Cache-Control"), "no-store")
                        http_status = json.load(response)
                    cli = subprocess.run(
                        [sys.executable, "-m", "apps.api.synthetic_monitor", "status", str(history)],
                        check=True, capture_output=True, text=True, timeout=5,
                    )
                    cli_status = json.loads(cli.stdout)
                    del http_status["evaluated_at"], cli_status["evaluated_at"]
                    self.assertEqual(http_status, cli_status)
                    self.assertEqual(http_status["targets"][0]["state"], "OK")
                    self.assertEqual(http_status["collector"]["state"], "fresh")
                    self.assertEqual(history.read_bytes(), original)
                    connection.request("GET", "/status.json", headers={"Host": "example.invalid"})
                    with connection.getresponse() as response:
                        self.assertEqual(response.status, 404)
                        response.read()
                    connection.request("POST", "/status.json")
                    with connection.getresponse() as response:
                        self.assertEqual(response.status, 501)
                finally:
                    connection.close()
            finally:
                server.terminate()
                server.wait(timeout=5)
