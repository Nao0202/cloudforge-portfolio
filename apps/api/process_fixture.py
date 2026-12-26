"""Finite test fixture: only a child created here, never an existing process."""
from pathlib import Path
import subprocess
import sys

from .process_observation import collect_process_round


def denied():
    raise PermissionError("synthetic unavailable probe")


def run_process_fixture(path: Path) -> None:
    # Fixed program and arguments; the child exits on EOF, no host discovery.
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        probes = {"fixture-worker": lambda: child.poll() is None, "fixture-unreadable": denied}
        collect_process_round(path, probes)
        child.stdin.close()
        child.wait(timeout=3)
        collect_process_round(path, probes)
    finally:
        if not child.stdin.closed:
            child.stdin.close()
        if child.poll() is None:
            # Cleanup is limited to this owned disposable child.
            child.kill()
            child.wait(timeout=3)
