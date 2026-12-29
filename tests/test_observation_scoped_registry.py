"""Independent P2 acceptance tests; only disposable synthetic SQLite."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, record, record_heartbeat, read_full_snapshot, read_scoped_snapshot
from apps.api.observation_receipts import deliver_local
from scripts.check_history_restore import copy_history, read_backup_snapshot, verify_restored


class ScopedAcceptance(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory(prefix="cloudforge-p2-independent-")
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.now = datetime.now(timezone.utc)
        self.db = self.root / "scoped.sqlite3"

    def cli(self, db, command, *options):
        return subprocess.run(
            [sys.executable, "-B", "-m", "apps.api.synthetic_monitor",
             command, str(db), *options], capture_output=True, text=True, timeout=15)

    def report(self, outcome, age=0):
        at = self.now - timedelta(seconds=age)
        return Report(outcome, at, at)

    def create(self, db=None):
        db = self.db if db is None else db
        create_history(db, targets=("primary", "reference"), scoped=True)
        return db

    def get(self, project, db=None):
        db = self.db if db is None else db
        proc = self.cli(db, "scope-status", "--project", project, "--environment", "dev")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["scope"], {"project_id": project, "environment_id": "dev"})
        self.assertEqual(data["registry"]["version"], 2)
        self.assertEqual(len(data["registry"]["scopes"]), 1)
        self.assertFalse(set(data).intersection({"collector", "agent", "processes", "jobs", "resources"}))
        local = "primary" if project == "project-a" else "reference"
        other = "reference" if local == "primary" else "primary"
        for key in ("targets", "history", "events", "incidents"):
            self.assertTrue(all(row["target"] == local for row in data[key]), data)
        self.assertNotIn(other, proc.stdout)
        return data

    def assert_bad_scope(self, db, project, environment="dev"):
        before = db.read_bytes()
        proc = self.cli(db, "scope-status", "--project", project, "--environment", environment)
        self.assertNotEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        with self.assertRaises(ValueError):
            read_scoped_snapshot(db, project, environment)
        self.assertEqual(db.read_bytes(), before)

    def assert_corrupt_blocked(self, db):
        before = db.read_bytes()
        for command, options in (
            ("scope-status", ("--project", "project-a", "--environment", "dev")),
            ("history", ()), ("status", ()), ("events", ()),
            ("incidents", ()), ("deliver-local", ()),
        ):
            with self.subTest(command=command):
                proc = self.cli(db, command, *options)
                self.assertNotEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, "")
        with self.assertRaises((ValueError, sqlite3.Error)):
            record(db, self.report(Outcome.SUCCESS))
        with self.assertRaises((ValueError, sqlite3.Error)):
            read_backup_snapshot(db)
        self.assertEqual(db.read_bytes(), before)

    def test_scoped_synthetic_cli_entry(self):
        proc = self.cli(self.db, "run-scoped")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        before = self.db.read_bytes()
        a, b = self.get("project-a"), self.get("project-b")
        self.assertTrue(a["history"] and b["history"])
        self.assertEqual(self.db.read_bytes(), before)

    def test_interleaved_failures_recovery_and_read_only(self):
        self.create()
        record_heartbeat(self.db, self.now)
        record(self.db, self.report(Outcome.TIMEOUT, 5), target="primary")
        record(self.db, self.report(Outcome.HTTP_503, 5), target="reference")
        record(self.db, self.report(Outcome.SUCCESS, 2), target="primary")
        before = self.db.read_bytes()
        a, b = self.get("project-a"), self.get("project-b")
        self.assertEqual(a["targets"][0]["state"], "OK")
        self.assertEqual(b["targets"][0]["state"], "DEGRADED")
        self.assertEqual([e["kind"] for e in a["events"]], ["probe_timeout", "probe_recovered"])
        self.assertEqual([e["kind"] for e in b["events"]], ["probe_http_503"])
        self.assertIsNotNone(a["incidents"][0]["response_observed_at"])
        self.assertIsNone(b["incidents"][0]["response_observed_at"])
        self.assertEqual(self.db.read_bytes(), before)

    def test_missing_and_unknown_scope(self):
        self.create()
        a, b = self.get("project-a"), self.get("project-b")
        self.assertEqual(a["targets"][0]["state"], "UNKNOWN")
        self.assertEqual(b["targets"][0]["state"], "UNKNOWN")
        self.assertFalse(a["history"] or b["history"] or a["incidents"] or b["incidents"])
        record(self.db, self.report(Outcome.SUCCESS), target="primary")
        b = self.get("project-b")
        self.assertEqual(b["targets"][0]["state"], "UNKNOWN")
        self.assert_bad_scope(self.db, "project-aa")
        self.assert_bad_scope(self.db, "project-a", "prod")

    def test_new_creation_requires_exact_scoped_target_set_and_no_overwrite(self):
        invalid = self.root / "invalid.sqlite3"
        with self.assertRaises(ValueError):
            create_history(invalid, targets=("primary",), scoped=True)
        self.assertFalse(invalid.exists())
        with self.assertRaises(ValueError):
            create_history(invalid, targets=("primary", "primary"), scoped=True)
        self.assertFalse(invalid.exists())
        self.create()
        original = self.db.read_bytes()
        with self.assertRaises(FileExistsError):
            self.create()
        self.assertEqual(self.db.read_bytes(), original)
        with self.assertRaises((ValueError, sqlite3.IntegrityError)):
            record(self.db, self.report(Outcome.SUCCESS), target="unknown")
        self.assertEqual(self.db.read_bytes(), original)

    def test_v0_v1_compatibility_without_relabel(self):
        v1 = self.root / "v1.sqlite3"
        create_history(v1, targets=("primary", "reference"))
        record(v1, self.report(Outcome.TIMEOUT))
        self.assertEqual(self.cli(v1, "history").returncode, 0)
        self.assert_bad_scope(v1, "project-a")
        with closing(sqlite3.connect(v1)) as db, db:
            db.execute("DROP TABLE registry_services")
            db.execute("DROP TABLE registry_hosts")
            db.execute("PRAGMA user_version=0")
        self.assertEqual(self.cli(v1, "events").returncode, 0)
        self.assert_bad_scope(v1, "project-a")

    def test_corrupt_scoped_db_blocks_export_record_and_receipts(self):
        for name, statement in (
            ("downgrade0", "PRAGMA user_version=0"),
            ("downgrade1", "PRAGMA user_version=1"),
            ("unknown3", "PRAGMA user_version=3"),
            ("missing-scope", "DROP TABLE registry_scopes"),
            ("missing-row", "DELETE FROM registry_scopes"),
            ("orphan", "UPDATE observations SET target='unknown'"),
            ("host", "UPDATE registry_hosts SET environment='unknown'"),
        ):
            with self.subTest(case=name):
                db = self.create(self.root / (name + ".sqlite3"))
                record(db, self.report(Outcome.TIMEOUT))
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute("PRAGMA foreign_keys=OFF")
                    conn.execute(statement)
                self.assert_corrupt_blocked(db)

    def test_scope_identity_tamper_blocks_restore_and_all_access(self):
        self.create()
        record(self.db, self.report(Outcome.TIMEOUT))
        expected = read_backup_snapshot(self.db)
        restored = self.root / "restored.sqlite3"
        copy_history(self.db, restored)
        with closing(sqlite3.connect(restored)) as conn, conn:
            conn.execute("UPDATE registry_scopes SET project_id='project-c' WHERE project_id='project-a'")
        with self.assertRaisesRegex(RuntimeError, "snapshot differs"):
            verify_restored(restored, expected)
        self.assert_corrupt_blocked(restored)

    def test_backup_scope_and_receipt_preserves_unresolved(self):
        self.create()
        record(self.db, self.report(Outcome.TIMEOUT), target="primary")
        record(self.db, self.report(Outcome.HTTP_503), target="reference")
        receipts = deliver_local(self.db)
        self.assertEqual(receipts["total_receipts"], 2)
        expected = read_backup_snapshot(self.db)
        before = self.db.read_bytes()
        dest = self.root / "copy.sqlite3"
        copy_history(self.db, dest)
        verify_restored(dest, expected)
        self.assertEqual(self.db.read_bytes(), before)
        a, b = self.get("project-a", dest), self.get("project-b", dest)
        self.assertEqual(len(a["incidents"]), 1)
        self.assertEqual(len(b["incidents"]), 1)
        self.assertIsNone(a["incidents"][0]["response_observed_at"])
        self.assertIsNone(b["incidents"][0]["response_observed_at"])
        self.assertEqual(deliver_local(dest), {"newly_recorded": [], "total_receipts": 2})

if __name__ == "__main__":
    unittest.main(verbosity=2)
