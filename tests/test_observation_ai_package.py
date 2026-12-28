"""Independent, isolated acceptance checks for the synthetic rehearsal archive."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import zipfile

REPO = Path(__file__).resolve().parents[1]
MODULES = tuple("apps/api/" + name + ".py" for name in (
    "ai_budget", "ai_budget_store", "ai_gateway", "ai_metrics",
    "ai_prometheus", "ai_rehearsal",
))
ENTRIES = sorted((*MODULES, "__main__.py", "apps/__init__.py", "apps/api/__init__.py"))
PROFILE = {"version": 1, "scenario": "recover", "budget_credits": 16,
           "requests": ["fast", "fast", "quality"]}


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        (self.source / "apps/api").mkdir(parents=True)
        for module in MODULES:
            (self.source / module).write_bytes((REPO / module).read_bytes())
        # Harmless synthetic sentinel which must not become an archive entry.
        (self.source / "apps/api/ignore.txt").write_text("not an allowed source")
        self.output = self.root / "one.pyz"
        self.cwd = self.root / "independent"
        self.cwd.mkdir()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.profile = self.root / "profile.json"
        self.profile.write_text(json.dumps(PROFILE))

    def build(self, source=None, output=None, ok=True):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "scripts.build_ai_rehearsal",
             "--source-root", str(source or self.source),
             "--output", str(output or self.output)],
            cwd=REPO, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        if not ok:
            self.assertNotIn("Traceback", result.stderr)
            self.assertNotIn(str(self.root), result.stderr + result.stdout)
        return result

    def snapshot_source(self):
        return {str(p.relative_to(self.source)): (p.read_bytes(), p.stat().st_mode)
                for p in self.source.rglob("*") if p.is_file()}

    def assert_no_output(self):
        self.assertFalse(self.output.exists())
        self.assertFalse(self.output.is_symlink())

    def cli(self, action, ok=True):
        # A deliberately unusable PYTHONPATH proves the isolated interpreter
        # needs only the archive; the working directory has no module sources.
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(self.output), action,
             "--profile", str(self.profile), "--state-dir", str(self.state)],
            cwd=self.cwd, env={**os.environ, "PYTHONPATH": str(self.cwd / "absent")},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        self.assertNotIn(str(self.root), result.stdout + result.stderr)
        return json.loads(result.stdout) if ok else result

    def test_exact_reproducible_archive_and_unchanged_source(self):
        before = self.snapshot_source()
        self.build()
        output2 = self.root / "two.pyz"
        self.build(output=output2)
        self.assertEqual(self.output.read_bytes(), output2.read_bytes())
        self.assertEqual(before, self.snapshot_source())
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(archive.namelist(), ENTRIES)
            self.assertEqual(archive.comment, b"")
            self.assertIsNone(archive.testzip())
            for info in archive.infolist():
                with self.subTest(entry=info.filename):
                    self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                    self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
                    self.assertEqual(info.create_system, 3)
                    self.assertEqual(info.external_attr >> 16, stat.S_IFREG | 0o644)
                    self.assertEqual(info.extra, b"")
                    self.assertEqual(info.comment, b"")
            for name in MODULES:
                self.assertEqual(archive.read(name), (REPO / name).read_bytes())
            for name in ("apps/__init__.py", "apps/api/__init__.py"):
                self.assertEqual(archive.read(name), b"")
            self.assertIn(b"from apps.api.ai_rehearsal import main", archive.read("__main__.py"))

    def test_missing_and_nonregular_source_rejected(self):
        path = self.source / MODULES[0]
        data = path.read_bytes()
        path.unlink()
        before = set(self.root.iterdir())
        self.build(ok=False)
        self.assert_no_output()
        self.assertEqual(set(self.root.iterdir()), before)
        path.mkdir()
        self.build(ok=False)
        self.assert_no_output()
        self.assertEqual(set(self.root.iterdir()), before)
        path.rmdir()
        os.mkfifo(path)
        self.build(ok=False)
        self.assert_no_output()
        self.assertEqual(set(self.root.iterdir()), before)
        path.unlink()
        path.write_bytes(data)

    def test_source_file_and_parent_symlinks_rejected(self):
        path = self.source / MODULES[0]
        target = self.root / "outside.py"
        target.write_bytes(path.read_bytes())
        before = target.read_bytes()
        path.unlink()
        path.symlink_to(target)
        self.build(ok=False)
        self.assert_no_output()
        self.assertEqual(target.read_bytes(), before)
        path.unlink()
        path.write_bytes(before)
        api = self.source / "apps/api"
        external = self.root / "external-api"
        api.rename(external)
        api.symlink_to(external, target_is_directory=True)
        self.build(ok=False)
        self.assert_no_output()
        api.unlink()
        external.rename(api)
        alias = self.root / "alias"
        alias.symlink_to(self.source, target_is_directory=True)
        self.build(source=alias, ok=False)
        self.assert_no_output()

    def test_existing_output_rejected_without_overwrite(self):
        self.output.write_bytes(b"existing fixture")
        self.build(ok=False)
        self.assertEqual(self.output.read_bytes(), b"existing fixture")
        self.output.unlink()
        self.output.mkdir()
        self.build(ok=False)
        self.assertTrue(self.output.is_dir())
        self.output.rmdir()
        target = self.root / "dangling"
        self.output.symlink_to(target)
        self.build(ok=False)
        self.assertTrue(self.output.is_symlink())
        self.assertFalse(target.exists())
        self.output.unlink()
        separate = self.root / "actual-parent"
        separate.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(separate, target_is_directory=True)
        self.build(output=alias / "new.pyz", ok=False)
        self.assertEqual(list(separate.iterdir()), [])

    def test_parent_traversal_and_missing_output_parent_rejected(self):
        self.build(source=self.source / "apps/..", ok=False)
        self.assert_no_output()
        self.build(output=self.cwd / "../one.pyz", ok=False)
        self.assert_no_output()
        self.build(output=self.root / "missing" / "one.pyz", ok=False)
        self.assertFalse((self.root / "missing").exists())

    def test_external_profile_restart_and_budget_exhaustion(self):
        self.build(source=REPO)
        self.cli("run", ok=False)
        self.assertEqual(list(self.state.iterdir()), [])
        initial = self.cli("init")
        first = self.cli("run")
        again = self.cli("run")
        self.assertEqual(initial["profile_sha256"], first["profile_sha256"])
        self.assertEqual(first["profile_sha256"], again["profile_sha256"])
        self.assertEqual([x["http_status"] for x in first["decisions"]], [200, 429, 429])
        self.assertEqual(first["synthetic_upstream_calls"], 2)
        self.assertEqual(first["budget_after"]["spent_credits"], 16)
        self.assertEqual(again["budget_before"]["spent_credits"], 16)
        self.assertEqual(again["synthetic_upstream_calls"], 0)
        self.assertTrue(all(x["outcome"] == "budget_exceeded" for x in again["decisions"]))
        ledger = self.state / "budget.sqlite"
        before = ledger.read_bytes()
        self.cli("init", ok=False)
        self.assertEqual(ledger.read_bytes(), before)
        self.profile.write_text(json.dumps({**PROFILE, "budget_credits": 100}))
        self.cli("run", ok=False)
        self.profile.write_text(json.dumps(PROFILE))
        self.assertEqual(self.cli("run")["budget_before"]["spent_credits"], 16)

    def test_unknown_hold_survives_independent_process(self):
        self.build(source=REPO)
        self.profile.write_text(json.dumps({**PROFILE, "scenario": "timeout",
                                            "requests": ["fast"]}))
        self.cli("init")
        first = self.cli("run")
        self.assertEqual(first["decisions"][0]["http_status"], 504)
        self.assertEqual(first["budget_after"]["uncertain_credits"], 16)
        again = self.cli("run")
        self.assertEqual(again["budget_before"]["uncertain_credits"], 16)
        self.assertEqual(again["decisions"][0]["outcome"], "budget_exceeded")
        self.assertEqual(again["synthetic_upstream_calls"], 0)

    def test_invalid_profile_and_nonprivate_state_fail_closed(self):
        self.build(source=REPO)
        self.profile.write_text(json.dumps({**PROFILE, "scenario": "external"}))
        self.cli("init", ok=False)
        self.assertEqual(list(self.state.iterdir()), [])
        self.profile.write_text(json.dumps(PROFILE))
        self.state.chmod(0o755)
        self.cli("init", ok=False)
        self.assertEqual(list(self.state.iterdir()), [])
        self.state.chmod(0o700)
        target = self.root / "preserve"
        target.write_bytes(b"untouched")
        (self.state / "budget.sqlite").symlink_to(target)
        self.cli("run", ok=False)
        self.cli("init", ok=False)
        self.assertEqual(target.read_bytes(), b"untouched")


if __name__ == "__main__":
    unittest.main()
