"""F-06: resource ratio, validation and old/unknown data remain separate."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.observation_history import create_history, read_full_snapshot
from apps.api.resource_observation import METRICS, collect_resource_round, normalize, resource_status
from scripts.check_history_restore import copy_history, read_backup_snapshot, verify_restored
from scripts.check_synthetic_mvp import dashboard


class ResourceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite3"
        self.now = datetime(2026, 12, 23, tzinfo=timezone.utc)

    def cli(self, *args):
        result = subprocess.run([sys.executable, "-B", "-m", "apps.api.synthetic_monitor",
                                 args[0], str(self.path), *args[1:]], capture_output=True,
                                text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def sample(self, metric, used, total):
        return {"unit": METRICS[metric], "used": used, "total": total}

    def test_resource_history_and_views(self):
        self.cli("run", "--compare", "--process-fixture", "--job-fixture", "--resource-fixture")
        before = self.path.read_bytes()
        rows = self.cli("resource-history")
        self.assertEqual([r["metric"] for r in rows], list(METRICS))
        self.assertTrue(all(set(r) == {"sequence","metric","outcome","observed_at","used","total"} for r in rows))
        status = self.cli("status")
        http = json.loads(dashboard(self.path, "/status.json"))
        self.assertEqual(status["resources"], http["resources"])
        self.assertEqual([r["state"] for r in status["resources"]], ["OK","DEGRADED","DEGRADED"])
        self.assertEqual([r["last_utilization_percent"] for r in status["resources"]], [35.0,87.5,92.0])
        self.assertEqual([r["state"] for r in status["targets"]], ["OK","OK"])
        self.assertEqual([r["state"] for r in status["jobs"]], ["OK","DEGRADED","UNKNOWN","UNKNOWN"])
        page = dashboard(self.path)
        self.assertIn('data-resource="memory"><h3>MEMORY</h3><p class="state DEGRADED">', page)
        self.assertIn("87.50%", page)
        self.assertIn("固定の試験データ", page)
        self.assertEqual(self.path.read_bytes(), before)

    def test_exact_threshold_without_rounding_and_unknown_age(self):
        create_history(self.path, resource_fixture=True)
        self.assertEqual([r["reason"] for r in resource_status(read_full_snapshot(self.path)[5], now=self.now)],
                         ["no_report"]*3)
        collect_resource_round(self.path, {
            "cpu": lambda: self.sample("cpu", 0, 100),
            "memory": lambda: self.sample("memory", 799999, 1000000),
            "disk": lambda: self.sample("disk", 80, 100)
        }, clock=lambda: self.now)
        rows = read_full_snapshot(self.path)[5]
        fresh = resource_status(rows, now=self.now+timedelta(seconds=29))
        self.assertEqual([r["state"] for r in fresh], ["OK","OK","DEGRADED"])
        self.assertEqual(fresh[0]["last_utilization_percent"], 0.0)
        self.assertEqual([r["reason"] for r in resource_status(rows, now=self.now+timedelta(seconds=30))],
                         ["stale_report"]*3)
        self.assertEqual([r["reason"] for r in resource_status(rows, now=self.now-timedelta(seconds=1))],
                         ["invalid_report"]*3)

    def test_invalid_quantities_and_units_are_rejected(self):
        invalid = [(True, 100), (1, False), (1, 0), (-1, 100), (101, 100),
                   (float("nan"), 100), (float("inf"), 100), (1.2, 100), (1, 2**63)]
        for used, total in invalid:
            with self.subTest(used=used, total=total):
                self.assertEqual(normalize("memory", self.sample("memory", used, total)), ("invalid",None,None))
        self.assertEqual(normalize("cpu", self.sample("disk", 1, 2)), ("invalid",None,None))
        self.assertEqual(normalize("disk", {**self.sample("disk",1,2),"extra":"private"}), ("invalid",None,None))

    def test_new_missing_and_permission_error_never_reuse_previous_success(self):
        create_history(self.path, resource_fixture=True)
        collect_resource_round(self.path, {m: lambda m=m: self.sample(m, 1, 2) for m in METRICS},
                               clock=lambda: self.now)
        def forbidden():
            self.fail("non-allowlisted probe received")
        def denied():
            raise PermissionError("private detail")
        collect_resource_round(self.path, {"memory": denied, "disk": lambda: self.sample("disk", 1, 0),
                                           "unapproved": forbidden}, clock=lambda: self.now+timedelta(seconds=1))
        rows = read_full_snapshot(self.path)[5]
        view = resource_status(rows, now=self.now+timedelta(seconds=1))
        self.assertEqual([r["state"] for r in view], ["UNKNOWN"]*3)
        self.assertEqual([r["reason"] for r in view], ["resource_unavailable","resource_unavailable","invalid_report"])
        self.assertTrue(all(r["last_utilization_percent"] is None for r in view))
        self.assertNotIn("private detail", json.dumps(rows))

    def test_old_history_and_restore_detect_changed_metrics(self):
        create_history(self.path)
        before = self.path.read_bytes()
        self.assertEqual(self.cli("status")["resources"], [])
        self.assertEqual(self.cli("resource-history"), [])
        self.assertEqual(before, self.path.read_bytes())
        new = self.path.with_name("new.sqlite3")
        create_history(new, resource_fixture=True)
        collect_resource_round(new, {"cpu": lambda: self.sample("cpu", 5, 10)}, clock=lambda: self.now)
        expected = read_backup_snapshot(new)
        restored = self.path.with_name("restored.sqlite3")
        copy_history(new, restored)
        verify_restored(restored, expected)
        with sqlite3.connect(restored) as db:
            db.execute("UPDATE resource_observations SET used=6 WHERE metric='cpu'")
        with self.assertRaises(RuntimeError):
            verify_restored(restored, expected)
