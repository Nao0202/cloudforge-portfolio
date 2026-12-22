"""Verify per-target persistence, isolation, and backward-compatible reading."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_dashboard import dashboard_html
from apps.api.observation_history import create_history, read_snapshot, record


class ObservationTargetTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite3"

    def test_cli_separates_timeout_from_other_target(self):
        result = subprocess.run(
            [sys.executable, "-m", "apps.api.synthetic_monitor", "run",
             str(self.path), "--compare"], capture_output=True, text=True, timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        targets, rows = read_snapshot(self.path)
        self.assertEqual(json.loads(result.stdout), rows)
        self.assertEqual(targets, ["primary", "reference"])
        self.assertEqual([r["state"] for r in rows if r["target"] == "primary"],
                         ["OK", "DEGRADED", "OK"])
        self.assertEqual([r["state"] for r in rows if r["target"] == "reference"],
                         ["OK", "OK", "OK"])
        now = datetime.fromisoformat(rows[3]["received_at"])
        page = dashboard_html(rows[:4], targets=targets, now=now)
        self.assertEqual(self.cards(page), {"primary": "DEGRADED", "reference": "OK"})

    def test_missing_and_stale_are_independent(self):
        now = datetime(2026, 12, 19, tzinfo=timezone.utc)
        create_history(self.path, targets=("primary", "reference"))
        old = now - timedelta(seconds=30)
        record(self.path, Report(Outcome.TIMEOUT, old, old))
        targets, rows = read_snapshot(self.path)
        self.assertEqual(self.cards(dashboard_html(rows, targets=targets, now=old)),
                         {"primary": "DEGRADED", "reference": "UNKNOWN"})
        record(self.path, Report(Outcome.SUCCESS, now, now), target="reference")
        targets, rows = read_snapshot(self.path)
        self.assertEqual(self.cards(dashboard_html(rows, targets=targets, now=now)),
                         {"primary": "UNKNOWN", "reference": "OK"})
        with self.assertRaises(sqlite3.IntegrityError):
            record(self.path, Report(Outcome.SUCCESS, now, now), target="not-registered")
        self.assertEqual(len(read_snapshot(self.path)[1]), 2)

    def test_legacy_sqlite_file_remains_readable_without_write(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE observations (sequence INTEGER PRIMARY KEY, "
                       "outcome TEXT, state TEXT, reason TEXT, observed_at TEXT, received_at TEXT)")
            timestamp = datetime.now(timezone.utc).isoformat()
            db.execute("INSERT INTO observations VALUES (1, 'success', 'OK', "
                       "'probe_succeeded', ?, ?)", (timestamp, timestamp))
        original = self.path.read_bytes()
        targets, rows = read_snapshot(self.path)
        self.assertEqual((targets, rows[0]["target"], rows[0]["state"]),
                         (["primary"], "primary", "OK"))
        self.assertEqual(self.path.read_bytes(), original)

    def cards(self, page):
        return dict(re.findall(
            r'<article data-target="([^"]+)">.*?<p class="state [^"]+">([^<]+)</p>', page,
        ))
