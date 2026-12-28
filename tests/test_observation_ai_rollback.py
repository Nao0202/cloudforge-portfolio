"""Independent acceptance checks of profile selection, ledger preservation and rollback."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from apps.api.ai_budget_store import SQLiteBudget
from apps.api import ai_rehearsal

REPO = Path(__file__).resolve().parents[1]
GOOD = {"version": 1, "scenario": "success", "budget_credits": 48,
        "requests": ["fast"]}
BAD = {**GOOD, "scenario": "timeout"}


class RollbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.ledger = self.state / "budget.sqlite"
        self.selector = self.state / "selection.json"
        self.good = self.profile("good.json", GOOD)
        self.bad = self.profile("bad.json", BAD)
        self.entry = [sys.executable, "-B", "-m", "apps.api.ai_rehearsal"]
        self.cwd = REPO

    def profile(self, name, data):
        p = self.root / name
        p.write_text(json.dumps(data))
        p.chmod(0o600)
        return p

    def call(self, action, profile=None, ok=True, state=None):
        cmd = [*self.entry, action, "--state-dir", str(state or self.state)]
        if profile is not None:
            cmd.extend(["--profile", str(profile)])
        r = subprocess.run(cmd, cwd=self.cwd, capture_output=True, text=True,
                           timeout=15)
        self.assertEqual(r.returncode == 0, ok, r.stderr)
        self.assertNotIn(str(self.root), r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        if ok:
            report = json.loads(r.stdout)
            self.assertIsInstance(report, dict)
            return report
        self.assertEqual(r.stdout, "")
        return r

    def start(self):
        initial = self.call("init", self.good)
        self.call("promote", self.good)
        self.assertEqual(self.selector.stat().st_mode & 0o777, 0o600)
        return initial["profile_sha256"]

    def identity(self):
        with sqlite3.connect(self.ledger.as_uri() + "?mode=ro", uri=True) as db:
            meta = db.execute("select * from meta").fetchall()
        st = self.ledger.stat()
        return st.st_dev, st.st_ino, meta

    def snapshot(self):
        return SQLiteBudget(self.ledger, 48).snapshot()

    def unchanged(self, action, profile=None):
        before = self.ledger.read_bytes()
        selector = self.selector.read_bytes()
        self.call(action, profile, ok=False)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertEqual(self.selector.read_bytes(), selector)

    def lifecycle(self):
        good_digest = self.start()
        ident = self.identity()
        first = self.call("run-managed")
        self.assertEqual(first["profile_sha256"], good_digest)
        self.assertEqual([d["http_status"] for d in first["decisions"]], [200])
        self.assertEqual(first["budget_after"]["spent_credits"], 16)
        before = self.snapshot()
        promoted = self.call("promote", self.bad)
        self.assertEqual(promoted["budget_before"], promoted["budget_after"])
        self.assertEqual(promoted["synthetic_upstream_calls"], 0)
        self.assertEqual(promoted["previous_profile_sha256"], good_digest)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.identity(), ident)
        bad = self.call("run-managed")
        self.assertNotEqual(bad["profile_sha256"], good_digest)
        self.assertEqual([d["http_status"] for d in bad["decisions"]], [504])
        self.assertEqual(bad["budget_after"]["uncertain_credits"],16)
        before = self.snapshot()
        rolled = self.call("rollback")
        self.assertEqual(rolled["budget_before"], rolled["budget_after"])
        self.assertEqual(rolled["synthetic_upstream_calls"], 0)
        self.assertEqual(rolled["profile_sha256"], good_digest)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.identity(), ident)
        third = self.call("run-managed")
        self.assertEqual(third["profile_sha256"], good_digest)
        self.assertEqual(third["budget_before"], before)
        self.assertEqual([d["http_status"] for d in third["decisions"]], [200])
        self.assertEqual(third["budget_after"]["spent_credits"],32)
        self.assertEqual(third["budget_after"]["uncertain_credits"],16)
        self.assertEqual(third["budget_after"]["available_credits"],0)
        self.call("rollback") # Swap back to a known revision, no credit refund.
        denied = self.call("run-managed")
        self.assertEqual(denied["synthetic_upstream_calls"],0)
        self.assertEqual(denied["decisions"][0]["outcome"],"budget_exceeded")
        self.assertEqual(self.identity(), ident)

    def test_separate_process_lifecycle(self):
        self.lifecycle()

    def test_zipapp_lifecycle_unrelated_working_directory(self):
        pyz = self.root / "rehearsal.pyz"
        r = subprocess.run([sys.executable, "-B", "-m", "scripts.build_ai_rehearsal",
                            "--source-root", str(REPO), "--output", str(pyz)],
                           cwd=REPO, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.cwd = self.root / "unrelated"
        self.cwd.mkdir()
        self.entry = [sys.executable, "-I", "-B", str(pyz)]
        self.lifecycle()

    def test_missing_ledger_and_selector_fail_closed(self):
        self.call("promote", self.good, ok=False)
        self.call("run-managed", ok=False)
        self.call("rollback", ok=False)
        self.assertEqual(list(self.state.iterdir()), [])
        self.call("init", self.good)
        before = self.ledger.read_bytes()
        self.call("run-managed", ok=False)
        self.call("rollback", ok=False)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertFalse(self.selector.exists())

    def test_no_previous_duplicate_and_legacy_bypass(self):
        self.start()
        self.unchanged("rollback")
        self.unchanged("promote", self.good)
        self.unchanged("run", self.bad)
        self.unchanged("init", self.good)
        self.assertEqual(self.call("run-managed")["decisions"][0]["http_status"],200)

    def test_invalid_profile_or_cap_never_replaces_active(self):
        self.start()
        for i, data in enumerate(({**GOOD, "budget_credits":49},
                                  {**GOOD, "scenario":"external"},
                                  {**GOOD, "requests":[]},
                                  {**GOOD, "outside":"example.test"})):
            with self.subTest(i=i):
                self.unchanged("promote", self.profile("invalid.json", data))
        # Normalization must recognize logically identical profiles.
        reordered = self.root / "reordered.json"
        reordered.write_text(json.dumps(GOOD, sort_keys=True, indent=4))
        reordered.chmod(0o600)
        self.unchanged("promote", reordered)
        self.assertEqual(self.call("run-managed")["decisions"][0]["http_status"],200)

    def test_malformed_selector_and_digest_mismatch(self):
        self.start()
        self.call("promote", self.bad)
        original = self.selector.read_bytes()
        parsed = json.loads(original)
        # Locate one digest without coupling to implementation field names.
        digest = ai_rehearsal.Profile.load(self.good).digest()
        self.assertIn(digest.encode(), original)
        corrupt = original.replace(digest.encode(), b"0"*64, 1)
        for content in (b"{", b'{"version":1,"version":1}', corrupt,
                        json.dumps({**parsed,"extra":True}).encode(), b"x"*20000):
            self.selector.write_bytes(content)
            self.unchanged("run-managed")
            self.unchanged("rollback")
            self.unchanged("promote", self.good)
        self.selector.write_bytes(original)
        self.assertEqual(self.call("run-managed")["decisions"][0]["http_status"],504)

    def test_selector_and_profile_permissions_links(self):
        self.start()
        original = self.selector.read_bytes()
        self.selector.chmod(0o644)
        self.unchanged("run-managed")
        self.unchanged("rollback")
        self.selector.chmod(0o600)
        outside = self.root / "selector-copy"
        outside.write_bytes(original)
        outside.chmod(0o600)
        self.selector.unlink()
        self.selector.symlink_to(outside)
        self.unchanged("run-managed")
        self.unchanged("promote", self.bad)
        self.assertEqual(outside.read_bytes(), original)
        self.selector.unlink()
        os.link(outside, self.selector)
        self.unchanged("run-managed")
        self.selector.unlink()
        self.selector.write_bytes(original)
        self.selector.chmod(0o600)
        self.bad.chmod(0o644)
        self.unchanged("promote", self.bad)
        self.bad.chmod(0o600)
        badlink = self.root / "bad-link.json"
        badlink.symlink_to(self.bad)
        self.unchanged("promote", badlink)
        self.assertEqual(self.bad.read_text(),json.dumps(BAD))

    def test_missing_corrupt_replaced_ledger_fails_no_recreation(self):
        self.start()
        original = self.ledger.read_bytes()
        ident = self.identity()
        selector = self.selector.read_bytes()
        self.ledger.rename(self.root / "old-ledger")
        self.call("run-managed", ok=False)
        self.call("rollback", ok=False)
        self.call("promote", self.bad, ok=False)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.selector.read_bytes(), selector)
        self.ledger.write_bytes(b"not sqlite")
        self.ledger.chmod(0o600)
        self.unchanged("run-managed")
        self.ledger.unlink()
        self.ledger.write_bytes(original) # Same UUID and cap, different inode.
        self.ledger.chmod(0o600)
        self.assertNotEqual(self.identity(), ident)
        self.unchanged("run-managed")
        self.unchanged("promote", self.bad)
        self.ledger.unlink()
        SQLiteBudget(self.ledger, 48, create=True)
        self.unchanged("run-managed")
        self.unchanged("promote", self.bad)

    def test_pending_reservation_and_binding_tamper(self):
        self.start()
        ticket = SQLiteBudget(self.ledger,48).reserve("fast")
        self.assertIsNotNone(ticket)
        snapshot = self.snapshot()
        self.assertEqual(snapshot["reserved_credits"],16)
        self.call("promote", self.bad)
        self.call("rollback")
        self.assertEqual(self.snapshot(),snapshot)
        original = self.selector.read_bytes()
        for key, value in (("cap",47), ("dev",0), ("ino",0),
                           ("identity","0"*32)):
            with self.subTest(key=key):
                parsed = json.loads(original)
                parsed["ledger"][key] = value
                self.selector.write_text(json.dumps(parsed))
                self.unchanged("run-managed")
                self.unchanged("rollback")
        self.selector.write_bytes(original)
        self.assertEqual(self.snapshot(),snapshot)

    def test_tampered_selector_prevents_gateway_invocation(self):
        self.start()
        self.selector.write_text("{}")
        before = self.ledger.read_bytes()
        # Additional instrumentation of the entrypoint verifies it never opens
        # the synthetic gateway on a rejected selector.
        with patch.object(sys, "argv", ["ai_rehearsal", "run-managed", "--state-dir",
                                        str(self.state)]), patch.object(
                ai_rehearsal, "gateway_demo") as gateway:
            self.assertEqual(ai_rehearsal.main(),1)
            gateway.assert_not_called()
        self.assertEqual(self.ledger.read_bytes(),before)

    def test_state_and_ledger_links_rejected(self):
        self.start()
        alias = self.root / "alias"
        alias.symlink_to(self.state, target_is_directory=True)
        self.call("run-managed", ok=False, state=alias)
        self.ledger.chmod(0o644)
        self.unchanged("run-managed")
        self.ledger.chmod(0o600)
        target = self.root / "ledger-copy"
        self.ledger.rename(target)
        self.ledger.symlink_to(target)
        self.unchanged("run-managed")
        self.assertEqual(self.ledger.resolve(),target)


if __name__ == "__main__":
    unittest.main()
