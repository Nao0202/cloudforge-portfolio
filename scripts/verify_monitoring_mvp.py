"""Local verification entry point for the isolated monitoring MVP."""
import subprocess
import sys
import unittest


def main() -> int:
    suite = unittest.defaultTestLoader.discover("tests", pattern="test_observation*.py")
    if not suite.countTestCases():
        print("FAIL: no monitoring tests discovered; run from the repository root", file=sys.stderr)
        return 1

    print("Stage 1/2: monitoring regression tests", flush=True)
    if not unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful():
        return 1

    print("Stage 2/2: loopback monitoring and dashboard smoke test", flush=True)
    return subprocess.run([sys.executable, "-B", "-m", "scripts.check_synthetic_mvp"]).returncode


if __name__ == "__main__":
    sys.exit(main())
