"""Interpret synthetic probe reports without treating missing data as an outage.

See docs/architecture.md for the proposed policy. This module performs no I/O.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum


class Outcome(str, Enum):
    SUCCESS = "success"
    TIMEOUT = "timeout"
    HTTP_503 = "http_503"


class State(str, Enum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class Report:
    outcome: Outcome
    observed_at: datetime
    received_at: datetime


@dataclass(frozen=True)
class Assessment:
    state: State
    reason: str


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def assess(report: Report | None, *, now: datetime, max_age: timedelta) -> Assessment:
    """Assess one report against a caller-supplied UTC-compatible clock and age limit."""
    if max_age <= timedelta(0):
        raise ValueError("max_age must be positive")
    now = _utc(now)
    if report is None:
        return Assessment(State.UNKNOWN, "no_report")

    try:
        observed_at = _utc(report.observed_at)
        received_at = _utc(report.received_at)
    except ValueError:
        return Assessment(State.UNKNOWN, "invalid_timestamp")
    if not observed_at <= received_at <= now:
        return Assessment(State.UNKNOWN, "invalid_timestamp_order")
    if now - observed_at >= max_age:
        return Assessment(State.UNKNOWN, "stale_report")

    if report.outcome is Outcome.SUCCESS:
        return Assessment(State.OK, "probe_succeeded")
    if report.outcome is Outcome.TIMEOUT:
        return Assessment(State.DEGRADED, "probe_timeout")
    if report.outcome is Outcome.HTTP_503:
        return Assessment(State.DEGRADED, "probe_http_503")
    return Assessment(State.UNKNOWN, "unsupported_outcome")


def select_current_report(
    current: Report | None, incoming: Report, *, now: datetime, max_age: timedelta
) -> Report | None:
    """Select the display input for one service/probe stream, not its history.

    Callers must separate streams. Assess the returned report at display time
    so retaining it does not extend its freshness.
    """
    if assess(incoming, now=now, max_age=max_age).state is State.UNKNOWN:
        return current
    if current is None or assess(current, now=now, max_age=max_age).state is State.UNKNOWN:
        return incoming

    old_time, new_time = _utc(current.observed_at), _utc(incoming.observed_at)
    if new_time > old_time:
        return incoming
    if new_time == old_time and current.outcome is Outcome.SUCCESS:
        if incoming.outcome in (Outcome.TIMEOUT, Outcome.HTTP_503):
            return incoming  # A simultaneous success is not proof of recovery.
    return current
