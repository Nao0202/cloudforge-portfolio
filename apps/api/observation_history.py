"""Durable history for local synthetic observation streams."""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .observation import Report, State, assess
from .process_observation import create_process_table, read_process_rows
from .job_observation import create_job_table, read_job_rows
from .resource_observation import create_resource_table, read_resource_rows
from .target_registry import create_registry, read_registry, validate_registry_targets
from .project_manifest import normalize_manifest, target_id

MAX_AGE = timedelta(seconds=30)
PRIMARY_TARGET = "primary"
REFERENCE_TARGET = "reference"


def create_history(path: Path, *, targets: tuple[str, ...] | None = None,
                   process_fixture: bool = False, job_fixture: bool = False, resource_fixture: bool = False,
                   scoped: bool = False, manifest=None) -> None:
    if manifest is not None:
        if targets is not None or scoped or process_fixture or job_fixture or resource_fixture:
            raise ValueError('manifest cannot be combined with other registration or fixtures')
        manifest = normalize_manifest(manifest)
        targets = tuple(target_id(row) for row in manifest['services'])
    elif targets is None:
        targets = (PRIMARY_TARGET,)
    validate_registry_targets(targets, scoped=scoped, manifest=manifest)
    # An exclusive create prevents demo runs from modifying any existing DB.
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN")
        if process_fixture:
            create_process_table(db)
        if job_fixture:
            create_job_table(db)
        if resource_fixture:
            create_resource_table(db)
        db.execute("CREATE TABLE collector_heartbeat (id INTEGER PRIMARY KEY CHECK (id = 1), received_at TEXT NOT NULL)")
        db.execute("CREATE TABLE targets (id TEXT PRIMARY KEY NOT NULL)")
        db.executemany("INSERT INTO targets (id) VALUES (?)", [(target,) for target in targets])
        create_registry(db, targets, scoped=scoped, manifest=manifest)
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
        db.execute("BEGIN IMMEDIATE")
        registered = [row[0] for row in db.execute("SELECT id FROM targets ORDER BY id")]
        registry = read_registry(db, registered)
        if registry is not None:
            reject_orphan_observations(db)
            if registry.get("version") in (2, 3) and target not in registered:
                raise ValueError("observation references an unregistered service")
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
        db.execute("BEGIN IMMEDIATE")
        # Old unregistered histories can still record their collector pulse.
        # Versioned or mixed registries must pass the shared integrity gate.
        if db.execute("PRAGMA user_version").fetchone()[0] or db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND (name GLOB 'registry_*' OR name='targets')"
        ).fetchone():
            registered = [row[0] for row in db.execute("SELECT id FROM targets ORDER BY id")]
            registry = read_registry(db, registered)
            if registry is not None:
                reject_orphan_observations(db)
        db.execute(
            "INSERT INTO collector_heartbeat VALUES (1, ?) ON CONFLICT(id) DO UPDATE "
            "SET received_at = excluded.received_at WHERE excluded.received_at > collector_heartbeat.received_at",
            (timestamp,),
        )


def reject_orphan_observations(db: sqlite3.Connection) -> None:
    # SQLite foreign-key enforcement is per connection. Refuse histories that
    # were edited by a different connection with enforcement disabled.
    orphan = db.execute(
        "SELECT 1 FROM observations o LEFT JOIN targets t ON o.target = t.id "
        "WHERE t.id IS NULL LIMIT 1"
    ).fetchone()
    if orphan is not None:
        raise ValueError("observation references an unregistered service")


def read_monitor_snapshot_from(db: sqlite3.Connection) -> tuple[list[str], list[dict], datetime | None]:
    """Read evidence in the caller's active transaction, with row_factory set to Row."""
    columns = {row["name"] for row in db.execute("PRAGMA table_info(observations)")}
    if "target" in columns:
        targets = [row["id"] for row in db.execute("SELECT id FROM targets ORDER BY id")]
        rows = db.execute(
            "SELECT sequence, target, outcome, state, reason, observed_at, received_at "
            "FROM observations ORDER BY sequence"
        )
    else:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'targets'").fetchone() is not None:
            raise ValueError("legacy history contains a target registry")
        targets = [PRIMARY_TARGET]
        rows = db.execute(
            "SELECT sequence, ? AS target, outcome, state, reason, observed_at, received_at "
            "FROM observations ORDER BY sequence", (PRIMARY_TARGET,)
        )
    rows = [dict(row) for row in rows]
    registry = read_registry(db, targets)
    if registry is not None:
        if "target" not in columns:
            raise ValueError("registered history lacks service identity")
        reject_orphan_observations(db)
    has_heartbeat = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'collector_heartbeat'"
    ).fetchone()
    pulse = db.execute("SELECT received_at FROM collector_heartbeat WHERE id = 1").fetchone() if has_heartbeat else None
    return targets, rows, datetime.fromisoformat(pulse["received_at"]) if pulse else None


def read_monitor_snapshot(path: Path) -> tuple[list[str], list[dict], datetime | None]:
    """Read service evidence and collector evidence in the same SQLite snapshot."""
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        return read_monitor_snapshot_from(db)


def read_full_snapshot(path: Path) -> tuple:
    """Read HTTP, collector and optional process, job and resource evidence in one read transaction."""
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        evidence = read_monitor_snapshot_from(db)
        return (*evidence, read_process_rows(db), read_job_rows(db), read_resource_rows(db),
                read_registry(db, evidence[0]))


def read_scoped_snapshot(path: Path, project_id: str, environment_id: str) -> tuple:
    """Validate the entire history, then project the selected synthetic scope only."""
    if type(project_id) is not str or type(environment_id) is not str:
        raise ValueError("invalid synthetic scope")
    targets, rows, _, _, _, _, registry = read_full_snapshot(path)
    if registry is None or registry.get("version") not in (2, 3):
        raise ValueError("scoped status requires a version 2 or 3 registry")
    scopes = [
        scope for scope in registry["scopes"]
        if (scope["project_id"], scope["environment_id"]) == (project_id, environment_id)
    ]
    if not scopes:
        raise ValueError("unknown synthetic scope")
    allowed = {scope["target"] for scope in scopes}
    return ([target for target in targets if target in allowed],
            [row for row in rows if row["target"] in allowed],
            {"version": registry["version"], "scopes": scopes})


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
            continue  # Missing or invalid evidence cannot close a probe failure.
        if state == State.DEGRADED.value and row["reason"] not in ("probe_timeout", "probe_http_503"):
            raise ValueError("unsupported degraded probe reason")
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
                "kind": row["reason"] if state == State.DEGRADED.value else "probe_recovered",
                "observed_at": row["observed_at"],
            })
    return events


def incident_windows(events: list[dict]) -> list[dict]:
    """Pair the first probe failure with the next confirmed HTTP 200 for that target."""
    windows = []
    pending = {}
    for event in events:
        target, observed = event["target"], event["observed_at"]
        if event["kind"] in ("probe_timeout", "probe_http_503"):
            pending[target] = {
                "incident_id": event["event_id"], "target": target,
                "opening_kind": event["kind"], "failure_observed_at": observed,
                "timeout_observed_at": observed if event["kind"] == "probe_timeout" else None,
                "response_observed_at": None,
                "observation_gap_seconds": None,
            }
            windows.append(pending[target])
        elif event["kind"] == "probe_recovered" and target in pending:
            window = pending.pop(target)
            window["response_observed_at"] = observed
            window["observation_gap_seconds"] = (
                datetime.fromisoformat(observed) - datetime.fromisoformat(window["failure_observed_at"])
            ).total_seconds()
    return windows
