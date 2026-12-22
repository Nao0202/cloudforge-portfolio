"""Rehearse backup and recovery of a disposable synthetic history only."""
from contextlib import closing
from datetime import timedelta
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from apps.api.observation_history import incident_events, incident_windows, read_monitor_snapshot
from apps.api.observation_status import current_status
from scripts.check_synthetic_mvp import dashboard, monitor, require


def copy_history(source: Path, destination: Path) -> None:
    """Use the SQLite backup API, opening the source read-only and never overwriting."""
    uri = source.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as original:
        destination.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(destination)) as copy:
            original.backup(copy)


def verify_restored(path: Path, expected: tuple) -> None:
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "restored integrity check failed")
    require(read_monitor_snapshot(path) == expected, "restored monitoring snapshot differs")


def check() -> None:
    with TemporaryDirectory(prefix="cloudforge-restore-") as directory:
        root = Path(directory)
        source = root / "source.sqlite3"
        backup = root / "backup.sqlite3"
        restored = root / "restored.sqlite3"
        monitor(source, "run", "--compare", "--scenario", "persistent-timeout")
        expected = read_monitor_snapshot(source)
        original_bytes = source.read_bytes()
        copy_history(source, backup)
        require(source.read_bytes() == original_bytes, "backup modified source")
        source.rename(root / "offline.sqlite3")  # Only the synthetic fixture.
        copy_history(backup, restored)
        verify_restored(restored, expected)
        targets, rows, heartbeat = read_monitor_snapshot(restored)
        windows = incident_windows(incident_events(rows))
        require(len(windows) == 1 and windows[0]["target"] == "primary"
                and windows[0]["response_observed_at"] is None, "restored incident unexpectedly closed")
        require(heartbeat is not None, "restored heartbeat is missing")
        view = current_status(rows, targets=targets, heartbeat=heartbeat,
                              now=heartbeat + timedelta(minutes=2))
        require(view["collector"]["state"] == "stale"
                and all(target["state"] == "UNKNOWN" for target in view["targets"]),
                "restore manufactured fresh evidence")
        page = dashboard(restored)
        require("応答再確認なし" in page and 'data-event="probe_recovered"' not in page,
                "restored dashboard lost the open incident")
        require(not source.exists(), "original unexpectedly available")
    print("PASS: independent restored SQLite history and unresolved incident")
    print("PASS: restore does not refresh old observations or collector heartbeat")


if __name__ == "__main__":
    try:
        check()
    except (OSError, sqlite3.Error, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"CloudForge history restore check failed: {error}", file=sys.stderr)
        sys.exit(1)
