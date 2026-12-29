"""Independent acceptance: disposable databases, fixed synthetic fixtures only."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.project_manifest import canonical_manifest, normalize_manifest, parse_manifest, load_manifest
from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, record, record_heartbeat, read_full_snapshot, read_scoped_snapshot
from apps.api.observation_receipts import deliver_local
from scripts.check_history_restore import copy_history, read_backup_snapshot, verify_restored


def row(project='alpha', env='dev', local='http', fixture='primary'):
    return {'project_id': project, 'environment_id': env, 'local_service_id': local, 'fixture': fixture}


def manifest(*services):
    return {'version': 1, 'services': list(services)}


class ManifestAcceptance(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix='cf-manifest-test-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'test.sqlite3'
        self.now = datetime.now(timezone.utc)
        self.value = manifest(row('beta', fixture='reference'), row('alpha', 'prod'), row())
        self.targets = ['alpha.dev.http', 'alpha.prod.http', 'beta.dev.http']

    def cli(self, command, *args, path=None):
        return subprocess.run([sys.executable, '-B', '-m', 'apps.api.synthetic_monitor', command,
                               str(path or self.db), *args], text=True, capture_output=True, timeout=18)

    def bad(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout, '')

    def create(self, path=None):
        create_history(path or self.db, manifest=self.value)

    def report(self, outcome, age=0):
        at = self.now - timedelta(seconds=age)
        return Report(outcome, at, at)

    def scoped(self, p, e, path=None):
        result = self.cli('scope-status', '--project', p, '--environment', e, path=path)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data['scope'], {'project_id': p, 'environment_id': e})
        self.assertEqual(data['registry'], {'version': 3, 'scopes': [
            {'target': p+'.'+e+'.http', 'project_id': p, 'environment_id': e, 'local_service_id': 'http'}]})
        self.assertEqual(set(data), {'scope','evaluated_at','registry','targets','history','events','incidents'})
        for key in ('targets', 'history', 'events', 'incidents'):
            self.assertTrue(all(x['target'] == p + '.' + e + '.http' for x in data[key]), data)
        for other in set(self.targets) - {p + '.' + e + '.http'}:
            self.assertNotIn(other, result.stdout)
        return data

    def test_shape_and_identity_boundaries(self):
        invalid = [{}, {'version': True, 'services': [row()]}, {'version': 1.0, 'services': [row()]},
                   {'version': 2, 'services': [row()]}, {'version': 1, 'services': (row(),)},
                   manifest(), manifest(*[row(local='a'+str(i)) for i in range(9)]),
                   manifest(row(), row(fixture='reference')), manifest(dict(row(), url='http://localhost')),
                   manifest(row(project='https://invalid')), manifest(row(env='../dev')), manifest(row(local='a'*33)),
                   manifest(row(local='a.b')), manifest(row(project='あ')), manifest(row(project='A')), manifest(row(fixture='primary/health')),
                   dict(manifest(row()), extra=True), manifest({'project_id': 'a'}), manifest(row(local=True))]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_manifest(value)
        self.assertEqual(len(normalize_manifest(manifest(*[row(local='a'+str(i)) for i in range(8)]))['services']), 8)
        self.assertEqual(normalize_manifest(manifest(row(local='a'*32)))['services'][0]['local_service_id'], 'a'*32)

    def test_wire_rejects_duplicates_encoding_size(self):
        for raw in (b'{"version":1,"version":1,"services":[]}',
                    b'{"version":1,"services":[{"project_id":"a","project_id":"b","environment_id":"dev","local_service_id":"http","fixture":"primary"}]}',
                    b'\xff', b' '*16385, b'', b'null', b'[]'):
            with self.subTest(raw=raw[:80]), self.assertRaises(ValueError):
                parse_manifest(raw)

    def test_file_type_rejects_symlink_directory_fifo(self):
        valid = self.root / 'valid.json'
        valid.write_text(json.dumps(self.value))
        link, fifo = self.root / 'link.json', self.root / 'fifo.json'
        link.symlink_to(valid)
        os.mkfifo(fifo)
        for path in (link, fifo, self.root):
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                load_manifest(path)
        self.assertEqual(load_manifest(valid), normalize_manifest(self.value))

    def test_canonical_binding(self):
        expected = {'version': 1, 'services': sorted(self.value['services'], key=lambda r: (r['project_id'],r['environment_id'],r['local_service_id']))}
        canonical = json.dumps(expected, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
        digest = sha256(canonical.encode('ascii')).hexdigest()
        self.assertEqual(canonical_manifest(self.value), (expected, canonical, digest))
        self.assertEqual(canonical_manifest(manifest(*reversed(self.value['services']))), (expected, canonical, digest))
        self.create()
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute('PRAGMA user_version').fetchone(), (3,))
            self.assertEqual(c.execute('SELECT * FROM registry_manifest').fetchall(), [(1, canonical, digest)])
            self.assertEqual([r[0] for r in c.execute('SELECT id FROM targets ORDER BY id')], self.targets)
        reg = read_full_snapshot(self.db)[-1]
        self.assertEqual(reg['manifest'], expected)
        self.assertEqual(reg['manifest_sha256'], digest)

    def test_isolated_failure_recovery_and_readonly(self):
        self.create()
        record_heartbeat(self.db, self.now)
        record(self.db, self.report(Outcome.TIMEOUT, 5), target=self.targets[0])
        record(self.db, self.report(Outcome.HTTP_503, 5), target=self.targets[1])
        record(self.db, self.report(Outcome.SUCCESS, 2), target=self.targets[0])
        before = self.db.read_bytes()
        a, b, c = self.scoped('alpha','dev'), self.scoped('alpha','prod'), self.scoped('beta','dev')
        self.assertEqual([d['targets'][0]['state'] for d in (a,b,c)], ['OK','DEGRADED','UNKNOWN'])
        self.assertEqual([v['kind'] for v in a['events']], ['probe_timeout','probe_recovered'])
        self.assertEqual([v['kind'] for v in b['events']], ['probe_http_503'])
        self.assertIsNotNone(a['incidents'][0]['response_observed_at'])
        self.assertIsNone(b['incidents'][0]['response_observed_at'])
        self.assertFalse(c['history'] or c['events'] or c['incidents'])
        self.bad(self.cli('scope-status','--project','beta','--environment','prod'))
        with self.assertRaises(ValueError):
            read_scoped_snapshot(self.db,'beta','prod')
        # Owner-wide status is intentionally not a tenant authorization boundary.
        result = self.cli('status')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({x['target'] for x in json.loads(result.stdout)['targets']}, set(self.targets))
        self.assertEqual(self.db.read_bytes(), before)

    def test_new_only_and_options(self):
        for kwargs in ({'targets': ('primary',)}, {'scoped': True}, {'process_fixture': True}, {'job_fixture': True}, {'resource_fixture': True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                create_history(self.db, manifest=self.value, **kwargs)
            self.assertFalse(self.db.exists())
        self.create()
        original = self.db.read_bytes()
        with self.assertRaises(FileExistsError): self.create()
        with self.assertRaises((ValueError,sqlite3.Error)): record(self.db,self.report(Outcome.SUCCESS),target='primary')
        self.assertEqual(self.db.read_bytes(), original)

    def test_cli_fixture_examples(self):
        for source in ('examples/project-manifest.json','examples/project-manifest-three.json'):
            path = self.root / (Path(source).stem + '.sqlite3')
            result = self.cli('run-manifest','--manifest',source,'--scenario','http-503-recovery',path=path)
            self.assertEqual(result.returncode,0,result.stderr)
            value = load_manifest(Path(source))
            before = path.read_bytes()
            for r in value['services']:
                result = self.cli('scope-status','--project',r['project_id'],'--environment',r['environment_id'],path=path)
                self.assertEqual(result.returncode,0,result.stderr)
                data = json.loads(result.stdout)
                own = '.'.join(r[k] for k in ('project_id','environment_id','local_service_id'))
                events = [x['kind'] for x in data['events'] if x['target']==own]
                self.assertEqual(events,['probe_http_503','probe_recovered'] if r['fixture']=='primary' else [])
            self.bad(self.cli('run-manifest','--manifest',source,path=path))
            self.assertEqual(path.read_bytes(),before)
        self.bad(self.cli('run-manifest'))
        self.bad(self.cli('run-manifest','--manifest','examples/project-manifest.json','--compare'))
        self.assertFalse(self.db.exists())

    def test_legacy_no_relabel(self):
        for version in (0,1,2):
            path = self.root / f'legacy{version}.sqlite3'
            create_history(path,targets=('primary','reference'),scoped=version==2)
            record(path,self.report(Outcome.SUCCESS))
            if version==0:
                with closing(sqlite3.connect(path)) as c,c:
                    c.execute('DROP TABLE registry_services'); c.execute('DROP TABLE registry_hosts'); c.execute('PRAGMA user_version=0')
            before = path.read_bytes()
            reg = read_full_snapshot(path)[-1]
            if version==0: self.assertIsNone(reg)
            else: self.assertNotIn('manifest',reg)
            self.bad(self.cli('scope-status','--project','alpha','--environment','dev',path=path))
            self.bad(self.cli('run-manifest','--manifest','examples/project-manifest.json',path=path))
            self.assertEqual(path.read_bytes(),before)

    def corrupt_blocked(self,path):
        before=path.read_bytes()
        for action in (lambda: read_full_snapshot(path), lambda: read_scoped_snapshot(path,'alpha','dev'),
                       lambda: record(path,self.report(Outcome.SUCCESS),target=self.targets[0]), lambda: record_heartbeat(path,self.now),
                       lambda: deliver_local(path), lambda: read_backup_snapshot(path)):
            with self.assertRaises((ValueError,sqlite3.Error)):
                action()
        self.bad(self.cli('scope-status','--project','alpha','--environment','dev',path=path))
        self.assertEqual(path.read_bytes(),before)

    def test_corruption_and_downgrade(self):
        cases={'digest':'UPDATE registry_manifest SET sha256=\'0\'', 'noncanonical':"UPDATE registry_manifest SET canonical_json=canonical_json||' '",
               'scope':"UPDATE registry_scopes SET local_service_id='other'", 'label':"UPDATE registry_services SET display_name='other'",
               'missing':'DELETE FROM registry_manifest', 'downgrade2':'PRAGMA user_version=2','downgrade0':'PRAGMA user_version=0',
               'stripped':'DROP TABLE registry_scopes; DROP TABLE registry_manifest; DROP TABLE registry_services; DROP TABLE registry_hosts; PRAGMA user_version=0;',
               'mixed_legacy':'DROP TABLE registry_scopes; DROP TABLE registry_manifest; DROP TABLE registry_services; DROP TABLE registry_hosts; PRAGMA user_version=0; CREATE TABLE replaced(sequence INTEGER PRIMARY KEY,outcome TEXT,state TEXT,reason TEXT,observed_at TEXT,received_at TEXT); INSERT INTO replaced SELECT sequence,outcome,state,reason,observed_at,received_at FROM observations; DROP TABLE observations; ALTER TABLE replaced RENAME TO observations;',
               'orphan':"UPDATE observations SET target='bogus'"}
        for name, sql in cases.items():
            with self.subTest(name=name):
                path=self.root/(name+'.sqlite3'); self.create(path)
                record(path,self.report(Outcome.TIMEOUT),target=self.targets[0])
                with closing(sqlite3.connect(path)) as c,c:
                    c.executescript(sql)
                self.corrupt_blocked(path)

    def test_restore_and_receipt_binding(self):
        self.create()
        record(self.db,self.report(Outcome.TIMEOUT),target=self.targets[0])
        record(self.db,self.report(Outcome.HTTP_503),target=self.targets[1])
        self.assertEqual(deliver_local(self.db)['total_receipts'],2)
        expected=read_backup_snapshot(self.db); before=self.db.read_bytes()
        dest=self.root/'copy.sqlite3'; copy_history(self.db,dest); verify_restored(dest,expected)
        self.assertEqual(self.db.read_bytes(),before)
        self.assertEqual(deliver_local(dest),{'newly_recorded':[],'total_receipts':2})
        self.assertIsNone(self.scoped('alpha','dev',dest)['incidents'][0]['response_observed_at'])
        changed=manifest(row('beta'),row('alpha','prod'),row())
        _, canonical, digest=canonical_manifest(changed)
        with closing(sqlite3.connect(dest)) as c,c:
            c.execute('UPDATE registry_manifest SET canonical_json=?,sha256=?',(canonical,digest))
        with self.assertRaises(RuntimeError): verify_restored(dest,expected)
        self.corrupt_blocked(dest)

if __name__=='__main__': unittest.main(verbosity=2)
