"""Local verification entry point for the isolated monitoring MVP."""
import subprocess
import sys
from scripts.strict_unittest import run_required_suite


def main() -> int:
    print("Stage 1/2: monitoring regression tests", flush=True)
    if run_required_suite("test_observation*.py"):
        return 1

    print("Stage 2/2: loopback monitoring and dashboard smoke test", flush=True)
    return subprocess.run([sys.executable, "-B", "-m", "scripts.check_synthetic_mvp"]).returncode


if __name__ == "__main__":
    sys.exit(main())
