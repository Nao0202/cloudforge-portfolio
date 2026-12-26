"""Test the isolated backup/restore rehearsal and failure guards."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, record
from apps.api.observation_receipts import deliver_local
from scripts.check_history_restore import copy_history, read_backup_snapshot, verify_restored


class ObservationRestoreTests(unittest.TestCase):
    def test_restore_check_entry_point(self):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "scripts.check_history_restore"],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("independent restored SQLite history", result.stdout)
        self.assertIn("replay records no duplicate", result.stdout)

    def test_refuses_existing_destination_and_detects_modified_snapshot(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.sqlite3"
            dest = Path(directory) / "dest.sqlite3"
            create_history(source)
            expected = read_backup_snapshot(source)
            copy_history(source, dest)
            original = dest.read_bytes()
            with self.assertRaises(FileExistsError):
                copy_history(source, dest)
            self.assertEqual(dest.read_bytes(), original)
            with closing(sqlite3.connect(dest)) as db, db:
                db.execute("INSERT INTO targets VALUES ('reference')")
            with self.assertRaisesRegex(RuntimeError, "snapshot differs"):
                verify_restored(dest, expected)

    def test_rejects_missing_and_conflicting_receipts_even_when_observations_match(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.sqlite3"
            create_history(source)
            now = datetime.now(timezone.utc)
            record(source, Report(Outcome.TIMEOUT, now, now))
            deliver_local(source)
            expected = read_backup_snapshot(source)
            for name, sql in (
                ("missing-table", "DROP TABLE local_notice_receipts"),
                ("missing-row", "DELETE FROM local_notice_receipts"),
                ("conflict", "UPDATE local_notice_receipts SET kind = 'probe_recovered'"),
            ):
                with self.subTest(name=name):
                    dest = Path(directory) / (name + ".sqlite3")
                    copy_history(source, dest)
                    with closing(sqlite3.connect(dest)) as db, db:
                        db.execute(sql)
                    self.assertEqual(read_backup_snapshot(dest)[0], expected[0])
                    with self.assertRaisesRegex(RuntimeError, "snapshot differs"):
                        verify_restored(dest, expected)
