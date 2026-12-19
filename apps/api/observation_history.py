"""Durable history for the single-stream, local synthetic observation workflow."""
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from .observation import Report, assess

MAX_AGE = timedelta(seconds=30)


def create_history(path: Path) -> None:
    # An exclusive create prevents demo runs from modifying any existing DB.
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE observations (sequence INTEGER PRIMARY KEY, "
            "outcome TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL, "
            "observed_at TEXT NOT NULL, received_at TEXT NOT NULL)"
        )


def record(path: Path, report: Report) -> None:
    result = assess(report, now=report.received_at, max_age=MAX_AGE)
    uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute(
            "INSERT INTO observations (outcome, state, reason, observed_at, received_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (report.outcome.value, result.state.value, result.reason,
             report.observed_at.isoformat(), report.received_at.isoformat()),
        )


def read_history(path: Path) -> list[dict]:
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "SELECT sequence, outcome, state, reason, observed_at, received_at "
            "FROM observations ORDER BY sequence"
        )
        return [dict(row) for row in rows]
