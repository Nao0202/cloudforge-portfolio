"""Integration tests for the public local environment entrypoint."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from apps.api.ai_rehearsal import Profile, RehearsalError

EXAMPLE = {"version": 1, "scenario": "recover", "budget_credits": 16,
           "requests": ["fast", "fast", "quality"]}


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.profile = self.root / "profile.json"
        self.profile.write_text(json.dumps(EXAMPLE))
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)

    def cli(self, action, ok=True):
        result = subprocess.run([sys.executable, "-B", "-m", "apps.api.ai_rehearsal",
                                 action, "--profile", str(self.profile),
                                 "--state-dir", str(self.state)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        self.assertNotIn(str(self.root), result.stdout + result.stderr)
        return json.loads(result.stdout) if ok else result

    def test_reproducible_init_run_restart(self):
        initial = self.cli("init")
        first = self.cli("run")
        again = self.cli("run")
        self.assertEqual(initial["profile_sha256"], first["profile_sha256"])
        self.assertEqual(first["profile_sha256"], again["profile_sha256"])
        self.assertEqual([x["http_status"] for x in first["decisions"]], [200,429,429])
        self.assertEqual(first["synthetic_upstream_calls"], 2)
        self.assertEqual(first["budget_after"]["spent_credits"], 16)
        self.assertEqual(again["budget_before"]["spent_credits"], 16)
        self.assertEqual(again["synthetic_upstream_calls"], 0)
        self.assertTrue(all(x["outcome"]=="budget_exceeded" for x in again["decisions"]))

    def test_run_missing_ledger_fails_without_new_file(self):
        self.cli("run", False)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_duplicate_init_does_not_overwrite(self):
        self.cli("init")
        self.cli("run")
        before = (self.state/"budget.sqlite").read_bytes()
        self.cli("init", False)
        self.assertEqual((self.state/"budget.sqlite").read_bytes(), before)
        self.assertEqual(self.cli("run")["synthetic_upstream_calls"],0)

    def test_changed_budget_does_not_reset(self):
        self.cli("init")
        self.cli("run")
        self.profile.write_text(json.dumps({**EXAMPLE, "budget_credits": 100}))
        self.cli("run",False)
        self.profile.write_text(json.dumps(EXAMPLE))
        self.assertEqual(self.cli("run")["budget_before"]["spent_credits"],16)

    def test_strict_profile_and_duplicate_fields(self):
        for data in ({**EXAMPLE,"url":"http://example.test"},
                     {**EXAMPLE,"budget_credits":True},
                     {**EXAMPLE,"requests":["other"]},
                     {**EXAMPLE,"requests":[]},
                     {**EXAMPLE,"version":True},
                     {**EXAMPLE,"scenario":"external"},
                     {**EXAMPLE,"requests":["fast"]*11}):
            self.profile.write_text(json.dumps(data))
            with self.assertRaises(RehearsalError):
                Profile.load(self.profile)
        self.profile.write_text('{"version":1,"version":1}')
        self.cli("init",False)
        self.assertEqual(list(self.state.iterdir()),[])

    def test_normalized_hash(self):
        a = Profile.load(self.profile).digest()
        self.profile.write_text(json.dumps(EXAMPLE, sort_keys=True, indent=4))
        self.assertEqual(Profile.load(self.profile).digest(),a)
        self.profile.write_text(json.dumps({**EXAMPLE,"scenario":"success"}))
        self.assertNotEqual(Profile.load(self.profile).digest(),a)

    def test_insecure_state_dir_and_ledger_link_rejected(self):
        self.state.chmod(0o755)
        self.cli("init",False)
        self.state.chmod(0o700)
        target = self.root/"untouched"
        target.write_bytes(b"untouched")
        (self.state/"budget.sqlite").symlink_to(target)
        self.cli("run",False)
        self.cli("init",False)
        self.assertEqual(target.read_bytes(),b"untouched")

    def test_unknown_outcome_reserves_across_process_restart(self):
        self.profile.write_text(json.dumps({**EXAMPLE,"scenario":"timeout","requests":["fast"]}))
        self.cli("init")
        first = self.cli("run")
        self.assertEqual(first["decisions"][0]["http_status"],504)
        self.assertEqual(first["budget_after"]["uncertain_credits"],16)
        again = self.cli("run")
        self.assertEqual(again["decisions"][0]["outcome"],"budget_exceeded")
        self.assertEqual(again["synthetic_upstream_calls"],0)
