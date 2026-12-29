"""Independent subprocess acceptance, synthetic fixtures, no live API."""
import hashlib,json,os,shutil,subprocess,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import redirect_stdout,redirect_stderr
from http.client import HTTPException
import io
from apps.api.observation_history import create_history

class Independent(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(prefix="cf-scoped-managed-test-");self.addCleanup(t.cleanup);self.top=Path(t.name)
        self.monitor=self.top/"monitor.sqlite";self.registry=self.top/"registry"
        self.a=self.top/"a";self.b=self.top/"b"
        create_history(self.monitor,manifest={"version":1,"services":[{"project_id":p,"environment_id":"dev","local_service_id":"http","fixture":"primary"} for p in ("alpha","beta","unassigned")]})
        r=self.call("apps.api.scope_budget_registry","init",str(self.monitor),str(self.registry),"--allocation","alpha:dev:32","--allocation","beta:dev:32")
        self.assertEqual(r.returncode,0,r.stderr)
        self.p=self.profile("success",32,"success");self.t=self.profile("timeout",32,"timeout");self.bad=self.profile("success",64,"bad")
    def profile(self,scenario,cap,name):
        p=self.top/(name+".json");p.write_text(json.dumps({"version":1,"scenario":scenario,"budget_credits":cap,"requests":["fast"]}));return p
    def call(self,module,*args):
        return subprocess.run([sys.executable,"-B","-m",module,*map(str,args)],text=True,capture_output=True,timeout=15)
    def cli(self,action,profile=None,project="alpha",state=None,monitor=None,root=None):
        args=[action,"--monitor-db",str(monitor or self.monitor),"--budget-root",str(root or self.registry),"--state-dir",str(state or self.a),"--project",project,"--environment","dev"]
        if profile is not None:args+=["--profile",str(profile)]
        return self.call("apps.api.scoped_ai_rehearsal",*args)
    def ok(self,*args,**kw):
        r=self.cli(*args,**kw);self.assertEqual(r.returncode,0,r.stdout+" "+r.stderr);return json.loads(r.stdout)
    def snapshot(self):
        return {str(p.relative_to(self.top)):(hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None,p.lstat().st_mtime_ns,p.lstat().st_ino,p.lstat().st_mode) for p in self.top.rglob("*") if not p.is_symlink()}
    def refuse(self,*args,**kw):
        old=self.snapshot();r=self.cli(*args,**kw);self.assertNotEqual(r.returncode,0,r.stdout+r.stderr);self.assertEqual(self.snapshot(),old);self.assertNotIn(str(self.top),r.stdout+r.stderr)
    def budget(self,project):
        r=self.call("apps.api.scope_budget_registry","status",str(self.monitor),str(self.registry),"--project",project,"--environment","dev")
        self.assertEqual(r.returncode,0,r.stdout+r.stderr);return json.loads(r.stdout)["budget"]
    def both(self):
        self.ok("init",self.p);self.ok("init",self.p,project="beta",state=self.b)
    def test_isolation_restart_rollback_exhaustion(self):
        self.both();b=self.budget("beta")
        result=self.ok("run-managed");self.assertEqual(result["synthetic_upstream_calls"],1)
        self.assertEqual(self.budget("alpha")["spent_credits"],16);self.assertEqual(self.budget("beta"),b)
        self.ok("promote",self.t);result=self.ok("run-managed")
        self.assertEqual(result["synthetic_upstream_calls"],1);a=self.budget("alpha");self.assertEqual(a["uncertain_credits"],16)
        self.ok("rollback");self.assertEqual(self.budget("alpha"),a)
        result=self.ok("run-managed");self.assertEqual(result["synthetic_upstream_calls"],0)
        self.assertEqual(self.budget("alpha"),a);self.assertEqual(self.budget("beta"),b)
        self.ok("run-managed",project="beta",state=self.b);self.assertEqual(self.budget("beta")["spent_credits"],16)
    def test_no_previous_duplicate_or_wrong_cap(self):
        self.refuse("init",self.bad);self.ok("init",self.p)
        self.refuse("init",self.p);self.refuse("rollback");self.refuse("promote",self.p);self.refuse("promote",self.bad)
    def test_unknown_unassigned_no_state(self):
        for p in ("unknown","unassigned"):
            self.refuse("init",self.p,project=p);self.refuse("run-managed",project=p)
    def test_selection_scope_swap(self):
        self.both();shutil.copyfile(self.b/"selection.json",self.a/"selection.json")
        self.refuse("run-managed");self.refuse("promote",self.t)
    def test_unrelated_corrupt_ledger_blocks(self):
        self.both();(self.registry/"beta.dev"/"budget.sqlite").write_bytes(b"invalid");self.refuse("run-managed")
    def test_wrong_monitor_copy(self):
        self.both();copy=self.top/"copy.sqlite";shutil.copyfile(self.monitor,copy);self.refuse("run-managed",monitor=copy)
    def test_extra_state_entry_and_mode(self):
        self.both();extra=self.a/"extra";extra.write_bytes(b"x");self.refuse("run-managed");extra.unlink()
        selection=self.a/"selection.json";selection.chmod(0o644);self.refuse("run-managed")
    def test_tampered_selection_and_hardlink(self):
        self.both();p=self.a/"selection.json";raw=p.read_bytes();v=json.loads(raw);v["version"]=42;p.write_text(json.dumps(v));self.refuse("run-managed")
        p.write_bytes(raw);os.link(p,self.top/"link");self.refuse("run-managed")
    def test_generic_http_exception_does_not_leak(self):
        self.both()
        from apps.api import scoped_ai_rehearsal as scoped
        args=["run-managed","--monitor-db",str(self.monitor),"--budget-root",str(self.registry),"--state-dir",str(self.a),"--project","alpha","--environment","dev"]
        before=self.snapshot();out=io.StringIO();err=io.StringIO()
        with patch.object(scoped,"execute",side_effect=HTTPException("private sentinel "+str(self.top))),redirect_stdout(out),redirect_stderr(err):
            self.assertEqual(scoped.main(args),1)
        self.assertNotIn("private sentinel",out.getvalue()+err.getvalue());self.assertNotIn(str(self.top),out.getvalue()+err.getvalue())
        self.assertEqual(self.snapshot(),before)
    def test_revision_hash_and_symlink_refused(self):
        self.both();p=self.a/"selection.json";raw=p.read_bytes();v=json.loads(raw);v["active"]["sha256"]="0"*64
        p.write_text(json.dumps(v,sort_keys=True,separators=(",",":")));self.refuse("run-managed")
        p.write_bytes(raw);moved=self.top/"moved";p.rename(moved);p.symlink_to(moved)
        self.refuse("run-managed");self.assertEqual(moved.read_bytes(),raw);self.assertTrue(p.is_symlink())
    def test_ledger_swap_and_missing_selection_no_reset(self):
        self.both();a=self.registry/"alpha.dev"/"budget.sqlite";b=self.registry/"beta.dev"/"budget.sqlite"
        tmp=self.top/"tmp";a.rename(tmp);b.rename(a);tmp.rename(b);self.refuse("run-managed")
        (self.a/"selection.json").unlink();self.refuse("run-managed")
if __name__=="__main__":unittest.main()
