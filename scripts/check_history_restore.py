"""Rehearse backup and recovery of a disposable synthetic history only."""
from contextlib import closing
from datetime import timedelta
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from apps.api.observation_history import incident_events, incident_windows, read_monitor_snapshot_from
from apps.api.observation_status import current_status
from apps.api.process_observation import read_process_rows
from apps.api.job_observation import read_job_rows
from apps.api.resource_observation import read_resource_rows
from apps.api.target_registry import read_registry
from scripts.check_synthetic_mvp import dashboard, monitor, require


def copy_history(source: Path, destination: Path) -> None:
    """Use the SQLite backup API, opening the source read-only and never overwriting."""
    uri = source.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as original:
        destination.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(destination)) as copy:
            original.backup(copy)


def read_backup_snapshot(path: Path, *, verify_integrity: bool = False) -> tuple:
    """Compare history and local receipt evidence under one read transaction."""
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if verify_integrity:
            results = [row[0] for row in db.execute("PRAGMA integrity_check")]
            require(results == ["ok"], "restored integrity check failed")
        evidence = read_monitor_snapshot_from(db)
        receipt_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'local_notice_receipts'"
        ).fetchone()
        receipts = (
            [dict(row) for row in db.execute(
                "SELECT event_id, target, kind, observed_at FROM local_notice_receipts ORDER BY event_id"
            )] if receipt_table else None
        )
        return evidence, receipts, read_process_rows(db), read_job_rows(db), read_resource_rows(db), read_registry(db, evidence[0])


def verify_restored(path: Path, expected: tuple) -> None:
    try:
        actual = read_backup_snapshot(path, verify_integrity=True)
    except ValueError as error:
        raise RuntimeError("restored registry snapshot differs") from error
    require(actual == expected,
            "restored monitoring or receipt snapshot differs")


def check() -> None:
    with TemporaryDirectory(prefix="cloudforge-restore-") as directory:
        root = Path(directory)
        source = root / "source.sqlite3"
        backup = root / "backup.sqlite3"
        restored = root / "restored.sqlite3"
        monitor(source, "run", "--compare", "--scenario", "persistent-timeout", "--process-fixture", "--job-fixture", "--resource-fixture")
        first = monitor(source, "deliver-local")
        require(first["total_receipts"] == 1 and
                [r["kind"] for r in first["newly_recorded"]] == ["probe_timeout"],
                "expected exactly one local timeout receipt before backup")
        expected = read_backup_snapshot(source)
        original_bytes = source.read_bytes()
        copy_history(source, backup)
        require(source.read_bytes() == original_bytes, "backup modified source")
        source.rename(root / "offline.sqlite3")  # Only the synthetic fixture.
        copy_history(backup, restored)
        verify_restored(restored, expected)
        restored_bytes = restored.read_bytes()
        require(monitor(restored, "deliver-local") == {"newly_recorded": [], "total_receipts": 1},
                "restored history replay created a duplicate receipt")
        require(restored.read_bytes() == restored_bytes, "receipt replay modified restored data")
        (targets, rows, heartbeat), receipts, process_rows, job_rows, resource_rows, registry = read_backup_snapshot(restored)
        require(registry is not None and len(registry["services"]) == 2, "restored registry missing")
        require(receipts is not None and len(receipts) == 1, "restored receipt missing")
        windows = incident_windows(incident_events(rows))
        require(len(windows) == 1 and windows[0]["target"] == "primary"
                and windows[0]["response_observed_at"] is None, "restored incident unexpectedly closed")
        require(heartbeat is not None, "restored heartbeat is missing")
        view = current_status(rows, targets=targets, heartbeat=heartbeat,
                              now=heartbeat + timedelta(minutes=2), process_rows=process_rows, job_rows=job_rows, resource_rows=resource_rows, registry=registry)
        require(view["collector"]["state"] == "stale"
                and all(target["state"] == "UNKNOWN" for target in view["targets"]),
                "restore manufactured fresh evidence")
        require(process_rows is not None and len(process_rows) == 4 and
                all(item["state"] == "UNKNOWN" for item in view["processes"]),
                "restored process evidence missing or incorrectly fresh")
        require(job_rows is not None and len(job_rows) == 4 and
                all(item["state"] == "UNKNOWN" for item in view["jobs"]),
                "restored job evidence missing or incorrectly fresh")
        require(resource_rows is not None and len(resource_rows) == 3 and
                all(item["state"] == "UNKNOWN" for item in view["resources"]),
                "restored resource evidence missing or incorrectly fresh")
        page = dashboard(restored)
        require("応答再確認なし" in page and 'data-event="probe_recovered"' not in page,
                "restored dashboard lost the open incident")
        require(not source.exists(), "original unexpectedly available")
    print("PASS: independent restored SQLite history and unresolved incident")
    print("PASS: restore does not refresh old HTTP/process/job/resource observations or collector heartbeat")
    print("PASS: local timeout receipt restored; replay records no duplicate")
    print("PASS: synthetic host and service registry restored")


if __name__ == "__main__":
    try:
        check()
    except (OSError, sqlite3.Error, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"CloudForge history restore check failed: {error}", file=sys.stderr)
        sys.exit(1)
