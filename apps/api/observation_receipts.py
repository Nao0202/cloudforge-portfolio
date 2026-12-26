"""Persist synthetic event receipts in the same local SQLite history.

This is a local demonstration sink, not a transport or a notification service.
Event IDs are unique within one history file only.
"""
from contextlib import closing
from pathlib import Path
import sqlite3

from .observation_history import incident_events, read_monitor_snapshot_from


def deliver_local(path: Path) -> dict:
    """Record each history event once, including across CLI process restarts.

    A write transaction serializes competing callers. Replays check all prior
    receipts against their source events instead of silently accepting conflicts.
    Only the explicit command writes; status and dashboard remain read-only.
    """
    uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        _, rows, _ = read_monitor_snapshot_from(db)
        events = incident_events(rows)
        expected = {event["event_id"]: event for event in events}
        db.execute(
            "CREATE TABLE IF NOT EXISTS local_notice_receipts ("
            "event_id INTEGER PRIMARY KEY NOT NULL, target TEXT NOT NULL, "
            "kind TEXT NOT NULL, observed_at TEXT NOT NULL)"
        )
        recorded = {
            row["event_id"]: dict(row)
            for row in db.execute(
                "SELECT event_id, target, kind, observed_at FROM local_notice_receipts"
            )
        }
        for event_id, receipt in recorded.items():
            if expected.get(event_id) != receipt:
                raise RuntimeError("local receipt conflicts with source history")
        pending = [event for event in events if event["event_id"] not in recorded]
        db.executemany(
            "INSERT INTO local_notice_receipts (event_id, target, kind, observed_at) "
            "VALUES (:event_id, :target, :kind, :observed_at)",
            pending,
        )
        return {"newly_recorded": pending, "total_receipts": len(events)}
