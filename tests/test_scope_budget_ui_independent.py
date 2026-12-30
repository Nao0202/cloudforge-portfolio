"""Independent P2c acceptance through synthetic CLI and HTTP interfaces."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue, Empty
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from apps.api.ai_budget_store import SQLiteBudget
from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, record
from apps.api.scoped_dashboard import scoped_dashboard_html

KEYS = {'scope','evaluated_at','registry','targets','history','events','incidents'}
CREDITS = ('limit_credits','spent_credits','reserved_credits','uncertain_credits','available_credits')
SUCCESS = {'attempts':1,'duration_ms':2,'status':'ok','usage':{'input_tokens':1,'output_tokens':1}}
TIMEOUT = {'attempts':1,'duration_ms':3,'status':'timeout','usage':None}


class CreditHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.credits={}
        self.stack=[]
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if 'data-credit' in attrs:
            key=attrs['data-credit']
            if key in self.credits: raise AssertionError('duplicate credit')
            self.credits[key]=''
            self.stack.append((tag,key))
    def handle_data(self,data):
        if self.stack: self.credits[self.stack[-1][1]]+=data
    def handle_endtag(self,tag):
        if self.stack and self.stack[-1][0]==tag: self.stack.pop()


class BudgetUIAcceptance(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory(prefix='cf-budget-ui-')
        self.addCleanup(temp.cleanup)
        self.top=Path(temp.name)
        self.db=self.top/'monitor.sqlite3'
        self.root=self.top/'budget-root-sentinel'
        create_history(self.db,manifest={'version':1,'services':[
            {'project_id':'alpha','environment_id':'dev','local_service_id':'main','fixture':'primary'},
            {'project_id':'alpha','environment_id':'dev','local_service_id':'other','fixture':'reference'},
            {'project_id':'beta-private','environment_id':'dev','local_service_id':'main','fixture':'reference'},
            {'project_id':'gamma-private','environment_id':'dev','local_service_id':'main','fixture':'reference'}]})
        at=datetime.now(timezone.utc)
        for target in ('alpha.dev.main','alpha.dev.other','beta-private.dev.main','gamma-private.dev.main'):
            record(self.db,Report(Outcome.SUCCESS,at,at),target=target)

    def initialize(self,a=64,b=777):
        proc=subprocess.run([sys.executable,'-B','-m','apps.api.scope_budget_registry','init',
            str(self.db),str(self.root),'--allocation',f'alpha:dev:{a}','--allocation',f'beta-private:dev:{b}'],
            capture_output=True,text=True,timeout=6)
        self.assertEqual(proc.returncode,0,proc.stderr+proc.stdout)
        self.registry=json.loads((self.root/'registry.json').read_text())

    def ledger(self,project):
        binding=next(x for x in self.registry['bindings'] if x['project_id']==project)
        return SQLiteBudget(self.root/f'{project}.dev'/'budget.sqlite',binding['cap'],
                            ownership=(project,'dev',self.registry['registry_id']),expected_identity=binding['identity'])

    def args(self,command,project='alpha',root=None,legacy=False,db=None):
        args=[sys.executable,'-B','-m','apps.api.synthetic_monitor',command,str(db or self.db),
              '--project',project,'--environment','dev']
        if not legacy: args+=['--budget-root',str(root if root is not None else self.root)]
        return args

    def cli(self,project='alpha',root=None,legacy=False,db=None):
        proc=subprocess.run(self.args('scope-status',project,root,legacy,db),
                            capture_output=True,text=True,timeout=6)
        self.assertEqual(proc.returncode,0,proc.stderr+proc.stdout)
        self.assertEqual(proc.stderr,'')
        return json.loads(proc.stdout)

    @contextmanager
    def server(self,project='alpha',root=None,legacy=False):
        proc=subprocess.Popen(self.args('serve-scope',project,root,legacy)+['--port','0'],
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        output=Queue()
        Thread(target=lambda: output.put(proc.stdout.readline()),daemon=True).start()
        try:
            try: line=output.get(timeout=8)
            except Empty: self.fail('server readiness timeout')
            found=re.search(r'http://127\.0\.0\.1:(\d+)/',line)
            self.assertIsNotNone(found,line or 'no server startup')
            yield int(found[1])
        finally:
            proc.terminate()
            try: proc.communicate(timeout=5)
            except subprocess.TimeoutExpired: proc.kill();proc.communicate(timeout=5)

    def fetch(self,port,path='/',method='GET',headers=None):
        with closing(HTTPConnection('127.0.0.1',port,timeout=4)) as conn:
            conn.request(method,path,headers=headers or {})
            with conn.getresponse() as resp:
                return resp.status,{k.lower():v for k,v in resp.getheaders()},resp.read()

    def evidence(self):
        result={}
        for path in sorted(self.top.rglob('*')):
            st=path.lstat()
            value=os.readlink(path) if path.is_symlink() else sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            result[str(path.relative_to(self.top))]=(st.st_mode,st.st_ino,st.st_mtime_ns,st.st_size,value)
        return result

    def check_view(self,port,project='alpha',state='assigned',budget=None,root=None,legacy=False):
        res,h,body=self.fetch(port,'/status.json')
        self.assertEqual(res,200,body)
        self.assertEqual(h.get('cache-control'),'no-store')
        self.assertIn("default-src 'none'",h.get('content-security-policy',''))
        data=json.loads(body)
        self.assertEqual(set(data),KEYS if legacy else KEYS|{'ai_budget'})
        self.assertEqual(data['scope'],{'project_id':project,'environment_id':'dev'})
        self.assertTrue(data['targets'])
        if not legacy:
            self.assertEqual(data['ai_budget'],{'synthetic':True,'unit':'fictional_credits','state':state,'budget':budget})
        cli=self.cli(project,root,legacy)
        data.pop('evaluated_at');cli.pop('evaluated_at')
        # The selected monitoring target may cross the freshness threshold between reads.
        self.assertEqual(data,cli)
        res,h,page=self.fetch(port)
        self.assertEqual(res,200,page)
        self.assertEqual(h.get('cache-control'),'no-store')
        parser=CreditHTML();parser.feed(page.decode())
        if legacy or state!='assigned': self.assertEqual(parser.credits,{})
        else:
            self.assertEqual(set(parser.credits),set(CREDITS))
            for key,value in budget.items():
                self.assertIn(str(value),parser.credits[key],f'{key}: {parser.credits[key]}')
        if not legacy:
            self.assertIn(state.encode(),page)
            self.assertNotIn(b'<script',page.lower())
        hidden={'alpha','beta-private','gamma-private'}-{project}
        private=[str(self.top),'registry_id','identity','scope_sha256','budget.sqlite',*hidden]
        if hasattr(self,'registry'):
            private += [self.registry['registry_id'],*[x['identity'] for x in self.registry['bindings']]]
        for marker in private:
            self.assertNotIn(marker.encode(),body)
            self.assertNotIn(marker.encode(),page)
        return data

    def test_legacy_semantic_html_and_cli_opt_in(self):
        payload={'scope':{'project_id':'alpha','environment_id':'dev'},'evaluated_at':'2026-01-01T00:00:00+00:00','registry':{},'targets':[],'history':[],'events':[],'incidents':[]}
        # P6 intentionally updates the HTML presentation. The legacy no-budget
        # contract, fixed scope and existing JSON/CLI parity must not change.
        page=scoped_dashboard_html(payload)
        parser=CreditHTML(); parser.feed(page)
        self.assertEqual(parser.credits,{})
        self.assertNotIn('data-budget-state=',page)
        self.assertNotIn('合成AI予算',page)
        for label in ('alpha','dev','現在','判定','異常'):
            self.assertIn(label,page)
        self.assertNotIn('<script',page.lower())
        self.initialize()
        before=self.evidence()
        with self.server(legacy=True) as port: self.check_view(port,legacy=True)
        self.assertEqual(self.evidence(),before)

    def test_assigned_scope_isolation_and_readonly(self):
        self.initialize()
        a=self.ledger('alpha')
        a.finish(a.reserve('fast'),200,SUCCESS)
        a.finish(a.reserve('fast'),504,TIMEOUT)
        a.reserve('fast')
        before=self.evidence()
        expected=dict(zip(CREDITS,(64,3,16,16,29)))
        with self.server() as port:
            data=self.check_view(port,budget=expected)
            self.assertEqual(len(data['targets']),2)
        with self.server('beta-private') as port:
            self.check_view(port,'beta-private',budget=dict(zip(CREDITS,(777,0,0,0,777))))
        with self.server('gamma-private') as port:
            self.check_view(port,'gamma-private',state='unassigned')
        self.assertEqual(self.evidence(),before)

    def test_zero_cap_is_assigned_not_unknown(self):
        self.initialize(a=0)
        before=self.evidence()
        with self.server() as port: self.check_view(port,budget=dict.fromkeys(CREDITS,0))
        self.assertEqual(self.evidence(),before)

    def test_exhaustion_and_live_reload(self):
        self.initialize(a=32)
        with self.server() as port:
            initial=self.evidence()
            self.check_view(port,budget=dict(zip(CREDITS,(32,0,0,0,32))))
            self.assertEqual(self.evidence(),initial)
            a=self.ledger('alpha')
            a.finish(a.reserve('fast'),504,TIMEOUT)
            a.reserve('fast')
            exhausted=self.evidence()
            self.check_view(port,budget=dict(zip(CREDITS,(32,0,16,16,0))))
            self.assertEqual(self.evidence(),exhausted)

    def test_missing_partial_and_overlap_budget_root_unknown(self):
        missing=self.root
        partial=self.top/'partial';partial.mkdir(mode=0o700);(partial/'keep').write_text('sentinel')
        for root in (missing,partial,self.db,self.top):
            with self.subTest(root=root):
                before=self.evidence()
                with self.server(root=root) as port: self.check_view(port,root=root,state='unknown')
                self.assertEqual(self.evidence(),before)

    def test_other_scope_corruption_and_recovery_unknown(self):
        self.initialize()
        ledger=self.root/'beta-private.dev'/'budget.sqlite'
        saved=ledger.read_bytes()
        with self.server() as port:
            ledger.write_bytes(b'CONFIDENTIAL-SENTINEL-OTHER')
            before=self.evidence()
            self.check_view(port,state='unknown')
            self.assertNotIn(b'CONFIDENTIAL-SENTINEL-OTHER',self.fetch(port,'/status.json')[2])
            self.assertEqual(self.evidence(),before)
            ledger.write_bytes(saved)
            healed=self.evidence()
            self.check_view(port,budget=dict(zip(CREDITS,(64,0,0,0,64))))
            self.assertEqual(self.evidence(),healed)
            source=self.top/'old';ledger.rename(source);shutil.copyfile(source,ledger);ledger.chmod(0o600)
            before=self.evidence()
            self.check_view(port,state='unknown')
            self.assertEqual(self.evidence(),before)

    def test_symlink_extra_entry_and_permissions(self):
        self.initialize()
        link=self.top/'alias';link.symlink_to(self.root,target_is_directory=True)
        before=self.evidence()
        with self.server(root=link) as port: self.check_view(port,root=link,state='unknown')
        self.assertEqual(self.evidence(),before)
        marker=self.root/'extra';marker.write_text('leave intact')
        before=self.evidence()
        with self.server() as port: self.check_view(port,state='unknown')
        self.assertEqual(self.evidence(),before)
        marker.unlink();self.root.chmod(0o755)
        before=self.evidence()
        with self.server() as port: self.check_view(port,state='unknown')
        self.assertEqual(self.evidence(),before)

    def test_monitor_corrupt_still_503_not_budget_unknown(self):
        self.initialize()
        with self.server() as port:
            self.db.write_bytes(b'CONFIDENTIAL-MONITOR-MARKER')
            before=self.evidence()
            code,_,body=self.fetch(port,'/status.json')
            self.assertEqual(code,503)
            self.assertEqual(json.loads(body),{'error':'history_unavailable'})
            code,_,body=self.fetch(port)
            self.assertEqual(code,503)
            self.assertNotIn(b'CONFIDENTIAL-MONITOR-MARKER',body)
            proc=subprocess.run(self.args('scope-status'),capture_output=True,text=True,timeout=5)
            self.assertNotEqual(proc.returncode,0)
            self.assertEqual(self.evidence(),before)

    def test_invalid_scope_flag_path_host_method(self):
        self.initialize()
        before=self.evidence()
        for cmd in ('scope-status','serve-scope'):
            p=subprocess.run(self.args(cmd,'absent-scope'),capture_output=True,text=True,timeout=5)
            self.assertNotEqual(p.returncode,0)
            self.assertNotIn('http://127.0.0.1:',p.stdout)
        p=subprocess.run([sys.executable,'-B','-m','apps.api.synthetic_monitor','status',str(self.db),
                          '--budget-root',str(self.root)],capture_output=True,text=True,timeout=5)
        self.assertEqual(p.returncode,2)
        with self.server() as port:
            for path,method,h in (('/status.json?project=beta-private','GET',{}),
                ('/status.json?budget-root=other','GET',{}),('/budget','GET',{}),
                ('/status.json','GET',{'Host':'example.invalid'}),('/','POST',{})):
                status,_,body=self.fetch(port,path,method,h)
                self.assertEqual(status,404)
                self.assertNotIn(b'beta-private',body)
        self.assertEqual(self.evidence(),before)


if __name__=='__main__': unittest.main(verbosity=2)
