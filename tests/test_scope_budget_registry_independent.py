"""Independent a1 registry acceptance; all data synthetic and local."""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from apps.api.ai_budget_store import SQLiteBudget
from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, record

STATUS_KEYS={'synthetic','scope','state','unit','budget'}
CREDIT_KEYS={'limit_credits','spent_credits','reserved_credits','uncertain_credits','available_credits'}
SUCCESS={'attempts':1,'duration_ms':2,'status':'ok','usage':{'input_tokens':1,'output_tokens':1}}
UNKNOWN={'attempts':1,'duration_ms':3,'status':'timeout','usage':None}


class RegistryAcceptance(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory(prefix='cf-scope-budget-registry-')
        self.addCleanup(tmp.cleanup)
        self.top=Path(tmp.name)
        self.monitor=self.top/'monitor.sqlite3'
        self.root=self.top/'registry'
        self.value={'version':1,'services':[
            {'project_id':'alpha','environment_id':'dev','local_service_id':'http','fixture':'primary'},
            {'project_id':'alpha','environment_id':'dev','local_service_id':'other','fixture':'reference'},
            {'project_id':'alpha','environment_id':'prod','local_service_id':'http','fixture':'reference'},
            {'project_id':'third','environment_id':'dev','local_service_id':'http','fixture':'reference'}]}
        create_history(self.monitor,manifest=self.value)

    def cli(self,cmd,*args,monitor=None,root=None):
        return subprocess.run([sys.executable,'-B','-m','apps.api.scope_budget_registry',cmd,
                               str(monitor or self.monitor),str(root or self.root),*args],
                              text=True,capture_output=True,timeout=6)

    def initialize(self,*values,monitor=None,root=None):
        args=[part for v in values for part in ('--allocation',v)]
        return self.cli('init',*args,monitor=monitor,root=root)

    def init_ok(self,*values,monitor=None,root=None):
        if not values: values=('alpha:dev:64','alpha:prod:32')
        r=self.initialize(*values,monitor=monitor,root=root)
        self.assertEqual(r.returncode,0,r.stderr+' '+r.stdout)
        self.assertEqual(json.loads(r.stdout),{'synthetic':True,'state':'initialized','assigned_scopes':len(values)})
        return r

    def status(self,project='alpha',env='dev',monitor=None,root=None,code=0,state='assigned',scope_known=True):
        r=self.cli('status','--project',project,'--environment',env,monitor=monitor,root=root)
        self.assertEqual(r.returncode,code,r.stderr+' '+r.stdout)
        data=json.loads(r.stdout)
        self.assertEqual(set(data),STATUS_KEYS)
        self.assertIs(data['synthetic'],True)
        self.assertEqual(data['unit'],'fictional_credits')
        self.assertEqual(data['state'],state)
        if scope_known is True:
            self.assertEqual(data['scope'],{'project_id':project,'environment_id':env})
        elif scope_known is False:
            self.assertIsNone(data['scope'])
        else:
            self.assertIn(data['scope'],(None,{'project_id':project,'environment_id':env}))
        if state=='assigned':
            self.assertEqual(set(data['budget']),CREDIT_KEYS)
            self.assertTrue(all(type(n) is int and n>=0 for n in data['budget'].values()))
            b=data['budget']
            self.assertEqual(b['limit_credits'],b['spent_credits']+b['reserved_credits']+b['uncertain_credits']+b['available_credits'])
        else: self.assertIsNone(data['budget'])
        for private in ('registry_id','identity','scope_sha256','models','budget.sqlite',str(self.top)):
            self.assertNotIn(private,r.stdout+r.stderr)
        return data

    def failed_init(self,*values,monitor=None,root=None):
        r=self.initialize(*values,monitor=monitor,root=root)
        self.assertIn(r.returncode,(1,2),r.stdout+r.stderr)
        if r.returncode==1:
            self.assertEqual(json.loads(r.stdout),{'synthetic':True,'state':'unknown'})
        self.assertNotIn(str(self.top),r.stdout+r.stderr)
        return r

    def registry(self,root=None):
        return json.loads(((root or self.root)/'registry.json').read_text())

    def rewrite(self,value,root=None):
        path=(root or self.root)/'registry.json'
        suffix='\n' if path.read_bytes().endswith(b'\n') else ''
        path.write_text(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True)+suffix)

    def budget_path(self,project,env,root=None):
        return (root or self.root)/f'{project}.{env}'/'budget.sqlite'

    def open_budget(self,project,env,root=None):
        registry=self.registry(root)
        b=next(x for x in registry['bindings'] if (x['project_id'],x['environment_id'])==(project,env))
        return SQLiteBudget(self.budget_path(project,env,root),b['cap'],
                            ownership=(project,env,registry['registry_id']),expected_identity=b['identity'])

    def file_evidence(self,root=None,monitor=None):
        root=root or self.root
        out={str(p):(sha256(p.read_bytes()).hexdigest(),p.stat().st_mtime_ns,p.stat().st_ino)
             for p in [monitor or self.monitor,*sorted(root.rglob('*'))] if p.is_file()}
        out[str(root)]=('',root.stat().st_mtime_ns,root.stat().st_ino)
        for p in root.iterdir():
            if p.is_dir(): out[str(p)]=('',p.stat().st_mtime_ns,p.stat().st_ino)
        return out

    def unknown(self,root=None,monitor=None):
        return self.status(root=root,monitor=monitor,code=1,state='unknown',scope_known=None)

    def test_registration_schema_and_distinct_scopes(self):
        before=self.monitor.read_bytes()
        self.init_ok()
        self.assertEqual(self.monitor.read_bytes(),before)
        self.assertEqual(set(x.name for x in self.root.iterdir()),{'registry.json','alpha.dev','alpha.prod'})
        self.assertEqual(self.root.stat().st_mode&0o777,0o700)
        self.assertEqual((self.root/'registry.json').stat().st_mode&0o777,0o600)
        r=self.registry()
        self.assertEqual(set(r),{'version','registry_id','monitor','bindings'})
        self.assertEqual(r['version'],1)
        self.assertRegex(r['registry_id'],r'^[a-f0-9]{32}$')
        self.assertEqual(set(r['monitor']),{'version','scope_sha256','dev','ino'})
        self.assertEqual(r['monitor']['version'],3)
        self.assertRegex(r['monitor']['scope_sha256'],r'^[a-f0-9]{64}$')
        self.assertEqual((r['monitor']['dev'],r['monitor']['ino']),(self.monitor.stat().st_dev,self.monitor.stat().st_ino))
        raw=(self.root/'registry.json').read_text()
        self.assertEqual(raw.removesuffix('\n'),json.dumps(r,sort_keys=True,separators=(',',':'),ensure_ascii=True))
        self.assertEqual([(x['project_id'],x['environment_id']) for x in r['bindings']],[('alpha','dev'),('alpha','prod')])
        for b in r['bindings']:
            self.assertEqual(set(b),{'project_id','environment_id','cap','identity','dev','ino'})
            self.assertRegex(b['identity'],r'^[a-f0-9]{32}$')
            p=self.budget_path(b['project_id'],b['environment_id'])
            self.assertEqual(set(x.name for x in p.parent.iterdir()),{'budget.sqlite'})
            self.assertEqual(p.parent.stat().st_mode&0o777,0o700)
            self.assertEqual(p.stat().st_mode&0o777,0o600)
            self.assertEqual((b['dev'],b['ino']),(p.stat().st_dev,p.stat().st_ino))
        # Multiple services within alpha/dev still produce a single budget.
        self.assertEqual(self.status()['budget']['limit_credits'],64)
        self.assertEqual(self.status('alpha','prod')['budget']['limit_credits'],32)
        self.status('third','dev',state='unassigned')
        self.status('unregistered','dev',code=1,state='unknown',scope_known=False)
        self.status('invalid/../private','dev',code=1,state='unknown',scope_known=False)

    def test_selected_budget_accounting_and_readonly(self):
        self.init_ok()
        b=self.open_budget('alpha','dev')
        b.finish(b.reserve('fast'),200,SUCCESS)
        b.finish(b.reserve('fast'),504,UNKNOWN)
        b.reserve('fast')
        evidence=self.file_evidence()
        a=self.status()['budget']
        self.assertEqual(a,{'limit_credits':64,'spent_credits':3,'reserved_credits':16,
                            'uncertain_credits':16,'available_credits':29})
        self.assertEqual(self.status('alpha','prod')['budget'],{'limit_credits':32,'spent_credits':0,
                         'reserved_credits':0,'uncertain_credits':0,'available_credits':32})
        self.status('third','dev',state='unassigned')
        self.assertEqual(self.file_evidence(),evidence)

    def test_v2_scope_support_and_monitor_observation_growth(self):
        old=self.top/'v2.sqlite3'
        create_history(old,targets=('primary','reference'),scoped=True)
        self.init_ok('project-a:dev:0',monitor=old)
        self.assertEqual(self.registry()['monitor']['version'],2)
        self.assertEqual(self.status('project-a','dev',monitor=old)['budget']['available_credits'],0)
        self.status('project-b','dev',monitor=old,state='unassigned')
        at=datetime.now(timezone.utc);record(old,Report(Outcome.SUCCESS,at,at),target='primary')
        self.assertEqual(self.status('project-a','dev',monitor=old)['budget']['available_credits'],0)

    def test_invalid_allocation_and_legacy_monitor(self):
        for i,values in enumerate(((),('alpha:dev:32','alpha:dev:64'),('alpha:unknown:1',),
                                   ('unknown:dev:1',),('a/b:dev:1',),('alpha:dev:-1',),
                                   ('alpha:dev:1000001',),('alpha:dev:1.0',),('alpha:dev:True',),
                                   tuple('alpha:dev:1' for _ in range(9)))):
            with self.subTest(values=values):
                root=self.top/f'invalid-{i}'
                self.failed_init(*values,root=root)
                if root.exists(): self.unknown(root=root)
        for version in (0,1):
            path=self.top/f'legacy-{version}.sqlite3'
            create_history(path)
            if version==0:
                with closing(sqlite3.connect(path)) as c,c:
                    c.executescript('DROP TABLE registry_services; DROP TABLE registry_hosts; PRAGMA user_version=0;')
            before=path.read_bytes()
            self.failed_init('project-a:dev:1',monitor=path,root=self.top/f'legacy-root-{version}')
            self.assertEqual(path.read_bytes(),before)

    def test_existing_or_incomplete_root_is_never_reused(self):
        self.unknown()
        self.assertFalse(self.root.exists())
        self.root.mkdir(mode=0o700)
        marker=self.root/'partial';marker.write_bytes(b'keep')
        self.failed_init('alpha:dev:64')
        self.assertEqual(marker.read_bytes(),b'keep')
        self.unknown()
        shutil.rmtree(self.root)
        self.init_ok()
        evidence=self.file_evidence()
        self.failed_init('alpha:dev:64')
        self.assertEqual(self.file_evidence(),evidence)

    def test_all_bindings_validate_even_for_unselected_scope(self):
        self.init_ok()
        original=(self.root/'registry.json').read_bytes()
        changes=[
            lambda r: r.update(registry_id=uuid4().hex),
            lambda r: r['bindings'][1].update(cap=33),
            lambda r: r['bindings'][1].update(identity=uuid4().hex),
            lambda r: r['bindings'][1].update(ino=r['bindings'][1]['ino']+1),
            lambda r: r['bindings'][1].update(project_id='third'),
            lambda r: r['bindings'].append(dict(r['bindings'][0])),
            lambda r: r['monitor'].update(scope_sha256='0'*64),
            lambda r: r['monitor'].update(dev=r['monitor']['dev']+1),
            lambda r: r['monitor'].update(ino=r['monitor']['ino']+1),
            lambda r: r.update(version=True),
            lambda r: r.update(extra='sentinel'),
            lambda r: r['bindings'][1].update(cap=True),
        ]
        for i,mutate in enumerate(changes):
            with self.subTest(case=i):
                path=self.root/'registry.json';path.write_bytes(original)
                data=self.registry();mutate(data);self.rewrite(data)
                evidence=self.file_evidence()
                self.unknown()
                self.assertEqual(self.file_evidence(),evidence)
        path.write_bytes(original)
        self.assertEqual(self.status()['budget']['limit_credits'],64)

    def test_malformed_duplicate_keys_and_noncanonical_json(self):
        self.init_ok()
        path=self.root/'registry.json'; original=path.read_bytes()
        for raw in (b'not-json',b'\xff',b' '*66000,b'{"version":1,"version":1}'+original,
                    b' '+original,original.replace(b'"version":1',b'"version":1,"version":1',1)):
            with self.subTest(raw=raw[:40]):
                path.write_bytes(raw);before=self.file_evidence()
                self.unknown();self.assertEqual(before,self.file_evidence())
        path.write_bytes(original)
        self.assertEqual(self.status()['budget']['available_credits'],64)

    def test_copied_monitor_and_ledger_or_changed_scope_rejected(self):
        self.init_ok()
        clone=self.top/'monitor-copy.sqlite3';shutil.copyfile(self.monitor,clone);clone.chmod(0o600)
        self.unknown(monitor=clone)
        # Valid different scope set written into original physical inode:
        # full registry validation must still detect the changed fingerprint.
        before=self.monitor.read_bytes()
        new=self.top/'new-monitor.sqlite3'
        value={'version':1,'services':self.value['services'][:-1]}
        create_history(new,manifest=value)
        self.monitor.write_bytes(new.read_bytes())
        self.unknown()
        self.monitor.write_bytes(before)
        self.assertEqual(self.status()['state'],'assigned')
        ledger=self.budget_path('alpha','prod')
        old=self.top/'moved.sqlite3';ledger.rename(old)
        shutil.copyfile(old,ledger);ledger.chmod(0o600)
        self.unknown()  # even alpha/dev is blocked when other scope was copied.
        self.assertEqual(ledger.read_bytes(),old.read_bytes())

    def test_private_directory_link_extra_entries_sidecar(self):
        self.init_ok()
        ledger=self.budget_path('alpha','prod')
        registry_path=self.root/'registry.json'
        for path,unsafe_mode,safe_mode in ((self.root,0o755,0o700),(registry_path,0o644,0o600),
                                          (ledger.parent,0o755,0o700),(ledger,0o644,0o600)):
            with self.subTest(path=path.name):
                path.chmod(unsafe_mode);self.unknown();path.chmod(safe_mode)
                self.assertEqual(self.status()['state'],'assigned')
        for path in (self.root/'extra',ledger.parent/'extra',Path(str(ledger)+'-wal'),Path(str(ledger)+'-journal')):
            with self.subTest(extra=path.name):
                path.write_bytes(b'keep');self.unknown();self.assertEqual(path.read_bytes(),b'keep');path.unlink()
        link=self.top/'registry-link';link.symlink_to(self.root,target_is_directory=True)
        self.unknown(root=link)
        alias=self.top/'alias';os.link(registry_path,alias);self.unknown();alias.unlink()
        alias=self.top/'ledger-alias';os.link(ledger,alias);self.unknown();alias.unlink()
        moved=self.top/'moved-registry';registry_path.rename(moved);registry_path.symlink_to(moved)
        self.unknown();registry_path.unlink();moved.rename(registry_path)
        self.assertEqual(self.status()['state'],'assigned')

    def test_monitor_unavailable_does_not_create_or_expose(self):
        self.init_ok()
        missing=self.top/'missing.sqlite3'
        self.unknown(monitor=missing);self.assertFalse(missing.exists())
        link=self.top/'monitor-link';link.symlink_to(self.monitor)
        self.unknown(monitor=link)
        hard=self.top/'monitor-hard';os.link(self.monitor,hard)
        self.unknown();hard.unlink()
        old=self.monitor.read_bytes()
        self.monitor.write_bytes(b'corrupted confidential marker')
        self.unknown()
        self.monitor.write_bytes(old)
        self.assertEqual(self.status()['state'],'assigned')


if __name__=='__main__': unittest.main(verbosity=2)
