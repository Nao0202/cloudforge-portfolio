"""Read-only contract for fixed synthetic scheduler snapshots; no task execution."""
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

JOB_IDS = (
    "fixture-success", "fixture-failure", "fixture-never-run", "fixture-unavailable",
)
MAX_AGE = timedelta(seconds=30)


def create_job_table(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE job_observations (sequence INTEGER PRIMARY KEY, job_id TEXT NOT NULL "
        "CHECK(job_id IN ('fixture-success','fixture-failure','fixture-never-run','fixture-unavailable')), "
        "result TEXT NOT NULL CHECK(result IN ('success','failure','never_run','unavailable','invalid')), "
        "observed_at TEXT NOT NULL, last_run_at TEXT, next_run_at TEXT)"
    )


def utc_time(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("job timestamps require a timezone")
    return stamp.astimezone(timezone.utc)


def normalize(snapshot, observed: datetime) -> tuple:
    """Validate only the three scheduler fields; never keep raw error messages."""
    if snapshot is None:
        return "unavailable", None, None
    try:
        if not isinstance(snapshot, dict) or set(snapshot) != {"result", "last_run_at", "next_run_at"}:
            raise ValueError("unexpected job report")
        result = snapshot["result"]
        if result not in ("success", "failure", "never_run"):
            raise ValueError("unexpected job result")
        last = utc_time(snapshot["last_run_at"]) if snapshot["last_run_at"] is not None else None
        upcoming = utc_time(snapshot["next_run_at"]) if snapshot["next_run_at"] is not None else None
        if (result == "never_run") != (last is None) or (
            last is not None and (last > observed or (upcoming is not None and upcoming <= last))
        ):
            raise ValueError("inconsistent job timestamps")
        return result, last.isoformat() if last else None, upcoming.isoformat() if upcoming else None
    except (ValueError, TypeError, OverflowError):
        return "invalid", None, None


def collect_job_round(path: Path, probes: Mapping[str, Callable], *,
                      clock=lambda: datetime.now(timezone.utc)) -> None:
    rows = []
    for job_id in JOB_IDS:
        probe = probes.get(job_id)
        try:
            snapshot = probe() if probe is not None else None
        except OSError:
            snapshot = None
        observed = clock()
        if observed.utcoffset() is None:
            raise ValueError("job observation requires a timezone")
        observed = observed.astimezone(timezone.utc)
        result, last, upcoming = normalize(snapshot, observed)
        rows.append((job_id, result, observed.isoformat(), last, upcoming))
    uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.executemany("INSERT INTO job_observations(job_id,result,observed_at,last_run_at,next_run_at) "
                       "VALUES (?,?,?,?,?)", rows)


def read_job_rows(db: sqlite3.Connection) -> list[dict] | None:
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_observations'"
    ).fetchone()
    if not exists:
        return None
    return [dict(row) for row in db.execute(
        "SELECT sequence,job_id,result,observed_at,last_run_at,next_run_at FROM job_observations "
        "WHERE job_id IN (?,?,?,?) ORDER BY sequence", JOB_IDS
    )]


def job_status(rows: list[dict] | None, *, now: datetime) -> list[dict]:
    if rows is None:
        return []
    latest = {row["job_id"]: row for row in rows if row["job_id"] in JOB_IDS}
    views = []
    for job_id in JOB_IDS:
        view = {"job_id": job_id, "state": "UNKNOWN", "reason": "no_report",
                "last_observed_at": None, "last_result": None,
                "last_run_at": None, "next_run_at": None}
        row = latest.get(job_id)
        if row:
            view["reason"] = "invalid_report"
            try:
                observed = utc_time(row["observed_at"])
                if observed > now:
                    raise ValueError("future observation")
                saved = {key: row[key] for key in ("result", "last_run_at", "next_run_at")}
                if saved["result"] in ("unavailable", "invalid"):
                    result, last, upcoming = saved["result"], None, None
                else:
                    result, last, upcoming = normalize(saved, observed)
                # Never echo unsupported input or internal errors.
                if result != "invalid":
                    view.update(last_observed_at=observed.isoformat(), last_result=result,
                                last_run_at=last, next_run_at=upcoming)
                    if now - observed >= MAX_AGE:
                        view["reason"] = "stale_report"
                    elif result == "unavailable":
                        view["reason"] = "job_unavailable"
                    elif result == "failure":
                        view.update(state="DEGRADED", reason="last_run_failed")
                    elif upcoming is None:
                        view["reason"] = "next_run_unknown"
                    elif utc_time(upcoming) <= now:
                        view["reason"] = "schedule_due_needs_observation"
                    elif result == "never_run":
                        view["reason"] = "never_run"
                    else:
                        view.update(state="OK", reason="last_run_succeeded")
            except (ValueError, TypeError, OverflowError):
                pass
        views.append(view)
    return views


def run_job_fixture(path: Path) -> None:
    """Pure synthetic snapshots, never query Windows or execute a task."""
    now = datetime.now(timezone.utc)

    def report(result):
        return {"result": result,
                "last_run_at": None if result == "never_run" else (now - timedelta(minutes=5)).isoformat(),
                "next_run_at": (now + timedelta(minutes=5)).isoformat()}

    def denied():
        raise PermissionError("synthetic access denial")

    collect_job_round(path, {
        "fixture-success": lambda: report("success"),
        "fixture-failure": lambda: report("failure"),
        "fixture-never-run": lambda: report("never_run"),
        "fixture-unavailable": denied,
    }, clock=lambda: now)
