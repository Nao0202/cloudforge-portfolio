"""Independent synthetic onboarding acceptance tests through the CLI."""
import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from apps.api.ai_budget import MAX_BUDGET
from apps.api.ai_rehearsal import Profile
from apps.api.project_manifest import canonical_manifest

ROOT = Path(__file__).resolve().parents[1]
MODULE = "apps.api.scoped_onboarding_plan"
BLOCKED = dict(synthetic=True, state="blocked", unit="fictional_credits",
               manifest_sha256=None, manifest=None, allocations=None,
               selection=None, apply_allowed=False)


class OnboardingIndependent(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.path = self.work / "config.json"
        self.fixture = {
            "version": 1,
            "manifest": {"version": 1, "services": [
                {"project_id": "project-b", "environment_id": "dev",
                 "local_service_id": "http", "fixture": "reference"},
                {"project_id": "project-a", "environment_id": "dev",
                 "local_service_id": "http", "fixture": "primary"},
                {"project_id": "project-a", "environment_id": "dev",
                 "local_service_id": "worker", "fixture": "reference"},
                {"project_id": "project-c", "environment_id": "staging",
                 "local_service_id": "http", "fixture": "reference"},
            ]},
            "allocations": [
                {"project_id": "project-b", "environment_id": "dev", "cap": 48},
                {"project_id": "project-a", "environment_id": "dev", "cap": 32},
            ],
            "selection": {"project_id": "project-a", "environment_id": "dev",
                          "scenario": "success", "requests": ["quality", "fast", "fast"]},
        }

    def save(self, value=None, raw=None):
        self.path.write_bytes(raw if raw is not None else json.dumps(
            self.fixture if value is None else value).encode())

    def snapshot(self):
        result = {}
        for p in sorted(self.work.rglob("*")):
            info = p.lstat()
            regular = stat.S_ISREG(info.st_mode)
            result[str(p.relative_to(self.work))] = (
                info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns,
                hashlib.sha256(p.read_bytes()).hexdigest() if regular else None)
        return result

    def invoke(self, args=None, exitcode=0):
        before = self.snapshot()
        command = [sys.executable, "-B", "-m", MODULE]
        command.extend(["--config", str(self.path)] if args is None else args)
        result = subprocess.run(command, cwd=ROOT, capture_output=True,
                                text=True, timeout=5)
        self.assertEqual(self.snapshot(), before, "dry-run changed filesystem")
        self.assertEqual(result.returncode, exitcode,
                         (result.stdout, result.stderr))
        if exitcode == 1:
            self.assertEqual(json.loads(result.stdout), BLOCKED)
            self.assertEqual(result.stderr, "")
        return result

    def valid(self, value=None):
        self.save(value)
        output = self.invoke()
        data = json.loads(output.stdout)
        self.assertEqual(output.stderr, "")
        return data, output.stdout

    def blocked(self, value=None, raw=None, args=None):
        if raw is not None or value is not None:
            self.save(value, raw=raw)
        self.invoke(args=args, exitcode=1)

    def test_cross_validation_and_exact_contract(self):
        data, _ = self.valid()
        manifest, _, digest = canonical_manifest(self.fixture["manifest"])
        profile = Profile.from_data({"version": 1, "scenario": "success",
                                     "budget_credits": 32,
                                     "requests": ["quality", "fast", "fast"]})
        expected = dict(synthetic=True, state="validated", unit="fictional_credits",
                        manifest_sha256=digest, manifest=manifest,
                        allocations=list(reversed(self.fixture["allocations"])),
                        selection=dict(project_id="project-a", environment_id="dev",
                                       profile=profile.normalized(),
                                       profile_sha256=profile.digest()),
                        apply_allowed=False)
        self.assertEqual(data, expected)
        self.assertIs(data["apply_allowed"], False)

    def test_ordering_and_request_sequence(self):
        first, bytes1 = self.valid()
        rev = copy.deepcopy(self.fixture)
        rev["manifest"]["services"].reverse()
        rev["allocations"].reverse()
        rev = {key: rev[key] for key in reversed(list(rev))}
        second, bytes2 = self.valid(rev)
        self.assertEqual(first, second)
        self.assertEqual(bytes1, bytes2)
        rev["selection"]["requests"].reverse()
        third, _ = self.valid(rev)
        self.assertEqual(third["manifest_sha256"], first["manifest_sha256"])
        self.assertNotEqual(third["selection"]["profile_sha256"],
                            first["selection"]["profile_sha256"])

    def test_cap_extremes_and_no_duplicate_budget(self):
        for cap in (0, MAX_BUDGET):
            with self.subTest(cap=cap):
                cfg = copy.deepcopy(self.fixture)
                cfg["allocations"][1]["cap"] = cap
                output, _ = self.valid(cfg)
                self.assertEqual(output["selection"]["profile"]["budget_credits"], cap)
                self.assertEqual(len(output["allocations"]), 2)

    def test_selection_unassigned_wrong_environment_and_missing(self):
        for project, environment in (("project-c", "staging"),
                                     ("project-a", "staging"),
                                     ("project-z", "dev")):
            with self.subTest(project=project, environment=environment):
                cfg = copy.deepcopy(self.fixture)
                cfg["selection"].update(project_id=project, environment_id=environment)
                self.blocked(cfg)
        cfg = copy.deepcopy(self.fixture)
        cfg["allocations"] = []
        self.blocked(cfg)

    def test_duplicate_or_unknown_allocation(self):
        for row in (self.fixture["allocations"][1],
                    {"project_id": "project-c", "environment_id": "dev", "cap": 32},
                    {"project_id": "project-z", "environment_id": "dev", "cap": 32}):
            with self.subTest(row=row):
                cfg = copy.deepcopy(self.fixture)
                cfg["allocations"].append(row)
                self.blocked(cfg)

    def test_invalid_cap_types_and_bounds(self):
        for cap in (True, False, 32.0, "32", None, -1, MAX_BUDGET + 1):
            with self.subTest(cap=cap):
                cfg = copy.deepcopy(self.fixture)
                cfg["allocations"][1]["cap"] = cap
                self.blocked(cfg)

    def test_strict_manifest_and_version(self):
        for version in (True, 1.0, 2):
            for key in ("top", "nested"):
                with self.subTest(version=version, key=key):
                    cfg = copy.deepcopy(self.fixture)
                    target = cfg if key == "top" else cfg["manifest"]
                    target["version"] = version
                    self.blocked(cfg)
        cfg = copy.deepcopy(self.fixture)
        cfg["manifest"]["services"].append(cfg["manifest"]["services"][0])
        self.blocked(cfg)

    def test_exact_schema_nonreflection(self):
        for key in ("top", "manifest", "service", "allocation", "selection"):
            cfg = copy.deepcopy(self.fixture)
            targets = dict(top=cfg, manifest=cfg["manifest"],
                           service=cfg["manifest"]["services"][0],
                           allocation=cfg["allocations"][0], selection=cfg["selection"])
            targets[key]["sensitive-marker"] = "https://example.invalid/sensitive-marker"
            with self.subTest(key=key):
                self.blocked(cfg)
        cfg = copy.deepcopy(self.fixture)
        cfg["selection"]["budget_credits"] = 32
        self.blocked(cfg)

    def test_invalid_id_fixture_and_profile_model(self):
        for field, val in (("project_id", "https://example.invalid"),
                           ("local_service_id", "../service"),
                           ("environment_id", "UPPER"), ("fixture", "other")):
            cfg = copy.deepcopy(self.fixture)
            cfg["manifest"]["services"][0][field] = val
            with self.subTest(field=field):
                self.blocked(cfg)
        for field, val in (("scenario", "https://example.invalid"),
                           ("requests", ["external-provider"]),
                           ("requests", []), ("requests", ["fast"] * 11),
                           ("requests", [True])):
            cfg = copy.deepcopy(self.fixture)
            cfg["selection"][field] = val
            with self.subTest(field=field, value=val):
                self.blocked(cfg)

    def test_json_strict_bounds_and_nested_duplicate_keys(self):
        normal = json.dumps(self.fixture)
        bad = [b"", b"\xff", b"{", b"[" * 1200 + b"]" * 1200,
               normal.replace('"version": 1', '"version": 1, "version": 1', 1).encode(),
               normal.replace('"cap": 48', '"cap": 48, "cap": 48').encode(),
               normal.replace('"cap": 48', '"cap": NaN').encode(),
               normal.replace('"cap": 48', '"cap": Infinity').encode(),
               normal.replace('"cap": 48', '"cap": -Infinity').encode(),
               (normal + " " * (32 * 1024)).encode()]
        for index, raw in enumerate(bad):
            with self.subTest(index=index):
                self.blocked(raw=raw)

    def test_path_rejections(self):
        self.save()
        link = self.work / "symbolic"
        link.symlink_to(self.path)
        hard = self.work / "hard"
        os.link(self.path, hard)
        self.blocked(args=["--config", str(hard)])
        hard.unlink()
        self.blocked(args=["--config", str(link)])
        alias = self.work / "alias"
        alias.symlink_to(self.work, target_is_directory=True)
        self.blocked(args=["--config", str(alias / self.path.name)])
        fifo = self.work / "fifo"
        os.mkfifo(fifo)
        self.blocked(args=["--config", str(fifo)])
        self.blocked(args=["--config", str(self.work)])
        self.blocked(args=["--config", str(self.work / "missing")])
        sub = self.work / "sub"
        sub.mkdir()
        self.blocked(args=["--config", str(sub / ".." / self.path.name)])

    def test_argument_errors_do_not_reflect(self):
        for args in ([], ["--unexpected-sensitive-marker"],
                     ["--config"], ["--config", "a", "sensitive-marker"]):
            with self.subTest(args=args):
                output = self.invoke(args=args, exitcode=2)
                self.assertNotIn("sensitive-marker", output.stdout + output.stderr)
                self.assertNotIn("Traceback", output.stdout + output.stderr)

    def test_runtime_audit_for_no_side_effects(self):
        self.save()
        # A separate process runs the actual module as __main__, with a
        # Python audit hook that rejects network/database/process actions and
        # mutating filesystem access; it does not simulate their success.
        code = """
import os, runpy, sys
def gate(event, args):
    if (event.startswith(('socket.', 'sqlite3.', 'subprocess.'))
            or event in ('os.system', 'os.exec', 'os.spawn', 'os.mkdir',
                         'os.remove', 'os.rename', 'os.link', 'os.symlink',
                         'os.chmod', 'os.rmdir', 'os.truncate')):
        raise RuntimeError('forbidden side effect')
    if event == 'open':
        flags = args[2]
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            raise RuntimeError('forbidden write')
sys.addaudithook(gate)
sys.argv = ['onboarding', '--config', sys.argv[1]]
runpy.run_module('apps.api.scoped_onboarding_plan', run_name='__main__')
"""
        before = self.snapshot()
        result = subprocess.run([sys.executable, "-B", "-c", code, str(self.path)],
                                cwd=ROOT, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(json.loads(result.stdout)["state"], "validated")
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
