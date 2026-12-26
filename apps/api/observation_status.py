"""Build the current local monitoring view, shared by the CLI and dashboard."""
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from .agent_heartbeat import agent_view
from .process_observation import process_status
from .job_observation import job_status
from .resource_observation import resource_status

from .observation import Outcome, Report, assess, select_current_report
from .observation_history import MAX_AGE, PRIMARY_TARGET


def current_status(
    rows: list[dict], *, targets: Sequence[str], heartbeat: datetime | None, now: datetime,
    agent_path: Path | None = None, process_rows: list[dict] | None = None,
    job_rows: list[dict] | None = None, resource_rows: list[dict] | None = None,
    registry: dict | None = None,
) -> dict:
    if heartbeat is None:
        pulse = "missing"
    elif heartbeat.utcoffset() is None or heartbeat > now:
        pulse = "invalid"
    elif now - heartbeat >= MAX_AGE:
        pulse = "stale"
    else:
        pulse = "fresh"

    selected: dict[str, Report] = {}
    latest_received: dict[str, Report] = {}
    for row in rows:
        target = row.get("target", PRIMARY_TARGET)
        report = Report(
            Outcome(row["outcome"]), datetime.fromisoformat(row["observed_at"]),
            datetime.fromisoformat(row["received_at"]),
        )
        latest_received[target] = report
        # Replay eligibility at receipt, then expire selected evidence at display time.
        if report.received_at.utcoffset() is None or report.received_at > now:
            continue
        chosen = select_current_report(selected.get(target), report, now=report.received_at, max_age=MAX_AGE)
        if chosen is not None:
            selected[target] = chosen

    services = []
    for target in targets:
        report = selected.get(target) or latest_received.get(target)
        current = assess(report, now=now, max_age=MAX_AGE)
        services.append({
            "target": target, "state": current.state.value, "reason": current.reason,
            "last_observed_at": report.observed_at.isoformat() if report else None,
        })
    return {
        "evaluated_at": now.isoformat(),
        "collector": {
            "state": pulse,
            "last_reported_at": heartbeat.isoformat() if heartbeat is not None else None,
        },
        "agent": agent_view(agent_path, now=now),
        "targets": services,
        "registry": registry,
        "processes": process_status(process_rows, now=now),
        "jobs": job_status(job_rows, now=now),
        "resources": resource_status(resource_rows, now=now),
    }
