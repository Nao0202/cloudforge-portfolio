"""End-to-end checks for watching a stream while it is being written."""
from contextlib import contextmanager
from http.client import HTTPConnection
import os
from pathlib import Path
from queue import Queue
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest

from apps.api.observation_history import read_history


@unittest.skipUnless(os.name == "posix", "SIGINT subprocess test")
class ObservationWatchTests(unittest.TestCase):
    @contextmanager
    def start_monitor(self, path, interval):
        with subprocess.Popen(
            [sys.executable, "-m", "apps.api.synthetic_monitor", "watch", str(path),
             "--cycles", "1", "--interval", interval, "--port", "0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as process:
            try:
                lines = Queue()
                Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
                line = lines.get(timeout=8)
                match = re.fullmatch(r"CloudForge: http://127\.0\.0\.1:(\d+)/\n", line)
                self.assertIsNotNone(match, line)
                yield process, int(match[1])
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
                _, error = process.communicate(timeout=4)
                self.assertEqual(process.returncode, 0, error)

    def fetch(self, port):
        client = HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            client.request("GET", "/")
            with client.getresponse() as response:
                self.assertEqual(response.status, 200)
                return response.read().decode()
        finally:
            client.close()

    def test_dashboard_tracks_observations_before_and_after_completion(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            with self.start_monitor(path, "0.90") as (_, port):
                page = self.fetch(port)
                self.assertIn('http-equiv="refresh" content="2"', page)
                self.assertIn("観測中", page)
                self.assertNotIn("<td>DEGRADED</td>", page)
                deadline = monotonic() + 6
                while monotonic() < deadline:
                    page = self.fetch(port)
                    if "観測完了" in page:
                        break
                    sleep(0.08)
                self.assertIn("観測完了", page)
                self.assertEqual(re.findall(r"<td>(OK|DEGRADED)</td>", page),
                                 ["OK", "DEGRADED", "OK"])
            self.assertEqual(len(read_history(path)), 3)

    def test_dashboard_shutdown_cancels_wait_and_keeps_history(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            with self.start_monitor(path, "7") as (_, port):
                deadline = monotonic() + 3
                while monotonic() < deadline and "<td>OK</td>" not in self.fetch(port):
                    sleep(0.05)
                self.assertIn("<td>OK</td>", self.fetch(port))
            self.assertEqual([row["state"] for row in read_history(path)], ["OK"])
            with self.assertRaises(ConnectionRefusedError):
                self.fetch(port)
