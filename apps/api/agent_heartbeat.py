"""Loopback-only authenticated heartbeat contract for a disposable fixture.

Separate from the existing same-process collector heartbeat. This is not a
remote/production Agent: no OS inspection, credentials on disk, or TLS.
"""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import hmac
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread

FIXTURE = "fixture-agent"
MAX_AGE = timedelta(seconds=30)


def utc_now():
    return datetime.now(timezone.utc)


def create_fixture(path: Path):
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE heartbeat (id INTEGER PRIMARY KEY CHECK(id=1), "
                   "sequence INTEGER NOT NULL, observed_at TEXT NOT NULL, received_at TEXT NOT NULL)")


def read_heartbeat(path: Path, *, now: datetime):
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT sequence, observed_at, received_at FROM heartbeat WHERE id=1").fetchone()
    if row is None:
        return {"state": "missing", "sequence": None}
    sequence, observed, received = row
    try:
        observed_at, received_at = datetime.fromisoformat(observed), datetime.fromisoformat(received)
        if (type(sequence) is not int or not 1 <= sequence <= 2**63 - 1
                or observed_at.utcoffset() is None or received_at.utcoffset() is None):
            raise ValueError("invalid saved heartbeat")
    except (ValueError, TypeError, OverflowError):
        return {"state": "invalid", "sequence": None}
    state = ("invalid" if not observed_at <= received_at <= now else
             "stale" if now - observed_at >= MAX_AGE else "fresh")
    if state == "invalid":
        return {"state": state, "sequence": None}
    return {"state": state, "sequence": sequence,
            "observed_at": observed_at.astimezone(timezone.utc).isoformat(),
            "received_at": received_at.astimezone(timezone.utc).isoformat()}


def agent_view(path: Path | None, *, now: datetime) -> dict:
    """Read the separate synthetic receiver store without creating or repairing it."""
    if path is None:
        status = {"state": "not_configured", "sequence": None}
    else:
        try:
            status = read_heartbeat(path, now=now)
        except (sqlite3.Error, OSError, ValueError):
            status = {"state": "unavailable", "sequence": None}
    return {"agent_id": FIXTURE, **status}


def accept(path: Path, report, now: datetime):
    if not isinstance(report, dict) or set(report) != {"agent_id", "sequence", "observed_at"}:
        return 400
    if report["agent_id"] != FIXTURE or type(report["sequence"]) is not int or not 1 <= report["sequence"] <= 2**63 - 1:
        return 400
    try:
        observed = datetime.fromisoformat(report["observed_at"])
        if observed.utcoffset() is None:
            return 400
        observed = observed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return 400
    if not now - MAX_AGE < observed <= now:
        return 422
    uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT sequence, observed_at FROM heartbeat WHERE id=1").fetchone()
        if previous and (report["sequence"] <= previous[0] or observed <= datetime.fromisoformat(previous[1])):
            return 409
        db.execute("INSERT INTO heartbeat VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE "
                   "SET sequence=excluded.sequence, observed_at=excluded.observed_at, received_at=excluded.received_at",
                   (report["sequence"], observed.isoformat(), now.isoformat()))
    return 204


def open_receiver(path: Path, token: str, *, clock=utc_now):
    """Bind to a transient loopback port, with an in-memory fixture token."""
    if len(token) < 32 or not token.isascii():
        raise ValueError("fixture token must be at least 32 ASCII characters")
    read_heartbeat(path, now=clock())

    class Receiver(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(2)

        def log_message(self, *_):
            pass  # Do not log headers or body.

        def respond(self, status):
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            if self.path != "/heartbeat" or self.headers.get_all("Host") != [f"127.0.0.1:{self.server.server_port}"]:
                self.respond(404)
                return
            auth = self.headers.get_all("Authorization")
            if (auth is None or len(auth) != 1 or not auth[0].isascii()
                    or not hmac.compare_digest(auth[0], "Bearer " + token)):
                self.respond(401)
                return
            sizes = self.headers.get_all("Content-Length")
            if (self.headers.get("Transfer-Encoding") is not None or sizes is None
                    or len(sizes) != 1 or not sizes[0].isascii() or not sizes[0].isdigit()
                    or len(sizes[0]) > 3 or not 0 < int(sizes[0]) <= 256
                    or self.headers.get("Content-Type") != "application/json"):
                self.respond(400)
                return
            try:
                data = self.rfile.read(int(sizes[0]))
                if len(data) != int(sizes[0]):
                    self.respond(400)
                    return
                report = json.loads(data)
                status = accept(path, report, clock())
            except (ValueError, UnicodeError, TimeoutError):
                status = 400
            except sqlite3.Error:
                status = 503
            self.respond(status)

    return HTTPServer(("127.0.0.1", 0), Receiver)


def send(port: int, token: str, report: dict) -> int:
    body = json.dumps(report).encode()
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as connection:
        connection.request("POST", "/heartbeat", body, {"Content-Type": "application/json", "Authorization": "Bearer " + token})
        with connection.getresponse() as response:
            return response.status


def exercise_fixture(path: Path):
    create_fixture(path)
    token = secrets.token_hex(32)
    with open_receiver(path, token) as receiver:
        thread = Thread(target=receiver.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            report = {"agent_id": FIXTURE, "sequence": 1, "observed_at": utc_now().isoformat()}
            if send(receiver.server_port, "not-authorized", report) != 401:
                raise RuntimeError("unauthorized heartbeat accepted")
            if send(receiver.server_port, token, report) != 204:
                raise RuntimeError("valid heartbeat rejected")
            first = read_heartbeat(path, now=utc_now())
            if send(receiver.server_port, token, report) != 409 or read_heartbeat(path, now=utc_now()) != first:
                raise RuntimeError("duplicate refreshed heartbeat")
            if read_heartbeat(path, now=utc_now() + MAX_AGE)["state"] != "stale":
                raise RuntimeError("missing fresh heartbeat was treated as fresh")
        finally:
            receiver.shutdown()
            thread.join()
    print("PASS: unauthorized rejected, authenticated heartbeat accepted, replay rejected, expired state stale")


def check():
    with TemporaryDirectory(prefix="cloudforge-agent-") as directory:
        exercise_fixture(Path(directory) / "agent.sqlite3")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo-db", type=Path, help="create a new synthetic receipt DB; never overwrite")
    args = parser.parse_args()
    if args.demo_db is None:
        check()
    else:
        try:
            exercise_fixture(args.demo_db)
        except FileExistsError:
            parser.exit(1, "CloudForge: demo DB already exists; not overwritten\n")
