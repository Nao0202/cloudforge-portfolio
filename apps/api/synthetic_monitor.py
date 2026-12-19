"""Run and read a CloudForge observation workflow using only a local fixture."""
import argparse
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from threading import Event, Thread

from .observation import Outcome, Report
from .observation_dashboard import serve_dashboard
from .observation_history import create_history, read_history, record


def run_observations(path: Path) -> None:
    create_history(path)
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
            self.send_response(200 if self.path == "/health" else 404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        try:
            for is_stalled in (False, True, False):
                if is_stalled:
                    stall.set()
                else:
                    stall.clear()
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=0.4)
                try:
                    connection.request("GET", "/health")
                    with connection.getresponse() as response:
                        if response.status != 200:
                            raise RuntimeError("unexpected fixture response")
                    outcome = Outcome.SUCCESS
                except TimeoutError:
                    outcome = Outcome.TIMEOUT
                finally:
                    connection.close()
                finished = datetime.now(timezone.utc)
                record(path, Report(outcome, observed_at=finished, received_at=finished))
        finally:
            release.set()
            server.shutdown()
            worker.join()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "history", "demo", "serve"))
    parser.add_argument("database", type=Path, help="local SQLite history file")
    parser.add_argument("--port", type=int, default=8766, help="loopback dashboard port")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        if args.command in ("run", "demo"):
            run_observations(args.database)
        if args.command in ("demo", "serve"):
            serve_dashboard(args.database, args.port)
        else:
            print(json.dumps(read_history(args.database), indent=2))
    except (OSError, sqlite3.Error, RuntimeError) as error:
        parser.exit(1, f"CloudForge: {error}\n")


if __name__ == "__main__":
    main()
