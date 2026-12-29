"""Independent P3 acceptance via subprocess; only synthetic isolated fixtures."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

from apps.api.observation_history import create_history

MODULE = 'apps.api.scoped_recovery_preflight'
KEYS = {'synthetic', 'unit', 'state', 'budget', 'resume_allowed'}
CREDITS = {'limit_credits': 32, 'spent_credits': 16, 'reserved_credits': 0,
           'uncertain_credits': 16, 'available_credits': 0}


class RecoveryAcceptance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='cf-independent-recovery-')
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name)
        self.monitor = self.top / 'monitor.sqlite'
        self.root = self.top / 'registry'
        self.state = self.top / 'alpha-selection'
        self.other_state = self.top / 'beta-selection'
        self.pinfile = self.top / 'checkpoint.json'
        create_history(self.monitor, manifest={'version': 1, 'services': [
            {'project_id': p, 'environment_id': 'dev', 'local_service_id': 'http', 'fixture': 'primary'}
            for p in ('alpha', 'beta')]})
        self.monitor.chmod(0o600)
        self.ok(self.call('apps.api.scope_budget_registry', 'init', self.monitor, self.root,
                          '--allocation', 'alpha:dev:32', '--allocation', 'beta:dev:48'))
        for p, cap, state in [('alpha', 32, self.state), ('beta', 48, self.other_state)]:
            self.managed('init', p, state, self.profile(p+'-success', cap, 'success'))
        self.managed('run-managed', 'alpha', self.state)
        self.managed('promote', 'alpha', self.state, self.profile('timeout', 32, 'timeout'))
        self.managed('run-managed', 'alpha', self.state)
        self.managed('rollback', 'alpha', self.state)
        self.assertEqual(self.budget('alpha'), CREDITS)
        self.assertEqual(self.budget('beta')['available_credits'], 48)
        baseline = self.snapshot()
        result = self.call(MODULE, 'checkpoint', *self.live_args())
        self.ok(result)
        self.assertEqual(self.snapshot(), baseline)
        self.raw = result.stdout
        self.assertTrue(self.raw.endswith(b'\n'))
        self.pin = self.save(self.raw)
        self.backup = self.top / 'backup'
        self.backup.mkdir(mode=0o700)
        shutil.copy2(self.monitor, self.backup / 'monitor.sqlite')
        shutil.copytree(self.root, self.backup / 'budget')
        shutil.copytree(self.state, self.backup / 'selection')

    def call(self, module, *args):
        return subprocess.run([sys.executable, '-B', '-m', module, *map(str, args)],
                              capture_output=True, timeout=30)

    def ok(self, r):
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr))
        return json.loads(r.stdout)

    def profile(self, name, cap, scenario):
        p = self.top / (name + '.json')
        p.write_text(json.dumps({'version': 1, 'scenario': scenario,
                                 'budget_credits': cap, 'requests': ['fast']}))
        return p

    def live_args(self, project='alpha', monitor=None, root=None, state=None):
        return ('--monitor-db', monitor or self.monitor, '--budget-root', root or self.root,
                '--state-dir', state or self.state, '--project', project, '--environment', 'dev')

    def managed(self, action, project, state, profile=None):
        args = self.live_args(project=project, state=state)
        if profile is not None:
            args += ('--profile', profile)
        return self.ok(self.call('apps.api.scoped_ai_rehearsal', action, *args))

    def budget(self, project):
        return self.ok(self.call('apps.api.scope_budget_registry', 'status', self.monitor,
                                 self.root, '--project', project, '--environment', 'dev'))['budget']

    def save(self, raw):
        self.pinfile.write_bytes(raw)
        self.pinfile.chmod(0o600)
        return hashlib.sha256(raw).hexdigest()

    def snapshot(self):
        entries = {}
        for p in [self.top, *sorted(self.top.rglob('*'))]:
            st = p.lstat()
            data = (hashlib.sha256(p.read_bytes()).hexdigest() if stat.S_ISREG(st.st_mode)
                    else os.readlink(p) if stat.S_ISLNK(st.st_mode) else None)
            entries[str(p.relative_to(self.top))] = (data, st.st_mode, st.st_ino, st.st_dev,
                                                    st.st_mtime_ns, st.st_size, st.st_nlink)
        return entries

    def verify(self, action, *, expected='blocked', pin=None, project='alpha', **kw):
        args = (self.live_args(project=project, **kw) if action == 'verify-live' else
                ('--backup-root', self.backup, '--project', project, '--environment', 'dev'))
        before = self.snapshot()
        r = self.call(MODULE, action, *args, '--checkpoint', self.pinfile,
                      '--expected-sha256', self.pin if pin is None else pin)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(r.returncode == 0, expected != 'blocked', (r.stdout, r.stderr))
        value = json.loads(r.stdout)
        self.assertEqual(set(value), KEYS)
        self.assertIs(value['synthetic'], True)
        self.assertEqual(value['unit'], 'fictional_credits')
        self.assertEqual(value['state'], expected)
        self.assertIs(value['resume_allowed'], False)
        self.assertEqual(value['budget'], CREDITS if expected == 'checkpoint_matched' else None)
        for term in (str(self.top).encode(), b'alpha', b'beta', b'identity', b'Traceback', b'budget.sqlite'):
            self.assertNotIn(term, r.stdout+r.stderr)
        return value

    def test_live_exact_and_backup_are_distinct(self):
        self.verify('verify-live', expected='checkpoint_matched')
        self.verify('verify-backup', expected='backup_integrity_matched')
        self.assertEqual(self.budget('alpha'), CREDITS)
        self.assertEqual(self.budget('beta')['available_credits'], 48)

    def test_copy_is_not_original_and_backup_without_originals(self):
        self.verify('verify-live', monitor=self.backup/'monitor.sqlite',
                    root=self.backup/'budget', state=self.backup/'selection')
        shutil.rmtree(self.root)
        shutil.rmtree(self.state)
        self.monitor.unlink()
        self.verify('verify-live')
        self.verify('verify-backup', expected='backup_integrity_matched')

    def test_wrong_pin_scope_and_malformed_pin(self):
        self.verify('verify-live', pin='0'*64)
        self.verify('verify-backup', project='beta')
        self.verify('verify-live', project='beta', state=self.other_state)
        self.verify('verify-backup', pin='invalid')

    def test_old_checkpoint_after_other_ledger_changed(self):
        self.managed('run-managed', 'beta', self.other_state)
        self.assertEqual(self.budget('beta')['spent_credits'], 16)
        self.assertEqual(self.budget('alpha'), CREDITS)
        self.verify('verify-live')
        # Old matching copy is integrity evidence, not a freshness or resume result.
        self.verify('verify-backup', expected='backup_integrity_matched')

    def test_checkpoint_structure_rejects_recomputed_pin(self):
        data = json.loads(self.raw)
        bad = [b'{"version":1,"version":1}\n', self.raw.rstrip(b'\n'),
               json.dumps({**data, 'extra': 42}, sort_keys=True, separators=(',', ':')).encode()+b'\n',
               json.dumps(data, indent=2).encode()+b'\n']
        for raw in bad:
            with self.subTest(raw=raw[:40]):
                self.verify('verify-backup', pin=self.save(raw))
        self.save(self.raw)

    def test_mutated_ledger_and_missing_extra(self):
        p = self.backup/'budget'/'beta.dev'/'budget.sqlite'
        original = p.read_bytes()
        p.write_bytes(original[:-1]+bytes([original[-1]^1]))
        self.verify('verify-backup')
        p.write_bytes(original)
        extra = self.backup/'unexpected'
        extra.write_bytes(b'x')
        self.verify('verify-backup')
        extra.unlink()
        p.unlink()
        self.verify('verify-backup')

    def test_swap_other_scope(self):
        a = self.backup/'budget'/'alpha.dev'/'budget.sqlite'
        b = self.backup/'budget'/'beta.dev'/'budget.sqlite'
        x, y = a.read_bytes(), b.read_bytes()
        a.write_bytes(y); b.write_bytes(x)
        self.verify('verify-backup')

    def test_backup_symlink_hardlink_mode_and_sidecars(self):
        p = self.backup/'budget'/'alpha.dev'/'budget.sqlite'
        orig = self.top/'moved.sqlite'
        p.rename(orig); p.symlink_to(orig)
        self.verify('verify-backup')
        p.unlink(); os.link(orig, p)
        self.verify('verify-backup')
        p.unlink(); orig.rename(p)
        p.chmod(0o644)
        self.verify('verify-backup')
        p.chmod(0o600)
        for suffix in ('-wal', '-shm', '-journal'):
            q = Path(str(p)+suffix); q.write_bytes(b'x')
            self.verify('verify-backup'); q.unlink()

    def test_corrupt_live_selection_and_unrelated_ledger(self):
        p = self.state/'selection.json'; original = p.read_bytes()
        p.write_bytes(b'{}')
        self.verify('verify-live')
        p.write_bytes(original)
        self.verify('verify-live', expected='checkpoint_matched')
        p = self.root/'beta.dev'/'budget.sqlite'; p.write_bytes(b'corrupt')
        self.verify('verify-live')

    def test_checkpoint_unsafe_file(self):
        self.pinfile.chmod(0o644)
        self.verify('verify-live')
        self.pinfile.chmod(0o600)
        os.link(self.pinfile, self.top/'pin-alias')
        self.verify('verify-backup')

    def test_checkpoint_private_schema_tamper(self):
        data = json.loads(self.raw)
        row = data['files']['ledgers'][0]
        row['budget']['spent_credits'] += 1
        raw = json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()+b'\n'
        self.verify('verify-backup', pin=self.save(raw))

    def test_binding_ledger_numeric_types_are_strict(self):
        for key in ('cap', 'dev', 'ino'):
            with self.subTest(key=key):
                data = json.loads(self.raw)
                ledger = data['binding']['ledger']
                ledger[key] = float(ledger[key])
                raw = json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()+b'\n'
                self.verify('verify-backup', pin=self.save(raw))

    def test_oversized_live_ledger_rejected_before_logical_read(self):
        from unittest.mock import patch
        from apps.api import scoped_recovery_preflight as preflight
        path = self.root / 'beta.dev' / 'budget.sqlite'
        with path.open('r+b') as handle:
            handle.truncate(preflight.MAX_FILE + 1)
        size = path.stat().st_size
        with patch.object(preflight.m, '_snapshot', side_effect=AssertionError('logical read reached')) as logical:
            with self.assertRaises(ValueError):
                preflight.checkpoint(self.monitor, self.root, self.state, ('alpha', 'dev'))
            logical.assert_not_called()
        self.assertEqual(path.stat().st_size, size)

    def test_no_pin_is_generic_failure(self):
        before = self.snapshot()
        r = self.call(MODULE, 'verify-backup', '--backup-root', self.backup,
                      '--project', 'alpha', '--environment', 'dev', '--checkpoint', self.pinfile)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn(str(self.top).encode(), r.stdout+r.stderr)
        self.assertEqual(self.snapshot(), before)


if __name__ == '__main__':
    unittest.main()
