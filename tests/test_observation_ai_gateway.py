"""End-to-end synthetic AI gateway: fixed routing and explicit error semantics."""
import json
from contextlib import closing
from http.client import HTTPConnection
import unittest
from unittest.mock import patch

from apps.api.ai_gateway import (
    FIXTURE_INPUT, LOOPBACK, MAX_ATTEMPTS, gateway_demo, request, route,
)


class GatewayTests(unittest.TestCase):
    def raw(self, port, token, payload, path="/v1/generate", **headers):
        with closing(HTTPConnection(LOOPBACK, port, timeout=3)) as client:
            defaults = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
            client.request("POST", path, payload, {**defaults, **headers})
            response = client.getresponse()
            return response.status, json.loads(response.read())

    def test_two_model_aliases_and_synthetic_usage(self):
        with gateway_demo("success") as (port, token, fixture):
            first, fast = request(port, token, "fast")
            second, quality = request(port, token, "quality")
            self.assertEqual((first, second), (200, 200))
            self.assertEqual(fixture.calls, ["fixture-fast", "fixture-quality"])
            self.assertEqual(fast["usage"], {"input_tokens": 8, "output_tokens": 4})
            self.assertEqual(quality["usage"], {"input_tokens": 8, "output_tokens": 10})
            for result in (fast, quality):
                self.assertEqual(result["attempts"], 1)
                self.assertTrue(result["synthetic"])
                self.assertGreaterEqual(result["duration_ms"], 0)
                self.assertNotIn(token, json.dumps(result))

    def test_explicit_rejection_then_recovery(self):
        with gateway_demo("recover") as (port, token, fixture):
            status, result = request(port, token, "quality")
            self.assertEqual(status, 200)
            self.assertEqual(result["attempts"], 2)
            self.assertEqual(fixture.calls, ["fixture-quality"] * 2)

    def test_repeated_rejection_is_bounded_and_usage_unknown(self):
        for scenario, expected, reason in [
            ("rate-limit", 429, "rate_limited"), ("unavailable", 503, "unavailable"),
        ]:
            with self.subTest(scenario=scenario), gateway_demo(scenario) as (port, token, fixture):
                status, result = request(port, token, "fast")
                self.assertEqual((status, result["status"]), (expected, reason))
                self.assertEqual(result["attempts"], MAX_ATTEMPTS)
                self.assertEqual(len(fixture.calls), MAX_ATTEMPTS)
                self.assertIsNone(result["usage"])

    def test_timeout_and_invalid_response_never_retry(self):
        for scenario, expected in [("timeout", 504), ("invalid", 502)]:
            with self.subTest(scenario=scenario), gateway_demo(scenario) as (port, token, fixture):
                status, result = request(port, token, "fast")
                self.assertEqual(status, expected)
                self.assertEqual(result["attempts"], 1)
                self.assertEqual(len(fixture.calls), 1)
                self.assertIsNone(result["usage"])

    def test_bad_token_does_not_reach_upstream(self):
        with gateway_demo("success") as (port, token, fixture):
            status, _ = request(port, "wrong", "fast")
            self.assertEqual(status, 401)
            self.assertEqual(fixture.calls, [])

    def test_invalid_body_model_and_arbitrary_input_do_not_reach_upstream(self):
        values = [b"not json", b'{"model":"fast","model":"quality","input":"synthetic-request"}',
                  b"x" * 513, b"[]",
                  json.dumps({"model": [], "input": FIXTURE_INPUT}),
                  json.dumps({"model": "unknown", "input": FIXTURE_INPUT}),
                  json.dumps({"model": "fast", "input": "not-a-fixture"}),
                  json.dumps({"model": "fast", "input": FIXTURE_INPUT, "url": "unsupported"})]
        with gateway_demo("success") as (port, token, fixture):
            for value in values:
                with self.subTest(value=value):
                    self.assertEqual(self.raw(port, token, value)[0], 400)
            self.assertEqual(fixture.calls, [])

    def test_wrong_host_and_route_do_not_reach_upstream(self):
        with gateway_demo("success") as (port, token, fixture):
            body = json.dumps({"model": "fast", "input": FIXTURE_INPUT})
            self.assertEqual(self.raw(port, token, body, Host="other.test")[0], 404)
            self.assertEqual(self.raw(port, token, body, path="/other")[0], 404)
            self.assertEqual(fixture.calls, [])

    def test_unknown_provider_outcome_is_not_a_retry(self):
        with patch("apps.api.ai_gateway.invoke_fixture", return_value=(502, "upstream_unknown", None)) as call:
            status, result = route(1, "fast")
            self.assertEqual(status, 502)
            self.assertEqual(result["attempts"], 1)
            call.assert_called_once()
