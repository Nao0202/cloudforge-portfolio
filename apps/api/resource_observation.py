"""Fixed synthetic resource measurements, without reading host OS information."""
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

METRICS = {"cpu": "ticks", "memory": "bytes", "disk": "bytes"}
MAX_AGE = timedelta(seconds=30)
THRESHOLD_PERCENT = 80  # Proposed demonstration threshold, not a production alert.
MAX_INTEGER = 2**63 - 1


def create_resource_table(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE resource_observations (sequence INTEGER PRIMARY KEY, metric TEXT NOT NULL "
        "CHECK(metric IN ('cpu','memory','disk')), outcome TEXT NOT NULL "
        "CHECK(outcome IN ('measured','unavailable','invalid')), observed_at TEXT NOT NULL, "
        "used INTEGER, total INTEGER)"
    )


def normalize(metric: str, value) -> tuple:
    if value is None:
        return "unavailable", None, None
    if not isinstance(value, dict) or set(value) != {"unit", "used", "total"}:
        return "invalid", None, None
    used, total = value["used"], value["total"]
    if (value["unit"] != METRICS[metric] or type(used) is not int or type(total) is not int
            or not 0 < total <= MAX_INTEGER or not 0 <= used <= total):
        return "invalid", None, None
    return "measured", used, total


def collect_resource_round(path: Path, probes: Mapping[str, Callable], *,
                           clock=lambda: datetime.now(timezone.utc)) -> None:
    rows = []
    for metric in METRICS:
        probe = probes.get(metric)
        try:
            value = probe() if probe is not None else None
        except OSError:
            value = None
        observed = clock()
        if observed.utcoffset() is None:
            raise ValueError("resource observation requires a timezone")
        outcome, used, total = normalize(metric, value)
        rows.append((metric, outcome, observed.astimezone(timezone.utc).isoformat(), used, total))
    uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.executemany("INSERT INTO resource_observations(metric,outcome,observed_at,used,total) "
                       "VALUES (?,?,?,?,?)", rows)


def read_resource_rows(db: sqlite3.Connection) -> list[dict] | None:
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_observations'"
    ).fetchone()
    if not exists:
        return None
    return [dict(row) for row in db.execute(
        "SELECT sequence,metric,outcome,observed_at,used,total FROM resource_observations "
        "WHERE metric IN (?,?,?) ORDER BY sequence", tuple(METRICS)
    )]


def resource_status(rows: list[dict] | None, *, now: datetime) -> list[dict]:
    if rows is None:
        return []
    latest = {row["metric"]: row for row in rows if row["metric"] in METRICS}
    result = []
    for metric, unit in METRICS.items():
        view = {"metric": metric, "unit": unit, "state": "UNKNOWN", "reason": "no_report",
                "last_observed_at": None, "last_used": None, "last_total": None,
                "last_utilization_percent": None, "demo_threshold_percent": THRESHOLD_PERCENT}
        row = latest.get(metric)
        if row:
            view["reason"] = "invalid_report"
            try:
                observed = datetime.fromisoformat(row["observed_at"])
                if observed.utcoffset() is None or observed > now:
                    raise ValueError("invalid timestamp")
                view["last_observed_at"] = observed.astimezone(timezone.utc).isoformat()
                outcome, used, total = normalize(metric, {"unit": unit, "used": row["used"], "total": row["total"]})
                if row["outcome"] == "unavailable" and row["used"] is None and row["total"] is None:
                    view["reason"] = "stale_report" if now-observed >= MAX_AGE else "resource_unavailable"
                elif row["outcome"] == "measured" and outcome == "measured":
                    view.update(last_used=used, last_total=total, last_utilization_percent=100 * used / total)
                    if now - observed >= MAX_AGE:
                        view["reason"] = "stale_report"
                    elif 100 * used >= THRESHOLD_PERCENT * total:
                        view.update(state="DEGRADED", reason="threshold_reached")
                    else:
                        view.update(state="OK", reason="below_threshold")
            except (TypeError, ValueError, OverflowError):
                pass
        result.append(view)
    return result


def run_resource_fixture(path: Path) -> None:
    """CPU uses synthetic interval tick deltas; memory/disk are byte quantities."""
    gib = 1024 ** 3
    collect_resource_round(path, {
        "cpu": lambda: {"unit": "ticks", "used": 350, "total": 1000},
        "memory": lambda: {"unit": "bytes", "used": 7*gib, "total": 8*gib},
        "disk": lambda: {"unit": "bytes", "used": 92*gib, "total": 100*gib},
    })
