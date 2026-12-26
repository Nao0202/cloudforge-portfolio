"""Check the local synthetic MVP end to end without Docker or external services."""
from http.client import HTTPConnection
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from apps.api.observation_dashboard import open_dashboard


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def monitor(database, command, *options):
    result = subprocess.run(
        [sys.executable, "-m", "apps.api.synthetic_monitor", command, str(database), *options],
        capture_output=True, text=True, timeout=15,
    )
    require(result.returncode == 0, f"{command} exited with code {result.returncode}")
    return json.loads(result.stdout)


def dashboard(database, path="/"):
    with open_dashboard(database, 0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            connection.request("GET", path)
            with connection.getresponse() as response:
                require(response.status == 200, f"dashboard returned HTTP {response.status}")
                return response.read().decode("utf-8")
        finally:
            connection.close()
            server.shutdown()
            worker.join()


def check():
    with TemporaryDirectory(prefix="cloudforge-smoke-") as directory:
        database = Path(directory) / "observations.sqlite3"
        written = monitor(database, "run", "--compare")
        original = database.read_bytes()
        reopened = monitor(database, "history")
        require(written == reopened, "reopened history differs from recorded observations")
        require([(row["target"], row["state"]) for row in reopened] == [
            ("primary", "OK"), ("reference", "OK"),
            ("primary", "DEGRADED"), ("reference", "OK"),
            ("primary", "OK"), ("reference", "OK"),
        ], "unexpected observation states or ordering")
        events = monitor(database, "events")
        require([(event["target"], event["kind"]) for event in events] == [
            ("primary", "probe_timeout"), ("primary", "probe_recovered"),
        ], "unexpected timeout or response recovery events")
        page = dashboard(database)
        require(page.count('data-event="probe_timeout"') == 1, "dashboard timeout missing or duplicated")
        require(page.count('data-event="probe_recovered"') == 1, "dashboard recovery missing or duplicated")
        require(database.read_bytes() == original, "viewing the history modified the database")
        persistent = Path(directory) / "persistent.sqlite3"
        monitor(persistent, "run", "--compare", "--scenario", "persistent-timeout")
        original = persistent.read_bytes()
        windows = monitor(persistent, "incidents")
        require(len(windows) == 1 and windows[0]["target"] == "primary"
                and windows[0]["response_observed_at"] is None,
                "persistent timeout did not leave exactly one open primary incident")
        view = json.loads(dashboard(persistent, "/status.json"))
        require([(target["target"], target["state"]) for target in view["targets"]] == [
            ("primary", "DEGRADED"), ("reference", "OK"),
        ], "local status JSON did not isolate the ongoing timeout")
        page = dashboard(persistent)
        require(' data-event="probe_recovered"' not in page and "応答再確認なし" in page,
                "dashboard displayed a recovery for an open incident")
        require(persistent.read_bytes() == original, "reading the open incident modified the database")
        for fixture, expected in (
            (database, ["probe_timeout", "probe_recovered"]),
            (persistent, ["probe_timeout"]),
        ):
            receipts = monitor(fixture, "deliver-local")
            require([r["kind"] for r in receipts["newly_recorded"]] == expected,
                    "local receipt events differ from fixture history")
            require(monitor(fixture, "deliver-local") == {
                "newly_recorded": [], "total_receipts": len(expected),
            }, "repeated local delivery recorded a duplicate")
    print("PASS: primary OK -> DEGRADED -> OK; reference OK x3")
    print("PASS: 6 reopened SQLite rows, one timeout and one recovery, read-only HTTP dashboard")
    print("PASS: persistent timeout stays open; local JSON shows only primary degraded")
    print("PASS: local receipts persist across separate CLI runs without duplicates")


if __name__ == "__main__":
    try:
        check()
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"CloudForge smoke check failed: {error}", file=sys.stderr)
        sys.exit(1)
