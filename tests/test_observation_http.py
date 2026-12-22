"""End-to-end check of observation policy with a local synthetic HTTP service."""
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
import unittest

from apps.api.observation import Assessment, Outcome, Report, State, assess


class ObservationHttpTest(unittest.TestCase):
    def test_timeout_and_late_success_are_not_definitive_outages(self):
        reached_slow = Event()
        release_slow = Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/slow":
                    reached_slow.set()
                    # Deliberately withhold headers; no external target or data.
                    release_slow.wait(timeout=5)
                    return
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()

            def probe(path, timeout):
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)
                try:
                    conn.request("GET", path)
                    with conn.getresponse() as response:
                        self.assertEqual(response.status, 200)
                    outcome = Outcome.SUCCESS
                except TimeoutError:
                    outcome = Outcome.TIMEOUT
                finally:
                    conn.close()
                return outcome

            # Use a fixed observation clock; only the HTTP timeout is real time.
            stamp = datetime(2026, 12, 17, tzinfo=timezone.utc)
            max_age = timedelta(seconds=60)
            try:
                success = Report(probe("/ok", 2), stamp, stamp)
                self.assertEqual(assess(success, now=stamp, max_age=max_age),
                                 Assessment(State.OK, "probe_succeeded"))

                timeout = Report(probe("/slow", 0.5), stamp, stamp)
                self.assertTrue(reached_slow.is_set(), "server did not receive the slow request")
                self.assertEqual(assess(timeout, now=stamp, max_age=max_age),
                                 Assessment(State.DEGRADED, "probe_timeout"))
                self.assertIs(probe("/ok", 2), Outcome.SUCCESS)

                arrived_late = stamp + max_age
                delayed = Report(success.outcome, success.observed_at, arrived_late)
                self.assertEqual(assess(delayed, now=arrived_late, max_age=max_age),
                                 Assessment(State.UNKNOWN, "stale_report"))
            finally:
                release_slow.set()
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
