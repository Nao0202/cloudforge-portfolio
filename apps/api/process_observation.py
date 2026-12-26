"""Read-only status of fixed synthetic process handles, not OS process discovery."""
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

PROCESS_IDS = ("fixture-worker", "fixture-unreadable")
MAX_AGE = timedelta(seconds=30)
OUTCOMES = ("running", "exited", "unavailable")


def create_process_table(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE process_observations (sequence INTEGER PRIMARY KEY, "
        "process_id TEXT NOT NULL CHECK(process_id IN ('fixture-worker','fixture-unreadable')), "
        "outcome TEXT NOT NULL CHECK(outcome IN ('running','exited','unavailable')), "
        "observed_at TEXT NOT NULL)"
    )


def collect_process_round(path: Path, probes: Mapping[str, Callable[[], bool]], *,
                          clock=lambda: datetime.now(timezone.utc)) -> None:
    """Only call the fixed IDs. Probe true/false means known running/exited."""
    observations = []
    for process_id in PROCESS_IDS:
        probe = probes.get(process_id)
        try:
            result = probe() if probe is not None else None
        except OSError:
            result = None
        outcome = "running" if result is True else "exited" if result is False else "unavailable"
        observed = clock()
        if observed.utcoffset() is None:
            raise ValueError("process observation time must be timezone-aware")
        observations.append((process_id, outcome, observed.astimezone(timezone.utc).isoformat()))
    uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.executemany("INSERT INTO process_observations(process_id, outcome, observed_at) VALUES (?, ?, ?)",
                       observations)


def read_process_rows(db: sqlite3.Connection) -> list[dict] | None:
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='process_observations'"
    ).fetchone()
    if not exists:
        return None
    return [dict(row) for row in db.execute(
        "SELECT sequence, process_id, outcome, observed_at FROM process_observations "
        "WHERE process_id IN (?, ?) ORDER BY sequence", PROCESS_IDS
    )]


def process_status(rows: list[dict] | None, *, now: datetime) -> list[dict]:
    """Current evidence per approved ID. Unknown is not evidence of an exit."""
    if rows is None:
        return []
    latest = {row["process_id"]: row for row in rows if row["process_id"] in PROCESS_IDS}
    result = []
    for process_id in PROCESS_IDS:
        state, reason, stamp = "UNKNOWN", "no_report", None
        row = latest.get(process_id)
        if row:
            reason = "invalid_report"
            try:
                observed = datetime.fromisoformat(row["observed_at"])
                if observed.utcoffset() is None or observed > now or row["outcome"] not in OUTCOMES:
                    raise ValueError("invalid process report")
                stamp = observed.astimezone(timezone.utc).isoformat()
                if now - observed >= MAX_AGE:
                    reason = "stale_report"
                elif row["outcome"] == "unavailable":
                    reason = "process_unavailable"
                elif row["outcome"] == "running":
                    state, reason = "OK", "process_running"
                else:
                    state, reason = "DOWN", "process_exited"
            except (TypeError, ValueError, OverflowError):
                pass
        result.append({"process_id": process_id, "state": state, "reason": reason,
                       "last_observed_at": stamp})
    return result
