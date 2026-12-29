"""Independent budget ownership acceptance: disposable private SQLite files only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from apps.api.ai_budget_store import SQLiteBudget, BudgetStorageError

BAD=(BudgetStorageError,ValueError)
SUCCESS={'attempts':1,'duration_ms':2,'status':'ok','usage':{'input_tokens':1,'output_tokens':1}}
UNKNOWN={'attempts':1,'duration_ms':3,'status':'timeout','usage':None}
REJECTED={'attempts':1,'duration_ms':1,'status':'rate_limited','usage':None}


class OwnershipAcceptance(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory(prefix='cf-budget-ownership-')
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'budget.sqlite3'
        self.owner=('alpha','dev',uuid4().hex)
        self.cap=64

    def create(self,path=None,ownership=None,cap=None):
        return SQLiteBudget(path or self.path,self.cap if cap is None else cap,create=True,
                            ownership=self.owner if ownership is None else ownership)

    def reopen(self,budget,path=None,ownership=None,cap=None):
        return SQLiteBudget(path or budget.path,self.cap if cap is None else cap,
                            ownership=self.owner if ownership is None else ownership,
                            expected_identity=budget.identity)

    def owner_summary(self,owner):
        return dict(zip(('project_id','environment_id','registry_id'),owner))

    def assert_rejected_operations(self,budget, ticket, path=None):
        path=path or budget.path
        before=path.read_bytes()
        for label,op in (('snapshot',budget.snapshot),('snapshot_readonly',budget.snapshot_readonly),
                         ('reserve',lambda:budget.reserve('fast')),
                         ('finish',lambda:budget.finish(ticket,200,SUCCESS))):
            with self.subTest(operation=label), self.assertRaises(BudgetStorageError):
                op()
            self.assertEqual(path.read_bytes(),before)

    def test_v1_interoperability_and_no_relabel(self):
        old=SQLiteBudget(self.path,64,create=True)
        ticket=old.reserve('fast')
        self.assertIsNotNone(ticket)
        old.finish(ticket,200,SUCCESS)
        before=self.path.read_bytes()
        snap=SQLiteBudget(self.path,64).snapshot()
        self.assertEqual(snap['spent_credits'],3)
        self.assertNotIn('ownership',snap)
        with self.assertRaises(BAD): self.reopen(old)
        with self.assertRaises(BAD): self.create()
        self.assertEqual(self.path.read_bytes(),before)
        with closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute('SELECT version FROM meta').fetchall(),[(1,)])
            self.assertEqual(c.execute("SELECT name FROM sqlite_master WHERE name='ownership'").fetchall(),[])

    def test_v2_strict_owner_validation_without_files(self):
        for invalid in [(),('alpha','dev'),('alpha','dev',uuid4().hex,'x'),
                        ['alpha','dev',uuid4().hex],{'project_id':'alpha'},
                        ('','dev',uuid4().hex),('a'*33,'dev',uuid4().hex),
                        ('Alpha','dev',uuid4().hex),('a/b','dev',uuid4().hex),
                        ('https://bad','dev',uuid4().hex),('alpha','../dev',uuid4().hex),
                        ('alpha','本番',uuid4().hex),(True,'dev',uuid4().hex),
                        ('alpha','dev','not-uuid'),('alpha','dev','F'*32),
                        ('alpha','dev','g'*32),('alpha','dev',True)]:
            with self.subTest(owner=invalid),self.assertRaises(BAD):
                self.create(ownership=invalid)
            self.assertFalse(self.path.exists())
        owner=('a','b'*32,uuid4().hex)
        budget=self.create(ownership=owner)
        self.assertEqual(budget.snapshot_readonly()['ownership'],self.owner_summary(owner))

    def test_v2_requires_pinned_scope_identity_cap(self):
        budget=self.create()
        before=self.path.read_bytes()
        correct=self.reopen(budget)
        self.assertEqual(correct.identity,budget.identity)
        self.assertEqual(correct.snapshot_readonly()['ownership'],self.owner_summary(self.owner))
        variants=({}, {'ownership':self.owner},
                  {'expected_identity':budget.identity},
                  {'ownership':('beta','dev',self.owner[2]),'expected_identity':budget.identity},
                  {'ownership':('alpha','prod',self.owner[2]),'expected_identity':budget.identity},
                  {'ownership':('alpha','dev',uuid4().hex),'expected_identity':budget.identity},
                  {'ownership':self.owner,'expected_identity':uuid4().hex},
                  {'ownership':self.owner,'expected_identity':budget.identity,'create':True})
        for kwargs in variants:
            with self.subTest(kwargs=kwargs),self.assertRaises(BAD):
                SQLiteBudget(self.path,64,**kwargs)
            self.assertEqual(self.path.read_bytes(),before)
        with self.assertRaises(BAD): self.reopen(budget,cap=65)
        self.assertEqual(self.path.read_bytes(),before)
        with closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute('SELECT version,identity,cap FROM meta').fetchall(),[(2,budget.identity,64)])
            self.assertEqual(c.execute('SELECT id,project_id,environment_id,registry_id FROM ownership').fetchall(),[(1,*self.owner)])

    def test_accounting_independent_scopes_restarts_and_foreign_ticket(self):
        a=self.create()
        b_owner=('alpha','prod',self.owner[2])
        c_owner=('beta','dev',self.owner[2])
        b=self.create(self.root/'prod.sqlite3',ownership=b_owner)
        c=self.create(self.root/'beta.sqlite3',ownership=c_owner)
        ticket=a.reserve('fast')
        for peer in (b,c):
            before=peer.path.read_bytes()
            with self.assertRaises((KeyError,BudgetStorageError)): peer.finish(ticket,200,SUCCESS)
            self.assertEqual(peer.path.read_bytes(),before)
            self.assertEqual(peer.snapshot_readonly()['available_credits'],64)
        a.finish(ticket,200,SUCCESS)
        with self.assertRaises(KeyError): a.finish(ticket,200,SUCCESS)
        a.finish(a.reserve('fast'),504,UNKNOWN)
        a.finish(a.reserve('fast'),429,REJECTED)
        resumed=self.reopen(a)
        s=resumed.snapshot_readonly()
        self.assertEqual((s['spent_credits'],s['reserved_credits'],s['uncertain_credits'],s['available_credits']),(3,0,16,45))
        self.assertEqual(s['models']['fast']['success'],1)
        self.assertEqual(s['models']['fast']['unknown'],1)
        self.assertEqual(s['models']['fast']['upstream_rejected'],1)
        self.assertEqual(self.reopen(b,ownership=b_owner).snapshot_readonly()['available_credits'],64)
        self.assertEqual(self.reopen(c,ownership=c_owner).snapshot_readonly()['available_credits'],64)

    def test_every_operation_rejects_owner_and_ledger_corruption(self):
        cases={
            'project':"UPDATE ownership SET project_id='beta'",
            'environment':"UPDATE ownership SET environment_id='prod'",
            'registry':"UPDATE ownership SET registry_id='00000000000000000000000000000000'",
            'duplicate_meta':"INSERT INTO meta SELECT * FROM meta",
            'duplicate_owner':"ALTER TABLE ownership RENAME TO duplicate_owner; CREATE TABLE ownership AS SELECT * FROM duplicate_owner; INSERT INTO ownership SELECT * FROM duplicate_owner; DROP TABLE duplicate_owner;",
            'missing_owner':"DELETE FROM ownership",
            'scope_table':"DROP TABLE ownership",
            'wrong_cap':"UPDATE meta SET cap=128",
            'identity':"UPDATE meta SET identity='11111111111111111111111111111111'",
            'version':"UPDATE meta SET version=3",
            'downgrade':"UPDATE meta SET version=1",
            'header_downgrade':"PRAGMA user_version=0",
            'denials':"UPDATE denied SET count=-1 WHERE model='fast'",
            'ticket_state':"UPDATE tickets SET state='unexpected'",
            'over_limit':"INSERT INTO tickets(id,model,state) VALUES('unexpected','quality','pending'); INSERT INTO tickets(id,model,state) VALUES('another','quality','pending')",
        }
        for name,sql in cases.items():
            with self.subTest(case=name):
                path=self.root/(name+'.sqlite3')
                budget=self.create(path)
                ticket=budget.reserve('fast')
                with closing(sqlite3.connect(path)) as conn,conn:
                    conn.executescript(sql)
                self.assert_rejected_operations(budget,ticket,path)
                before=path.read_bytes()
                with self.assertRaises(BudgetStorageError): self.reopen(budget,path)
                self.assertEqual(path.read_bytes(),before)

    def test_v1_rejects_residual_owner_table_and_view(self):
        for kind in ('TABLE','VIEW'):
            with self.subTest(kind=kind):
                path=self.root/(kind+'.sqlite3')
                budget=SQLiteBudget(path,64,create=True)
                with closing(sqlite3.connect(path)) as conn,conn:
                    conn.execute("CREATE TABLE ownership (id INTEGER)" if kind=='TABLE' else "CREATE VIEW ownership AS SELECT 1 AS id")
                before=path.read_bytes()
                with self.assertRaises(BudgetStorageError): SQLiteBudget(path,64)
                self.assertEqual(path.read_bytes(),before)

    def test_v2_regular_private_file_identity_hardlink_symlink_sidecar(self):
        budget=self.create(); ticket=budget.reserve('fast')
        original=self.path.read_bytes()
        # New handle and preexisting handle must fail on unexpected alias/permissions.
        link=self.root/'alias.sqlite3'; link.symlink_to(self.path)
        with self.assertRaises(BudgetStorageError): self.reopen(budget,link)
        self.assertEqual(self.path.read_bytes(),original)
        os.link(self.path,self.root/'hard.sqlite3')
        self.assert_rejected_operations(budget,ticket)
        with self.assertRaises(BudgetStorageError): self.reopen(budget)
        (self.root/'hard.sqlite3').unlink()
        self.path.chmod(0o644)
        self.assert_rejected_operations(budget,ticket)
        with self.assertRaises(BudgetStorageError): self.reopen(budget)
        self.path.chmod(0o600)
        for suffix in ('-wal','-shm','-journal'):
            with self.subTest(suffix=suffix):
                side=Path(str(self.path)+suffix); side.write_bytes(b'untrusted')
                self.assert_rejected_operations(budget,ticket)
                with self.assertRaises(BudgetStorageError): self.reopen(budget)
                self.assertEqual(side.read_bytes(),b'untrusted')
                side.unlink()
        other=self.root/'sub'; other.mkdir(mode=0o700)
        real=other/'ledger.sqlite3'
        real_budget=self.create(real)
        ancestor=self.root/'anc'; ancestor.symlink_to(other,target_is_directory=True)
        with self.assertRaises(BudgetStorageError): self.reopen(real_budget,ancestor/'ledger.sqlite3')
        self.assertEqual(self.path.read_bytes(),original)
        self.assertEqual(budget.snapshot_readonly()['reserved_credits'],16)

    def test_v2_replaced_file_same_bytes_is_not_same_open_handle(self):
        budget=self.create(); ticket=budget.reserve('fast')
        original=self.path.read_bytes()
        old=self.root/'moved.sqlite3'; self.path.rename(old)
        self.path.write_bytes(original); self.path.chmod(0o600)
        self.assert_rejected_operations(budget,ticket)
        self.assertEqual(old.read_bytes(),original)

    def test_scope_missing_corrupt_fifo_directory_fail_closed(self):
        expected=uuid4().hex
        for name in ('missing','corrupt','fifo','dir'):
            with self.subTest(name=name):
                path=self.root/name
                if name=='corrupt': path.write_bytes(b'not a ledger'); path.chmod(0o600)
                elif name=='fifo': os.mkfifo(path,0o600)
                elif name=='dir': path.mkdir(mode=0o700)
                with self.assertRaises(BudgetStorageError):
                    SQLiteBudget(path,64,ownership=self.owner,expected_identity=expected)
                if name=='missing': self.assertFalse(path.exists())
                elif name=='corrupt': self.assertEqual(path.read_bytes(),b'not a ledger')

    def test_readonly_open_and_snapshot_no_write_modes(self):
        a=self.create(); a.reserve('fast')
        before=self.path.read_bytes()
        stat_before=self.path.stat()
        actual=sqlite3.connect
        calls=[]
        def observe(*args,**kwargs):
            calls.append((args[0],kwargs))
            return actual(*args,**kwargs)
        with patch('apps.api.ai_budget_store.sqlite3.connect',side_effect=observe):
            ledger=self.reopen(a)
            self.assertEqual(ledger.snapshot_readonly()['reserved_credits'],16)
        self.assertTrue(calls)
        self.assertTrue(all('mode=ro' in uri and opts.get('uri') is True for uri,opts in calls),calls)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(self.path.stat().st_mtime_ns,stat_before.st_mtime_ns)
        self.assertEqual(set(self.root.iterdir()),{self.path})

    def test_parallel_reservation_never_exceeds_cap(self):
        budget=self.create(cap=32)
        peer=self.reopen(budget,cap=32)
        ready=Barrier(4)
        def operation(i):
            ready.wait(timeout=3)
            try: return (budget,peer)[i%2].reserve('fast')
            except BudgetStorageError: return None # Concurrent unsafe sidecar may fail closed.
        with ThreadPoolExecutor(max_workers=4) as pool: results=list(pool.map(operation,range(4)))
        admitted=[t for t in results if t is not None]
        self.assertGreaterEqual(len(admitted),1)
        self.assertLessEqual(len(admitted),2)
        after=self.reopen(budget,cap=32).snapshot_readonly()
        self.assertEqual(after['reserved_credits'],16*len(admitted))
        self.assertGreaterEqual(after['available_credits'],0)


    def test_partial_schema_markers_cannot_downgrade_or_relabel(self):
        # A separate SQLite header marker must bind version 2. Version 1
        # retains the historical zero header marker. Full owner-controlled
        # rewriting of every marker is explicitly outside this local contract.
        budget=self.create(self.root/'digest.sqlite3')
        legacy=SQLiteBudget(self.root/'legacy.sqlite3',64,create=True)
        for ledger,expected in ((budget,2),(legacy,0)):
            with self.subTest(marker=expected), closing(sqlite3.connect(ledger.path)) as c:
                self.assertEqual(c.execute('PRAGMA user_version').fetchone(),(expected,))

        for name,version,sql in (
            ('strip-owner',2,'DROP TABLE ownership; UPDATE meta SET version=1'),
            ('strip-marker',2,'PRAGMA user_version=0'),
            ('add-owner',1,'CREATE TABLE ownership(id INTEGER,project_id TEXT,environment_id TEXT,registry_id TEXT); UPDATE meta SET version=2'),
            ('add-marker',1,'PRAGMA user_version=2'),
        ):
            with self.subTest(name=name):
                path=self.root/(name+'.sqlite3')
                ledger=self.create(path) if version==2 else SQLiteBudget(path,64,create=True)
                with closing(sqlite3.connect(path)) as c,c:
                    c.executescript(sql)
                    if name=='add-owner':
                        c.execute('INSERT INTO ownership VALUES (1,?,?,?)',self.owner)
                before=path.read_bytes()
                with self.subTest(open_mode='legacy'), self.assertRaises(BudgetStorageError): SQLiteBudget(path,64)
                with self.subTest(open_mode='scoped'), self.assertRaises(BudgetStorageError): self.reopen(ledger,path)
                self.assertEqual(path.read_bytes(),before)

    def test_v2_rejects_parent_traversal_on_create_and_reopen(self):
        sub=self.root/'sub';sub.mkdir(mode=0o700)
        fresh=self.root/'fresh.sqlite3'
        lexical=sub/'..'/'fresh.sqlite3'
        with self.assertRaises(BAD): self.create(lexical)
        self.assertFalse(fresh.exists())
        budget=self.create()
        before=self.path.read_bytes()
        with self.assertRaises(BAD): self.reopen(budget,sub/'..'/self.path.name)
        self.assertEqual(self.path.read_bytes(),before)


if __name__=='__main__': unittest.main(verbosity=2)
