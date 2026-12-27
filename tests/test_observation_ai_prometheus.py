"""Prometheus text contract verified over the real local authenticated endpoint."""
from contextlib import closing
from http.client import HTTPConnection
from threading import Event
from concurrent.futures import ThreadPoolExecutor
import unittest
import subprocess
import sys
from unittest.mock import patch

from apps.api.ai_budget import Budget
from apps.api.ai_gateway import gateway_demo, request
from apps.api.ai_metrics import GatewayMetrics, OUTCOMES
from apps.api.ai_prometheus import CONTENT_TYPE, PREFIX, exposition, seconds


def scrape(port, token, path="/metrics", headers=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
        conn.request("GET", path, headers=headers if headers is not None else
                     {"Authorization": "Bearer " + token})
        response = conn.getresponse()
        return response.status, response.getheader("Content-Type"), response.read().decode()


def samples(body):
    entries = [line.rsplit(" ", 1) for line in body.splitlines() if not line.startswith("#")]
    result = {key: float(value) for key, value in entries}
    if len(result) != len(entries):
        raise AssertionError("duplicate series")
    return result


class PrometheusTests(unittest.TestCase):
    def test_zero_export_and_fixed_cardinality(self):
        with gateway_demo("success") as (port, token, fixture):
            status, content_type, body = scrape(port, token)
            self.assertEqual((status, content_type), (200, CONTENT_TYPE))
            self.assertTrue(body.endswith("\n"))
            self.assertNotIn(token, body)
            self.assertNotIn("synthetic-request", body)
            values = samples(body)
            self.assertEqual(len(values), 2 * (7 + len(OUTCOMES) + 9))
            self.assertTrue(all(v == 0 for v in values.values()))
            self.assertFalse(any("_ratio{" in key for key in values))
            self.assertEqual(fixture.calls, [])

    def test_auth_and_host_and_exact_route(self):
        with gateway_demo("success") as (port, token, _):
            self.assertEqual(scrape(port, "wrong")[0], 401)
            self.assertEqual(scrape(port, token, headers={})[0], 401)
            self.assertEqual(scrape(port, token, "/metrics?debug=1")[0], 404)
            self.assertEqual(scrape(port, token, headers={"Host": "example.test",
                             "Authorization": "Bearer " + token})[0], 404)

    def test_retry_and_policy_refusal_distinct(self):
        with gateway_demo("recover", budget_limit=16) as (p, t, fixture):
            self.assertEqual(request(p, t, "fast")[0], 200)
            self.assertEqual(request(p, t, "fast")[0], 429)
            result = samples(scrape(p, t)[2])
            self.assertEqual(result[PREFIX+'upstream_attempts_total{model="fast"}'], 2)
            self.assertEqual(result[PREFIX+'sli_eligible_total{model="fast"}'], 1)
            self.assertEqual(result[PREFIX+'sli_success_total{model="fast"}'], 1)
            self.assertEqual(result[PREFIX+'response_decisions_total{model="fast",outcome="budget_exceeded"}'], 1)
            self.assertEqual(result[PREFIX+'sli_eligible_total{model="quality"}'], 0)
            self.assertEqual(len(fixture.calls), 2)

    def test_histogram_seconds_monotonic_and_boundary(self):
        metrics = GatewayMetrics()
        with patch("apps.api.ai_metrics.time.monotonic_ns", side_effect=[0,250_000_000,0,250_000_001]):
            metrics.end("fast", metrics.begin("fast"), "ok", 1)
            metrics.end("fast", metrics.begin("fast"), "ok", 1)
        body = exposition(metrics.snapshot())
        values = samples(body)
        prefix = PREFIX + "decision_duration_seconds"
        self.assertIn("# TYPE " + prefix + " histogram", body)
        series = [(k, v) for k, v in values.items() if k.startswith(prefix+'_bucket{model="fast"')]
        self.assertEqual([k.split('le="')[1].split('"')[0] for k,v in series],
                         ["0.01","0.05","0.1","0.25","0.5","1","+Inf"])
        self.assertEqual([v for k,v in series], [0,0,0,1,2,2,2])
        self.assertEqual(values[prefix+'_count{model="fast"}'], 2)
        self.assertEqual(values[prefix+'_sum{model="fast"}'], .501)
        self.assertEqual(values[PREFIX+'sli_success_within_250ms_total{model="fast"}'], 1)
        self.assertEqual(seconds(0), "0")

    def test_unknown_attempts_do_not_become_zero_attempts(self):
        with patch("apps.api.ai_gateway.route", side_effect=RuntimeError("secret synthetic")):
            with gateway_demo("success") as (p,t,_):
                self.assertEqual(request(p,t,"fast")[0],500)
                body = scrape(p,t)[2]
                self.assertNotIn("secret synthetic", body)
                values = samples(body)
                self.assertEqual(values[PREFIX+'unknown_attempt_requests_total{model="fast"}'],1)
                self.assertEqual(values[PREFIX+'upstream_attempts_total{model="fast"}'],0)
                self.assertEqual(values[PREFIX+'sli_eligible_total{model="fast"}'],1)
                self.assertEqual(values[PREFIX+'sli_success_total{model="fast"}'],0)

    def test_read_only_repeated_scrape_and_session_reset(self):
        with gateway_demo("success") as (p,t,fixture):
            request(p,t,"fast")
            first = scrape(p,t)[2]
            self.assertEqual(first, scrape(p,t)[2])
            self.assertEqual(len(fixture.calls),1)
        with gateway_demo("success") as (p,t,_):
            self.assertTrue(all(v==0 for v in samples(scrape(p,t)[2]).values()))

    def test_in_flight_gauge_vs_completed_counter(self):
        entered, release = Event(), Event()
        class Blocking(Budget):
            def reserve(self, model):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test timeout")
                return super().reserve(model)
        with gateway_demo("success", budget=Blocking()) as (p,t,_):
            with ThreadPoolExecutor(max_workers=1) as pool:
                job = pool.submit(request,p,t,"fast")
                try:
                    self.assertTrue(entered.wait(2))
                    active = samples(scrape(p,t)[2])
                    self.assertEqual(active[PREFIX+'requests_in_flight{model="fast"}'],1)
                    self.assertEqual(active[PREFIX+'sli_eligible_total{model="fast"}'],0)
                finally:
                    release.set()
                self.assertEqual(job.result()[0],200)
            done = samples(scrape(p,t)[2])
            self.assertEqual(done[PREFIX+'requests_in_flight{model="fast"}'],0)
            self.assertEqual(done[PREFIX+'sli_eligible_total{model="fast"}'],1)

    def test_cli_real_scrape(self):
        result = subprocess.run([sys.executable, "-B", "-m", "apps.api.ai_gateway",
                                 "--scenario", "recover", "--budget", "16",
                                 "--requests", "2", "--prometheus"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        values = samples(result.stdout)
        self.assertEqual(values[PREFIX+'sli_eligible_total{model="fast"}'], 1)
        self.assertEqual(values[PREFIX+'upstream_attempts_total{model="fast"}'], 2)
