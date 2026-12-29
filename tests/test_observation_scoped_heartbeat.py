"""Independent heartbeat integrity checks on disposable synthetic databases."""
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
from apps.api.observation_history import create_history, record, record_heartbeat, read_full_snapshot


class ScopedHeartbeatAcceptance(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix='cloudforge-p2-heartbeat-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.t0 = datetime.now(timezone.utc) - timedelta(seconds=5)
        self.t1 = self.t0 + timedelta(seconds=1)

    def create(self, name, scoped=True):
        path = self.root / (name + '.sqlite3')
        create_history(path, targets=('primary', 'reference'), scoped=scoped)
        for target in ('primary', 'reference'):
            record(path, Report(Outcome.SUCCESS, self.t0, self.t0), target=target)
        record_heartbeat(path, self.t0)
        return path

    def test_valid_versions_advance_pulse(self):
        for scoped in (False, True):
            with self.subTest(scoped=scoped):
                path = self.create('valid-' + str(scoped), scoped)
                self.assertEqual(read_full_snapshot(path)[2], self.t0)
                record_heartbeat(path, self.t1)
                self.assertEqual(read_full_snapshot(path)[2], self.t1)
                before = path.read_bytes()
                record_heartbeat(path, self.t0)
                self.assertEqual(path.read_bytes(), before)

    def test_corrupt_registry_never_advances_pulse(self):
        for name, sql in (
            ('scope', "UPDATE registry_scopes SET project_id='project-c' WHERE target='primary'"),
            ('downgrade0', 'PRAGMA user_version=0'),
            ('downgrade1', 'PRAGMA user_version=1'),
            ('orphan', "UPDATE observations SET target='unknown' WHERE target='primary'"),
        ):
            with self.subTest(case=name):
                path = self.create(name)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute('PRAGMA foreign_keys=OFF')
                    db.execute(sql)
                before = path.read_bytes()
                with self.assertRaises((ValueError, sqlite3.Error)):
                    record_heartbeat(path, self.t1)
                self.assertEqual(path.read_bytes(), before)
                with closing(sqlite3.connect(path)) as db:
                    raw = db.execute('SELECT received_at FROM collector_heartbeat WHERE id=1').fetchone()[0]
                self.assertEqual(datetime.fromisoformat(raw), self.t0)

    def test_scope_excludes_collector_pulse_and_other_scope(self):
        path = self.create('scoped-output')
        record_heartbeat(path, self.t1)
        before = path.read_bytes()
        for project, own, other in (('project-a', 'primary', 'reference'), ('project-b', 'reference', 'primary')):
            with self.subTest(project=project):
                proc = subprocess.run([sys.executable, '-B', '-m', 'apps.api.synthetic_monitor', 'scope-status', str(path), '--project', project, '--environment', 'dev'], capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                data = json.loads(proc.stdout)
                self.assertEqual(set(data), {'scope', 'evaluated_at', 'registry', 'targets', 'history', 'events', 'incidents'})
                self.assertEqual([row['target'] for row in data['history']], [own])
                self.assertEqual(data['registry'], {'version': 2, 'scopes': [{'target': own, 'project_id': project, 'environment_id': 'dev', 'local_service_id': 'http'}]})
                self.assertNotIn(other, proc.stdout)
                self.assertNotIn(self.t1.isoformat(timespec='microseconds'), proc.stdout)
                self.assertEqual(path.read_bytes(), before)
