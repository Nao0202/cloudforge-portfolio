"""Registration integrity must apply to event export and receipt writes too."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, record
from apps.api.observation_receipts import deliver_local
from scripts.check_history_restore import copy_history, read_backup_snapshot, verify_restored


class RegistryIntegrityTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "history.sqlite3"
        create_history(self.path, targets=("primary", "reference"))
        self.now = datetime.now(timezone.utc)
        record(self.path, Report(Outcome.TIMEOUT, self.now, self.now))

    def cli(self, command):
        return subprocess.run([sys.executable, "-B", "-m", "apps.api.synthetic_monitor",
                               command, str(self.path)], capture_output=True, text=True, timeout=8)

    def assert_blocked(self):
        original = self.path.read_bytes()
        for command in ("history", "events", "incidents", "status", "deliver-local"):
            with self.subTest(command=command):
                result = self.cli(command)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
        with self.assertRaises(ValueError):
            record(self.path, Report(Outcome.SUCCESS, self.now, self.now))
        self.assertEqual(self.path.read_bytes(), original)

    def test_missing_registry_blocks_history_events_and_first_receipt(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM registry_services WHERE id='primary'")
        self.assert_blocked()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='local_notice_receipts'").fetchone())

    def test_orphan_observation_does_not_create_false_event_or_receipt(self):
        # Tamper using an isolated database connection with foreign keys off.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE observations SET target='unknown-fixture'")
        self.assert_blocked()

    def test_conflict_with_existing_receipts_leaves_them_unchanged(self):
        self.assertEqual(deliver_local(self.path)["total_receipts"], 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE registry_hosts SET environment='wrong'")
        self.assert_blocked()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM local_notice_receipts").fetchone()[0], 1)

    def test_restore_rejects_orphan_observation(self):
        expected = read_backup_snapshot(self.path)
        destination = self.path.with_name("restored.sqlite3")
        copy_history(self.path, destination)
        with closing(sqlite3.connect(destination)) as db, db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE observations SET target='unknown-fixture'")
        with self.assertRaisesRegex(RuntimeError, "snapshot differs"):
            verify_restored(destination, expected)

    def test_legacy_history_remains_readable_and_receipt_compatible(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE registry_services")
            db.execute("DROP TABLE registry_hosts")
            db.execute("PRAGMA user_version=0")
        original = self.path.read_bytes()
        result = self.cli("events")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0]["kind"], "probe_timeout")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(deliver_local(self.path)["total_receipts"], 1)
        self.assertEqual(deliver_local(self.path)["newly_recorded"], [])
