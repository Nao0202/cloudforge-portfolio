"""Durable history for local synthetic observation streams."""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .observation import Report, State, assess

MAX_AGE = timedelta(seconds=30)
PRIMARY_TARGET = "primary"
REFERENCE_TARGET = "reference"


def create_history(path: Path, *, targets: tuple[str, ...] = (PRIMARY_TARGET,)) -> None:
    # An exclusive create prevents demo runs from modifying any existing DB.
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN")
        db.execute("CREATE TABLE collector_heartbeat (id INTEGER PRIMARY KEY CHECK (id = 1), received_at TEXT NOT NULL)")
        db.execute("CREATE TABLE targets (id TEXT PRIMARY KEY NOT NULL)")
        db.executemany("INSERT INTO targets (id) VALUES (?)", [(target,) for target in targets])
        db.execute(
            "CREATE TABLE observations (sequence INTEGER PRIMARY KEY, "
            "target TEXT NOT NULL REFERENCES targets(id), "
            "outcome TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL, "
            "observed_at TEXT NOT NULL, received_at TEXT NOT NULL)"
        )


def record(path: Path, report: Report, *, target: str = PRIMARY_TARGET) -> None:
    result = assess(report, now=report.received_at, max_age=MAX_AGE)
    uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute(
            "INSERT INTO observations (target, outcome, state, reason, observed_at, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (target, report.outcome.value, result.state.value, result.reason,
             report.observed_at.isoformat(), report.received_at.isoformat()),
        )


def record_heartbeat(path: Path, received_at: datetime) -> None:
    if received_at.utcoffset() is None:
        raise ValueError("heartbeat timestamp must be timezone-aware")
    timestamp = received_at.astimezone(timezone.utc).isoformat(timespec="microseconds")
    uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute(
            "INSERT INTO collector_heartbeat VALUES (1, ?) ON CONFLICT(id) DO UPDATE "
            "SET received_at = excluded.received_at WHERE excluded.received_at > collector_heartbeat.received_at",
            (timestamp,),
        )


def read_monitor_snapshot(path: Path) -> tuple[list[str], list[dict], datetime | None]:
    """Read service evidence and collector evidence in the same SQLite snapshot."""
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(observations)")}
        if "target" in columns:
            targets = [row["id"] for row in db.execute("SELECT id FROM targets ORDER BY id")]
            rows = db.execute(
                "SELECT sequence, target, outcome, state, reason, observed_at, received_at "
                "FROM observations ORDER BY sequence"
            )
        else:
            targets = [PRIMARY_TARGET]
            rows = db.execute(
                "SELECT sequence, ? AS target, outcome, state, reason, observed_at, received_at "
                "FROM observations ORDER BY sequence", (PRIMARY_TARGET,)
            )
        rows = [dict(row) for row in rows]
        has_heartbeat = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'collector_heartbeat'"
        ).fetchone()
        pulse = db.execute("SELECT received_at FROM collector_heartbeat WHERE id = 1").fetchone() if has_heartbeat else None
        return targets, rows, datetime.fromisoformat(pulse["received_at"]) if pulse else None


def read_snapshot(path: Path) -> tuple[list[str], list[dict]]:
    targets, rows, _ = read_monitor_snapshot(path)
    return targets, rows


def read_history(path: Path) -> list[dict]:
    return read_snapshot(path)[1]


def incident_events(rows: list[dict]) -> list[dict]:
    """Replay one SQLite snapshot in record order, without tracking delivery."""
    last: dict[str, tuple[datetime, str]] = {}
    events = []
    for row in rows:
        state = row["state"]
        if state not in (State.OK.value, State.DEGRADED.value):
            continue  # Missing or invalid evidence cannot close a timeout.
        target = row.get("target", PRIMARY_TARGET)
        observed = datetime.fromisoformat(row["observed_at"])
        previous = last.get(target)
        if previous:
            previous_time, previous_state = previous
            if observed < previous_time or (
                observed == previous_time and
                (state == previous_state or previous_state == State.DEGRADED.value)
            ):
                continue
        else:
            previous_state = State.OK.value  # No open incident at startup.
        last[target] = (observed, state)
        if state != previous_state:
            events.append({
                "event_id": row["sequence"],  # Stable within this one history file.
                "target": target,
                "kind": "probe_timeout" if state == State.DEGRADED.value else "probe_recovered",
                "observed_at": row["observed_at"],
            })
    return events


def incident_windows(events: list[dict]) -> list[dict]:
    """Pair each first timeout with the next confirmed response for that target."""
    windows = []
    pending = {}
    for event in events:
        target, observed = event["target"], event["observed_at"]
        if event["kind"] == "probe_timeout":
            pending[target] = {
                "incident_id": event["event_id"], "target": target,
                "timeout_observed_at": observed, "response_observed_at": None,
                "observation_gap_seconds": None,
            }
            windows.append(pending[target])
        elif event["kind"] == "probe_recovered" and target in pending:
            window = pending.pop(target)
            window["response_observed_at"] = observed
            window["observation_gap_seconds"] = (
                datetime.fromisoformat(observed) - datetime.fromisoformat(window["timeout_observed_at"])
            ).total_seconds()
    return windows
