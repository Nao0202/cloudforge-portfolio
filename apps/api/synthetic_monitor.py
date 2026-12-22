"""Run and read a CloudForge observation workflow using only a local fixture."""
import argparse
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import sys
from threading import Event, Thread

from .observation import Outcome, Report
from .observation_dashboard import open_dashboard, serve_dashboard, show_dashboard
from .observation_history import (
    PRIMARY_TARGET, REFERENCE_TARGET, create_history, incident_events, incident_windows, read_history, read_monitor_snapshot, record, record_heartbeat,
)
from .observation_status import current_status


RECOVERY = "recovery"
PERSISTENT_TIMEOUT = "persistent-timeout"


def validate_observation_options(cycles: int, interval: float) -> None:
    if not 1 <= cycles <= 10 or not 0 <= interval <= 10:
        raise ValueError("cycles must be 1–10 and interval must be 0–10 seconds")


def collect_observations(
    path: Path, cycles: int, interval: float, stop: Event, *, compare: bool = False,
    scenario: str = RECOVERY,
) -> None:
    """Record bounded serial observations in an initialized history file."""
    release = Event()
    stall = Event()

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/health" and stall.is_set():
                release.wait(timeout=2)
                self.close_connection = True
                return
            self.send_response(200 if self.path in ("/health", "/reference") else 404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        routes = ((PRIMARY_TARGET, "/health"),)
        if compare:
            routes += ((REFERENCE_TARGET, "/reference"),)
        try:
            for index in range(3 * cycles):
                is_stalled = (index > 0 if scenario == PERSISTENT_TIMEOUT else index % 3 == 1)
                if stop.wait(interval if index else 0):
                    break
                record_heartbeat(path, datetime.now(timezone.utc))
                if is_stalled:
                    stall.set()
                else:
                    stall.clear()
                for target, route in routes:
                    if stop.is_set():
                        break
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=0.4)
                    try:
                        connection.request("GET", route)
                        with connection.getresponse() as response:
                            if response.status != 200:
                                raise RuntimeError("unexpected fixture response")
                        outcome = Outcome.SUCCESS
                    except TimeoutError:
                        outcome = Outcome.TIMEOUT
                    finally:
                        connection.close()
                    finished = datetime.now(timezone.utc)
                    record(path, Report(outcome, observed_at=finished, received_at=finished), target=target)
        finally:
            release.set()
            server.shutdown()
            worker.join()


def configured_targets(compare: bool) -> tuple[str, ...]:
    return (PRIMARY_TARGET, REFERENCE_TARGET) if compare else (PRIMARY_TARGET,)


def run_observations(
    path: Path, *, cycles: int = 1, interval: float = 0.0, compare: bool = False,
    scenario: str = RECOVERY,
) -> None:
    validate_observation_options(cycles, interval)
    create_history(path, targets=configured_targets(compare))
    collect_observations(path, cycles, interval, Event(), compare=compare, scenario=scenario)


def watch_observations(
    path: Path, port: int, cycles: int, interval: float, *, compare: bool = False,
    scenario: str = RECOVERY,
) -> None:
    validate_observation_options(cycles, interval)
    create_history(path, targets=configured_targets(compare))
    stop = Event()
    status = "観測中"
    failure = None

    def observe():
        nonlocal status, failure
        try:
            collect_observations(path, cycles, interval, stop, compare=compare, scenario=scenario)
        except Exception as error:
            # Keep the viewer available for completed rows and expose the failure locally.
            failure = error
            status = "観測処理エラー"
            print(f"CloudForge: observation failed: {error}", file=sys.stderr)
        else:
            status = "中断" if stop.is_set() else "観測完了"

    with open_dashboard(path, port, run_status=lambda: status) as dashboard:
        worker = Thread(target=observe, name="cloudforge-synthetic-probe")
        worker.start()
        try:
            show_dashboard(dashboard)
        finally:
            stop.set()
            worker.join()
    if failure is not None:
        raise RuntimeError("observation failed; completed history is retained") from failure


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "history", "demo", "serve", "watch", "events", "incidents", "status"))
    parser.add_argument("database", type=Path, help="local SQLite history file")
    parser.add_argument("--port", type=int, default=8766, help="loopback dashboard port")
    parser.add_argument("--cycles", type=int, default=None,
                        help="number of synthetic sequences to record (1–10)")
    parser.add_argument("--interval", type=float, default=None,
                        help="seconds to wait between observations (0–10)")
    parser.add_argument('--compare', action='store_true', help='observe a second synthetic endpoint')
    parser.add_argument("--scenario", choices=(RECOVERY, PERSISTENT_TIMEOUT),
                        help="fixed local fixture behavior; defaults to recovery")
    args = parser.parse_args()
    monitoring = args.command in ("run", "demo", "watch")
    if not monitoring and (args.cycles is not None or args.interval is not None
                           or args.compare or args.scenario is not None):
        parser.error("--cycles, --interval, --compare and --scenario apply only to run, demo and watch")
    scenario = args.scenario or RECOVERY
    cycles = 1 if args.cycles is None else args.cycles
    interval = (1.0 if cycles > 1 else 0.0) if args.interval is None else args.interval
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        if args.command == "watch":
            watch_observations(args.database, args.port, cycles, interval, compare=args.compare, scenario=scenario)
            return
        if monitoring:
            run_observations(args.database, cycles=cycles, interval=interval, compare=args.compare, scenario=scenario)
        if args.command == "status":
            targets, rows, heartbeat = read_monitor_snapshot(args.database)
            view = current_status(rows, targets=targets, heartbeat=heartbeat, now=datetime.now(timezone.utc))
            print(json.dumps(view, indent=2))
        elif args.command in ("demo", "serve"):
            serve_dashboard(args.database, args.port)
        else:
            rows = read_history(args.database)
            if args.command in ("events", "incidents"):
                rows = incident_events(rows)
                if args.command == "incidents":
                    rows = incident_windows(rows)
            print(json.dumps(rows, indent=2))
    except KeyboardInterrupt:
        parser.exit(130, "CloudForge: observation stopped; completed history is retained\n")
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
        parser.exit(1, f"CloudForge: {error}\n")


if __name__ == "__main__":
    main()
