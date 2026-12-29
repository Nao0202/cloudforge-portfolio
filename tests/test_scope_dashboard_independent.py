"""Independent scoped Web UI acceptance; disposable SQLite and loopback only."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from queue import Queue, Empty
import json
import re
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from apps.api.observation import Outcome, Report
from apps.api.observation_history import create_history, record

KEYS = {'scope','evaluated_at','registry','targets','history','events','incidents'}


class ScopedWebAcceptance(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='cf-scope-web-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'fixture.sqlite3'
        self.now = datetime.now(timezone.utc)
        self.manifest = {'version': 1, 'services': [
            {'project_id':'alpha','environment_id':'dev','local_service_id':'http','fixture':'primary'},
            {'project_id':'alpha','environment_id':'prod','local_service_id':'http','fixture':'reference'},
            {'project_id':'third-hidden','environment_id':'dev','local_service_id':'http','fixture':'reference'},
        ]}
        self.targets = ('alpha.dev.http','alpha.prod.http','third-hidden.dev.http')

    def create(self):
        create_history(self.db, manifest=self.manifest)
        self.record(self.targets[0], Outcome.TIMEOUT, 4)
        self.record(self.targets[1], Outcome.HTTP_503, 4)
        self.record(self.targets[0], Outcome.SUCCESS, 2)
        self.record(self.targets[2], Outcome.SUCCESS)

    def record(self, target, outcome, age=0):
        at = self.now - timedelta(seconds=age)
        record(self.db, Report(outcome, at, at), target=target)

    def args(self, project='alpha', env='dev', path=None):
        return [sys.executable,'-B','-m','apps.api.synthetic_monitor','serve-scope',
                str(path or self.db),'--project',project,'--environment',env,'--port','0']

    @contextmanager
    def server(self, project='alpha', env='dev', path=None):
        proc = subprocess.Popen(self.args(project,env,path),stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,text=True)
        output=Queue()
        reader=Thread(target=lambda: output.put(proc.stdout.readline()),daemon=True)
        reader.start()
        try:
            try: line=output.get(timeout=8)
            except Empty: self.fail('server readiness timeout')
            m=re.search(r'http://127\.0\.0\.1:(\d+)/',line)
            self.assertIsNotNone(m, line or 'server did not advertise loopback')
            yield int(m[1])
        finally:
            proc.terminate()
            try: proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill(); proc.communicate(timeout=5)

    def request(self, port, path='/', method='GET', headers=None):
        with closing(HTTPConnection('127.0.0.1',port,timeout=3)) as conn:
            conn.request(method,path,headers=headers or {})
            with conn.getresponse() as resp:
                return resp.status,dict((k.lower(),v) for k,v in resp.getheaders()),resp.read()

    def raw(self, port, request):
        with closing(socket.create_connection(('127.0.0.1',port),timeout=3)) as sock:
            sock.sendall(request.encode('ascii'))
            chunks=[]
            while True:
                data=sock.recv(16384)
                if not data: break
                chunks.append(data)
        response=b''.join(chunks)
        m=re.match(rb'HTTP/1\.[01] (\d{3})',response)
        self.assertIsNotNone(m,response)
        return int(m[1]),response

    def assert_safe_headers(self, headers):
        self.assertEqual(headers.get('cache-control'),'no-store')
        self.assertEqual(headers.get('x-content-type-options'),'nosniff')
        self.assertIn("default-src 'none'",headers.get('content-security-policy',''))

    def clean_view(self, port, project, env, target, hidden):
        status, headers, body = self.request(port,'/status.json')
        self.assertEqual(status,200,body)
        self.assert_safe_headers(headers)
        self.assertEqual(headers['content-type'],'application/json; charset=utf-8')
        data=json.loads(body)
        self.assertEqual(set(data),KEYS)
        self.assertEqual(data['scope'],{'project_id':project,'environment_id':env})
        self.assertEqual(set(data['registry']),{'version','scopes'})
        self.assertEqual(data['registry']['scopes'],[{'project_id':project,'environment_id':env,
                                                    'local_service_id':'http','target':target}])
        for k in ('targets','history','events','incidents'):
            self.assertTrue(all(x['target']==target for x in data[k]),data)
        for identity in hidden:
            self.assertNotIn(identity.encode(),body)
        status, headers, page = self.request(port)
        self.assertEqual(status,200,page)
        self.assert_safe_headers(headers)
        self.assertEqual(headers['content-type'],'text/html; charset=utf-8')
        self.assertIn(target.encode(),page)
        for identity in hidden:
            self.assertNotIn(identity.encode(),page)
        self.assertNotIn(b'fixture-local',page)
        self.assertNotIn(b'manifest_sha256',page)
        self.assertNotIn(b'<script',page.lower())
        return data

    def test_v3_three_distinct_scope_cli_parity_readonly(self):
        self.create()
        before=self.db.read_bytes()
        for target in self.targets:
            with self.subTest(target=target):
                project,env,_=target.split('.')
                hidden=set(self.targets)-{target}
                with self.server(project,env) as port:
                    http=self.clean_view(port,project,env,target,hidden)
                    cli=subprocess.run([sys.executable,'-B','-m','apps.api.synthetic_monitor','scope-status',
                                        str(self.db),'--project',project,'--environment',env],
                                       text=True,capture_output=True,timeout=5,check=True)
                    expected=json.loads(cli.stdout)
                    http.pop('evaluated_at'); expected.pop('evaluated_at')
                    self.assertEqual(http,expected)
                    self.assertEqual(http['registry']['version'],3)
                    self.assertEqual(http['targets'][0]['state'],'DEGRADED' if env=='prod' else 'OK')
                    if project=='alpha':
                        self.assertEqual(len(http['incidents']),1)
                        self.assertEqual(http['incidents'][0]['response_observed_at'] is None,env=='prod')
                    else: self.assertFalse(http['events'] or http['incidents'])
        self.assertEqual(self.db.read_bytes(),before)

    def test_v2_legacy_scoped_and_stale(self):
        create_history(self.db,targets=('primary','reference'),scoped=True)
        self.record('primary',Outcome.SUCCESS,60)
        self.record('reference',Outcome.HTTP_503)
        before=self.db.read_bytes()
        with self.server('project-a','dev') as port:
            data=self.clean_view(port,'project-a','dev','primary',{'reference','project-b'})
            self.assertEqual(data['registry']['version'],2)
            self.assertEqual(data['targets'][0]['state'],'UNKNOWN')
            self.assertEqual(data['history'][0]['state'],'OK')
        self.assertEqual(self.db.read_bytes(),before)

    def test_invalid_startup_no_listen(self):
        self.create()
        for path,project,env in [(self.db,'unknown','dev'),(self.db,'alpha','unknown'),
                                 (self.root/'missing.sqlite3','alpha','dev')]:
            with self.subTest(project=project,env=env):
                r=subprocess.run(self.args(project,env,path),capture_output=True,text=True,timeout=5)
                self.assertNotEqual(r.returncode,0)
                self.assertNotIn('http://127.0.0.1:',r.stdout)
        for version in (0,1):
            p=self.root/f'old-{version}.sqlite3'; create_history(p)
            if version==0:
                with closing(sqlite3.connect(p)) as c,c:
                    c.executescript('DROP TABLE registry_services; DROP TABLE registry_hosts; PRAGMA user_version=0;')
            b=p.read_bytes()
            r=subprocess.run(self.args('project-a','dev',p),capture_output=True,text=True,timeout=5)
            self.assertNotEqual(r.returncode,0)
            self.assertNotIn('http://127.0.0.1:',r.stdout)
            self.assertEqual(p.read_bytes(),b)
        self.assertFalse((self.root/'missing.sqlite3').exists())

    def test_http_path_method_host_negative(self):
        self.create(); before=self.db.read_bytes()
        with self.server() as port:
            host=f'127.0.0.1:{port}'
            def raw(path, hostlines=None, method='GET'):
                lines='Host: '+host+'\r\n' if hostlines is None else hostlines
                return self.raw(port,f'{method} {path} HTTP/1.1\r\n{lines}Connection: close\r\n\r\n')
            for path in ('/status.json?scope=third-hidden','/?','/status.json#x','//status.json','//',
                         '/%73tatus.json','/status%2ejson','/../status.json',f'http://{host}/status.json','/other'):
                with self.subTest(path=path):
                    status,response=raw(path)
                    self.assertEqual(status,404,response)
                    self.assertNotIn(b'third-hidden',response)
            for headers in ('',f'Host: {host}\r\nHost: {host}\r\n',
                            'Host: localhost\r\n','Host: 127.0.0.1:1\r\n',
                            'Host: example.invalid\r\n',
                            f'Host: {host}\r\ninvalid\r\nHost: elsewhere\r\n'):
                with self.subTest(headers=headers):
                    status,response=raw('/status.json',headers)
                    self.assertEqual(status,404,response)
                    self.assertEqual(response.split(b'\r\n\r\n',1)[1],b'Not found')
                    self.assertNotIn(b'alpha.dev.http',response)
            for method in ('POST','HEAD'):
                status,response=raw('/status.json',method=method)
                self.assertGreaterEqual(status,400,response)
                self.assertNotIn(b'alpha.dev.http',response)
            self.assertEqual(self.request(port,'/status.json')[0],200)
        self.assertEqual(self.db.read_bytes(),before)

    def test_corruption_runtime_generic_503(self):
        self.create()
        with self.server() as port:
            self.assertEqual(self.request(port,'/status.json')[0],200)
            with closing(sqlite3.connect(self.db)) as c,c:
                c.execute("UPDATE registry_manifest SET sha256='bad'")
            before=self.db.read_bytes()
            for route in ('/','/status.json'):
                status,headers,body=self.request(port,route)
                self.assertEqual(status,503,body)
                self.assert_safe_headers(headers)
                for token in (b'alpha',b'third-hidden',b'fixture.sqlite3',b'registry_manifest',b'Traceback'):
                    self.assertNotIn(token,body)
            self.assertEqual(self.db.read_bytes(),before)

    def test_missing_runtime_generic_503_no_create(self):
        self.create()
        with self.server() as port:
            self.db.unlink()
            for route in ('/','/status.json'):
                status,headers,body=self.request(port,route)
                self.assertEqual(status,503,body)
                self.assert_safe_headers(headers)
                self.assertNotIn(str(self.db).encode(),body)
                self.assertNotIn(b'alpha',body)
                self.assertNotIn(b'third-hidden',body)
            self.assertFalse(self.db.exists())

    def test_scope_html_untrusted_db_text_cannot_be_markup(self):
        self.create()
        payload='<script>alert(1)</script>'
        with closing(sqlite3.connect(self.db)) as c,c:
            c.execute('UPDATE observations SET reason=? WHERE target=? AND state=?',(payload,self.targets[0],'OK'))
        before=self.db.read_bytes()
        with self.server() as port:
            status,headers,body=self.request(port)
            self.assertIn(status,(200,503))
            self.assert_safe_headers(headers)
            self.assertNotIn(payload.encode(),body)
            self.assertNotIn(b'<script',body.lower())
        self.assertEqual(self.db.read_bytes(),before)


if __name__=='__main__': unittest.main(verbosity=2)
