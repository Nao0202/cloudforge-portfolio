"""Exercise fixed inventory, identity integrity, and old history compatibility."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import urlopen
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, read_full_snapshot, record
from apps.api.observation_dashboard import open_dashboard
from scripts.check_history_restore import copy_history, read_backup_snapshot, verify_restored


class RegistryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "history.sqlite3"

    def cli(self, command):
        return subprocess.run([sys.executable, "-B", "-m", "apps.api.synthetic_monitor",
                               command, str(self.path)], capture_output=True, text=True, timeout=8)

    def test_registration_validates_before_file_creation(self):
        for targets in ((), ("primary", "primary"), ("outside",), ("http://example.test",)):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                create_history(self.path, targets=targets)
            self.assertFalse(self.path.exists())
        create_history(self.path, targets=("primary", "reference"))
        now = datetime.now(timezone.utc)
        with self.assertRaises(sqlite3.IntegrityError):
            record(self.path, Report(Outcome.SUCCESS, now, now), target="outside")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE registry_services SET host_id='missing' WHERE id='primary'")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO registry_hosts VALUES ('fixture-local','synthetic','Duplicate')")

    def test_live_cli_and_http_same_registration_without_claiming_two_hosts(self):
        create_history(self.path, targets=("primary", "reference"))
        self.assertEqual(self.cli("status").returncode, 0)
        original = self.path.read_bytes()
        payload = json.loads(self.cli("status").stdout)
        self.assertEqual(payload["registry"]["hosts"], [
            {"host_id": "fixture-local", "environment": "synthetic", "display_name": "Local HTTP fixture"}])
        self.assertEqual(payload["registry"]["services"], [
            {"service_id": "primary", "host_id": "fixture-local", "display_name": "Primary HTTP route"},
            {"service_id": "reference", "host_id": "fixture-local", "display_name": "Reference HTTP route"}])
        self.assertEqual([row["state"] for row in payload["targets"]], ["UNKNOWN", "UNKNOWN"])
        with open_dashboard(self.path, 0) as server:
            runner = Thread(target=server.serve_forever, daemon=True)
            runner.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                with urlopen(base + "/status.json", timeout=3) as response:
                    self.assertEqual(json.load(response)["registry"], payload["registry"])
                with urlopen(base, timeout=3) as response:
                    page = response.read().decode()
                    self.assertIn("fixture-local / synthetic / Local HTTP fixture", page)
                    self.assertIn("reference / fixture-local / Reference HTTP route", page)
            finally:
                server.shutdown()
                runner.join()
        self.assertEqual(self.path.read_bytes(), original)

    def test_old_history_no_registry_and_no_write(self):
        # Simulate a v0 file created before the inventory existed.
        create_history(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE registry_services")
            db.execute("DROP TABLE registry_hosts")
            db.execute("PRAGMA user_version=0")
        original = self.path.read_bytes()
        self.assertIsNone(json.loads(self.cli("status").stdout)["registry"])
        self.assertEqual(self.path.read_bytes(), original)

    def test_corrupt_registry_fails_closed_in_cli_http_and_write(self):
        create_history(self.path)
        with open_dashboard(self.path, 0) as server:
            runner = Thread(target=server.serve_forever, daemon=True)
            runner.start()
            try:
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("DELETE FROM registry_services")
                original = self.path.read_bytes()
                result = self.cli("status")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                with self.assertRaises(HTTPError) as error:
                    urlopen(f"http://127.0.0.1:{server.server_port}/status.json", timeout=3)
                self.assertEqual(error.exception.code, 503)
                with error.exception as response:
                    self.assertEqual(json.load(response), {"error": "history_unavailable"})
                now = datetime.now(timezone.utc)
                with self.assertRaises(ValueError):
                    record(self.path, Report(Outcome.SUCCESS, now, now))
                self.assertEqual(self.path.read_bytes(), original)
            finally:
                server.shutdown()
                runner.join()

    def test_restore_rejects_missing_tables_and_wrong_labels(self):
        create_history(self.path)
        expected = read_backup_snapshot(self.path)
        for index, sql in enumerate((
            ("DROP TABLE registry_services", "DROP TABLE registry_hosts"),
            ("UPDATE registry_hosts SET environment='production'",),
            ("UPDATE registry_services SET display_name='Wrong service'",),
        )):
            dest = self.path.with_name(f"restore-{index}.sqlite3")
            copy_history(self.path, dest)
            verify_restored(dest, expected)
            with closing(sqlite3.connect(dest)) as db, db:
                for statement in sql:
                    db.execute(statement)
            with self.assertRaisesRegex(RuntimeError, "snapshot differs"):
                verify_restored(dest, expected)
