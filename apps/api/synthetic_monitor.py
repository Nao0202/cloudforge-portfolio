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
    PRIMARY_TARGET, REFERENCE_TARGET, create_history, incident_events, incident_windows, read_history, read_full_snapshot, record, record_heartbeat,
)
from .observation_status import current_status
from .scoped_dashboard import open_scoped_dashboard, scoped_status_payload
from .process_fixture import run_process_fixture
from .job_observation import run_job_fixture
from .resource_observation import run_resource_fixture
from .observation_receipts import deliver_local
from .project_manifest import load_manifest, target_id


RECOVERY = "recovery"
PERSISTENT_TIMEOUT = "persistent-timeout"
HTTP_503_RECOVERY = "http-503-recovery"
PERSISTENT_HTTP_503 = "persistent-http-503"
SCENARIOS = (RECOVERY, PERSISTENT_TIMEOUT, HTTP_503_RECOVERY, PERSISTENT_HTTP_503)


def validate_observation_options(cycles: int, interval: float) -> None:
    if not 1 <= cycles <= 10 or not 0 <= interval <= 10:
        raise ValueError("cycles must be 1–10 and interval must be 0–10 seconds")


def collect_observations(
    path: Path, cycles: int, interval: float, stop: Event, *, compare: bool = False,
    scenario: str = RECOVERY,
) -> None:
    """Record bounded serial observations in an initialized history file."""
    registry = read_full_snapshot(path)[-1]
    routes = ((PRIMARY_TARGET, "/health"),)
    if compare:
        routes += ((REFERENCE_TARGET, "/reference"),)
    if registry is not None and registry.get('version') == 3:
        allowed = {'primary': '/health', 'reference': '/reference'}
        routes = tuple((target_id(row), allowed[row['fixture']])
                       for row in registry['manifest']['services'])
    release = Event()
    stall = Event()
    unavailable = Event()

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/health" and stall.is_set():
                release.wait(timeout=2)
                self.close_connection = True
                return
            if self.path == "/health" and unavailable.is_set():
                self.send_response(503)
            else:
                self.send_response(200 if self.path in ("/health", "/reference") else 404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        try:
            for index in range(3 * cycles):
                failing = (index > 0 if scenario in (PERSISTENT_TIMEOUT, PERSISTENT_HTTP_503)
                           else index % 3 == 1)
                if stop.wait(interval if index else 0):
                    break
                record_heartbeat(path, datetime.now(timezone.utc))
                if failing and scenario in (RECOVERY, PERSISTENT_TIMEOUT):
                    stall.set()
                else:
                    stall.clear()
                if failing and scenario in (HTTP_503_RECOVERY, PERSISTENT_HTTP_503):
                    unavailable.set()
                else:
                    unavailable.clear()
                for target, route in routes:
                    if stop.is_set():
                        break
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=0.4)
                    try:
                        connection.request("GET", route)
                        with connection.getresponse() as response:
                            if response.status == 200:
                                outcome = Outcome.SUCCESS
                            elif response.status == 503:
                                outcome = Outcome.HTTP_503
                            else:
                                raise RuntimeError("unexpected fixture response")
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
    scenario: str = RECOVERY, process_fixture: bool = False, job_fixture: bool = False, resource_fixture: bool = False,
    scoped: bool = False, manifest=None,
) -> None:
    validate_observation_options(cycles, interval)
    if manifest is not None:
        if compare or scoped or process_fixture or job_fixture or resource_fixture:
            raise ValueError('manifest cannot be combined with other registration or fixtures')
        create_history(path, manifest=manifest)
    else:
        create_history(path, targets=configured_targets(compare), process_fixture=process_fixture,
                       job_fixture=job_fixture, resource_fixture=resource_fixture, scoped=scoped)
    collect_observations(path, cycles, interval, Event(), compare=compare, scenario=scenario)
    if process_fixture:
        run_process_fixture(path)
    if job_fixture:
        run_job_fixture(path)
    if resource_fixture:
        run_resource_fixture(path)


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
    parser.add_argument("command", choices=("run", "history", "demo", "serve", "watch", "events", "incidents", "status", "deliver-local", "process-history", "job-history", "resource-history", "run-scoped", "scope-status", "run-manifest", "serve-scope"))
    parser.add_argument("database", type=Path, help="local SQLite history file")
    parser.add_argument("--port", type=int, default=8766, help="loopback dashboard port")
    parser.add_argument("--cycles", type=int, default=None,
                        help="number of synthetic sequences to record (1–10)")
    parser.add_argument("--interval", type=float, default=None,
                        help="seconds to wait between observations (0–10)")
    parser.add_argument('--compare', action='store_true', help='observe a second synthetic endpoint')
    parser.add_argument("--scenario", choices=SCENARIOS,
                        help="fixed local fixture behavior; defaults to recovery")
    parser.add_argument("--agent-db", type=Path,
                        help="separate synthetic Agent receipt database (status and serve only)")
    parser.add_argument("--process-fixture", action="store_true", help="run fixed local child process trial (run/demo only)")
    parser.add_argument("--job-fixture", action="store_true", help="record fixed synthetic task snapshots (run/demo only)")
    parser.add_argument("--resource-fixture", action="store_true", help="record fixed synthetic resource data (run/demo only)")
    parser.add_argument("--project", help="fixed synthetic project ID (scope-status and serve-scope only)")
    parser.add_argument("--environment", help="fixed synthetic environment ID (scope-status and serve-scope only)")
    parser.add_argument("--budget-root", type=Path, help="read-only synthetic budget registry (scope-status and serve-scope only)")
    parser.add_argument("--manifest", type=Path, help="bounded synthetic registration file (run-manifest only)")
    args = parser.parse_args()
    if args.command == "run-manifest":
        if args.manifest is None or args.compare:
            parser.error("run-manifest requires --manifest and forbids --compare")
    elif args.manifest is not None:
        parser.error("--manifest applies only to run-manifest")
    if args.command in ("scope-status", "serve-scope"):
        if args.project is None or args.environment is None:
            parser.error("scope-status and serve-scope require --project and --environment")
    elif args.project is not None or args.environment is not None:
        parser.error("--project and --environment apply only to scope-status and serve-scope")
    if args.budget_root is not None and args.command not in ("scope-status", "serve-scope"):
        parser.error("--budget-root applies only to scope-status and serve-scope")
    if args.resource_fixture and args.command not in ("run", "demo"):
        parser.error("--resource-fixture applies only to run and demo")
    if args.job_fixture and args.command not in ("run", "demo"):
        parser.error("--job-fixture applies only to run and demo")
    if args.process_fixture and args.command not in ("run", "demo"):
        parser.error("--process-fixture applies only to run and demo")
    if args.agent_db is not None and args.command not in ("status", "serve"):
        parser.error("--agent-db applies only to status and serve")
    monitoring = args.command in ("run", "demo", "watch", "run-scoped", "run-manifest")
    if not monitoring and (args.cycles is not None or args.interval is not None
                           or args.compare or args.scenario is not None):
        parser.error("--cycles, --interval, --compare and --scenario apply only to run, demo, watch, run-scoped and run-manifest")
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
            run_observations(args.database, cycles=cycles, interval=interval,
                             compare=args.compare or args.command == "run-scoped", scenario=scenario,
                             process_fixture=args.process_fixture, job_fixture=args.job_fixture,
                             resource_fixture=args.resource_fixture, scoped=args.command == "run-scoped",
                             manifest=load_manifest(args.manifest) if args.manifest is not None else None)
        if args.command == "deliver-local":
            print(json.dumps(deliver_local(args.database), indent=2))
        elif args.command == "scope-status":
            print(json.dumps(scoped_status_payload(args.database, args.project, args.environment,
                                                  budget_root=args.budget_root), indent=2))
        elif args.command == "serve-scope":
            with open_scoped_dashboard(args.database, args.port, project_id=args.project,
                                       environment_id=args.environment, budget_root=args.budget_root) as server:
                show_dashboard(server)
        elif args.command == "status":
            targets, rows, heartbeat, process_rows, job_rows, resource_rows, registry = read_full_snapshot(args.database)
            view = current_status(rows, targets=targets, heartbeat=heartbeat, now=datetime.now(timezone.utc),
                                  agent_path=args.agent_db, process_rows=process_rows, job_rows=job_rows, resource_rows=resource_rows, registry=registry)
            print(json.dumps(view, indent=2))
        elif args.command == "resource-history":
            print(json.dumps(read_full_snapshot(args.database)[5] or [], indent=2))
        elif args.command == "job-history":
            print(json.dumps(read_full_snapshot(args.database)[4] or [], indent=2))
        elif args.command == "process-history":
            print(json.dumps(read_full_snapshot(args.database)[3] or [], indent=2))
        elif args.command in ("demo", "serve"):
            serve_dashboard(args.database, args.port, agent_path=args.agent_db)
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
