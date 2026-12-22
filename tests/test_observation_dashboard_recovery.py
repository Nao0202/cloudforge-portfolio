"""Exercise an unavailable and restored history through one running viewer."""
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_dashboard import open_dashboard
from apps.api.observation_history import create_history, record, record_heartbeat
from scripts.check_history_restore import copy_history


class DashboardRecoveryTests(unittest.TestCase):
    def test_existing_viewer_reports_unavailable_then_reads_restored_history(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            history = root / "history.sqlite3"
            backup = root / "backup.sqlite3"
            create_history(history)
            old = datetime.now(timezone.utc) - timedelta(minutes=2)
            record(history, Report(Outcome.TIMEOUT, old, old))
            record_heartbeat(history, old)
            copy_history(history, backup)
            with open_dashboard(history, 0) as server:
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
                thread.start()

                def request(path):
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    try:
                        connection.request("GET", path)
                        with connection.getresponse() as response:
                            return response.status, dict(response.getheaders()), response.read()
                    finally:
                        connection.close()

                try:
                    initial = request("/status.json")
                    self.assertEqual(initial[0], 200)
                    self.assertEqual(json.loads(initial[2])["targets"][0]["state"], "UNKNOWN")
                    history.rename(root / "offline.sqlite3")
                    for corrupt in (False, True):
                        if corrupt:
                            history.write_bytes(b"not a SQLite database")
                        status, headers, body = request("/status.json")
                        self.assertEqual(status, 503)
                        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
                        self.assertEqual(headers["Cache-Control"], "no-store")
                        self.assertEqual(json.loads(body), {"error": "history_unavailable"})
                        page = request("/")
                        self.assertEqual(page[0], 503)
                        self.assertEqual(page[1]["Cache-Control"], "no-store")
                        self.assertNotIn(str(history).encode(), page[2])
                        if corrupt:
                            self.assertEqual(history.read_bytes(), b"not a SQLite database")
                            history.unlink()
                        else:
                            self.assertFalse(history.exists())
                    copy_history(backup, history)
                    restored = request("/status.json")
                    self.assertEqual(restored[0], 200)
                    before, after = json.loads(initial[2]), json.loads(restored[2])
                    self.assertEqual(before["targets"], after["targets"])
                    self.assertEqual(before["collector"], after["collector"])
                    page = request("/")
                    self.assertEqual(page[0], 200)
                    self.assertIn("応答再確認なし".encode(), page[2])
                    self.assertNotIn(b'data-event="probe_recovered"', page[2])
                finally:
                    server.shutdown()
                    thread.join(timeout=3)
