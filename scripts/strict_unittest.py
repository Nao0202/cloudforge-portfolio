"""Run required test suites; missing, skipped, or expected-failure tests are not passes."""
import argparse
import sys
import unittest


PATTERNS = {
    "monitoring": "test_observation*.py",
    "foundation": "test_health_contract.py",
}


def run_required_suite(pattern: str) -> int:
    suite = unittest.defaultTestLoader.discover("tests", pattern=pattern)
    if not suite.countTestCases():
        print("FAIL: required tests were not discovered", file=sys.stderr)
        return 1
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    if not result.wasSuccessful() or result.skipped or result.expectedFailures:
        print("FAIL: required suite failed or contained unexecuted tests", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=PATTERNS)
    args = parser.parse_args()
    return run_required_suite(PATTERNS[args.suite])


if __name__ == "__main__":
    sys.exit(main())
