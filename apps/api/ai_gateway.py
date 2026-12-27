"""Closed-loop AI gateway rehearsal. Never contacts a real model or takes prompts."""
import argparse
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import secrets
import socket
from threading import Lock, Thread
import time

from apps.api.ai_budget import Budget, DEFAULT_BUDGET, MODEL_POLICY, max_cost, usage_cost
from apps.api.ai_budget_store import BudgetStorageError
from apps.api.ai_metrics import GatewayMetrics, OUTCOMES
from apps.api.ai_prometheus import CONTENT_TYPE, exposition

LOOPBACK = "127.0.0.1"
ROUTES = {"fast": "fixture-fast", "quality": "fixture-quality"}
USAGE = {deployment: MODEL_POLICY[model][:2] for model, deployment in ROUTES.items()}
SCENARIOS = {
    "success": (200,), "rate-limit": (429,), "unavailable": (503,),
    "recover": (503, 200), "timeout": ("timeout",), "invalid": ("invalid",),
}
MAX_BODY = 512
MAX_ATTEMPTS = 2
UPSTREAM_TIMEOUT = 0.25
FIXTURE_INPUT = "synthetic-request"


class InvalidInput(ValueError):
    pass


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidInput("duplicate field")
        result[key] = value
    return result


def decode(data):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        raise InvalidInput("invalid JSON") from None


class LocalHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def log_message(self, *args):
        # Request paths/headers/bodies and tokens are not telemetry.
        pass

    def reply(self, status, data):
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        self.reply_bytes(status, body, "application/json")

    def reply_bytes(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def local_host(self):
        return self.headers.get_all("Host") == [f"{LOOPBACK}:{self.server.server_port}"]

    def read_json(self):
        lengths = self.headers.get_all("Content-Length")
        if (self.headers.get_all("Transfer-Encoding") is not None or
                self.headers.get_all("Content-Type") != ["application/json"] or
                not lengths or len(lengths) != 1 or not lengths[0].isascii() or
                not lengths[0].isdigit() or len(lengths[0]) > 3):
            raise InvalidInput("invalid framing")
        size = int(lengths[0])
        if not 0 < size <= MAX_BODY:
            raise InvalidInput("invalid size")
        data = self.rfile.read(size)
        if len(data) != size:
            raise InvalidInput("short body")
        value = decode(data)
        if type(value) is not dict:
            raise InvalidInput("invalid object")
        return value


@contextmanager
def running(handler):
    with ThreadingHTTPServer((LOOPBACK, 0), handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01},
                        daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class Fixture:
    """Fixed owned synthetic endpoint and sequence; no arbitrary routes or URLs."""
    def __init__(self, scenario):
        if scenario not in SCENARIOS:
            raise ValueError("unknown fixture scenario")
        self.plan = SCENARIOS[scenario]
        self.calls = []
        self.lock = Lock()

    def handler(self):
        fixture = self

        class Upstream(LocalHandler):
            def do_POST(self):
                if self.path != "/infer" or not self.local_host():
                    return self.reply(404, {"error": "not_found"})
                try:
                    data = self.read_json()
                    if (set(data) != {"deployment", "input"} or
                            type(data["deployment"]) is not str or
                            data["deployment"] not in USAGE or
                            data["input"] != FIXTURE_INPUT):
                        raise InvalidInput("unsupported fixture input")
                except (InvalidInput, OSError):
                    return self.reply(400, {"error": "invalid_request"})
                with fixture.lock:
                    scenario = fixture.plan[min(len(fixture.calls), len(fixture.plan) - 1)]
                    fixture.calls.append(data["deployment"])
                if scenario == "timeout":
                    time.sleep(UPSTREAM_TIMEOUT * 3)
                    return
                if scenario == "invalid":
                    return self.reply(200, {"usage": "invalid"})
                if scenario != 200:
                    return self.reply(scenario, {"error": "fixture_rejected"})
                used_in, used_out = USAGE[data["deployment"]]
                return self.reply(200, {"deployment": data["deployment"],
                                        "usage": {"input_tokens": used_in,
                                                  "output_tokens": used_out}})

        return Upstream


def invoke_fixture(port, model):
    """Exactly one bounded HTTP attempt. Unknown acceptance never triggers a retry."""
    with closing(HTTPConnection(LOOPBACK, port, timeout=UPSTREAM_TIMEOUT)) as client:
        try:
            client.request("POST", "/infer", json.dumps({
                "deployment": ROUTES[model], "input": FIXTURE_INPUT}),
                {"Content-Type": "application/json"})
            response = client.getresponse()
            status = response.status
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                return 502, "invalid_response", None
            value = decode(body)
        except (TimeoutError, socket.timeout):
            return 504, "upstream_timeout", None
        except (OSError, HTTPException, InvalidInput):
            return 502, "upstream_unknown", None
    # Only the synthetic fixture makes this explicit no-work acknowledgement.
    if status in (429, 503) and value == {"error": "fixture_rejected"}:
        return status, "rate_limited" if status == 429 else "unavailable", None
    if (status != 200 or type(value) is not dict or
            set(value) != {"deployment", "usage"} or
            value["deployment"] != ROUTES[model]):
        return 502, "invalid_response", None
    usage = value["usage"]
    if usage_cost(model, usage) is None:
        return 502, "invalid_response", None
    return 200, "ok", usage


def route(port, model):
    started = time.monotonic()
    for attempt in range(1, MAX_ATTEMPTS + 1):
        status, reason, usage = invoke_fixture(port, model)
        # Fixture 429/503 means rejected before work. No retry after timeout,
        # invalid/unknown response; real provider retries require idempotency.
        if status not in (429, 503) or attempt == MAX_ATTEMPTS:
            break
    return status, {
        "model": model, "status": reason, "attempts": attempt,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "usage": usage, "synthetic": True,
    }


def gateway_handler(port, token, budget):
    metrics = GatewayMetrics()

    class Gateway(LocalHandler):
        def authorized(self, path):
            if self.path != path or not self.local_host():
                self.reply(404, {"error": "not_found"})
                return False
            auth = self.headers.get_all("Authorization")
            if (not auth or len(auth) != 1 or not auth[0].isascii() or
                    not hmac.compare_digest(auth[0], "Bearer " + token)):
                self.reply(401, {"error": "unauthorized"})
                return False
            return True

        def do_GET(self):
            if self.path == "/metrics":
                if self.authorized("/metrics"):
                    return self.reply_bytes(200, exposition(metrics.snapshot()).encode("utf-8"),
                                            CONTENT_TYPE)
                return
            if self.path == "/v1/metrics":
                if self.authorized("/v1/metrics"):
                    return self.reply(200, metrics.snapshot())
                return
            if self.authorized("/v1/usage"):
                try:
                    snapshot = budget.snapshot()
                except BudgetStorageError:
                    return self.reply(503, {"error": "budget_storage_unavailable"})
                return self.reply(200, snapshot)

        def do_POST(self):
            if not self.authorized("/v1/generate"):
                return
            try:
                data = self.read_json()
                if (set(data) != {"model", "input"} or type(data["model"]) is not str or
                        data["model"] not in ROUTES or data["input"] != FIXTURE_INPUT):
                    raise InvalidInput("unsupported request")
            except (InvalidInput, OSError):
                return self.reply(400, {"error": "invalid_request"})
            model = data["model"]
            started = metrics.begin(model)
            outcome, attempts = "gateway_error", None
            try:
                status, result = self.generate(model)
                outcome = result.get("status", result.get("error"))
                if outcome not in OUTCOMES:
                    raise RuntimeError("unexpected response decision")
                attempts = result["attempts"]
            except Exception:
                # A dispatch may already have occurred. Do not repeat it, release
                # a reservation, or log payloads/exception details.
                outcome, attempts = "gateway_error", None
                status, result = 500, {"error": outcome, "charge_state": "uncertain"}
            finally:
                metrics.end(model, started, outcome, attempts)
            return self.reply(status, result)

        def generate(self, model):
            try:
                ticket = budget.reserve(model)
            except BudgetStorageError:
                return 503, {"error": "budget_storage_unavailable", "attempts": 0}
            if ticket is None:
                return 429, {"model": model, "status": "budget_exceeded",
                             "attempts": 0, "duration_ms": 0, "usage": None,
                             "synthetic": True, "charge_state": "not_sent",
                             "simulated_cost_credits": 0}
            status, result = route(port, model)
            try:
                accounting = budget.finish(ticket, status, result)
            except BudgetStorageError:
                # Do not retry or claim no charge after a dispatched request.
                return 503, {"error": "budget_settlement_unavailable",
                             "charge_state": "uncertain", "attempts": result["attempts"]}
            return status, {**result, **accounting}

    return Gateway


@contextmanager
def gateway_demo(scenario, budget_limit=DEFAULT_BUDGET, *, budget=None):
    if budget is None:
        budget = Budget(budget_limit)
    fixture = Fixture(scenario)
    token = secrets.token_hex(32)
    with running(fixture.handler()) as upstream:
        with running(gateway_handler(upstream.server_port, token, budget)) as gateway:
            yield gateway.server_port, token, fixture


def request(port, token, model):
    with closing(HTTPConnection(LOOPBACK, port, timeout=3)) as client:
        client.request("POST", "/v1/generate",
                       json.dumps({"model": model, "input": FIXTURE_INPUT}),
                       {"Content-Type": "application/json", "Authorization": "Bearer " + token})
        response = client.getresponse()
        return response.status, decode(response.read(MAX_BODY + 1))


def usage_snapshot(port, token):
    with closing(HTTPConnection(LOOPBACK, port, timeout=3)) as client:
        client.request("GET", "/v1/usage", headers={"Authorization": "Bearer " + token})
        response = client.getresponse()
        return response.status, decode(response.read(4097))



def metrics_snapshot(port, token):
    with closing(HTTPConnection(LOOPBACK, port, timeout=3)) as client:
        client.request("GET", "/v1/metrics", headers={"Authorization": "Bearer " + token})
        response = client.getresponse()
        return response.status, decode(response.read(8193))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, default="success")
    parser.add_argument("--model", choices=ROUTES, default="fast")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET,
                        help="session limit of fictional credits (not currency)")
    parser.add_argument("--requests", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--prometheus", action="store_true",
                        help="emit authenticated local Prometheus text instead of JSON")
    args = parser.parse_args()
    try:
        Budget(args.budget)
    except ValueError as error:
        parser.error(str(error))
    expected = {"success": 200, "recover": 200, "rate-limit": 429,
                "unavailable": 503, "timeout": 504, "invalid": 502}
    remaining = args.budget
    observations = []
    with gateway_demo(args.scenario, budget_limit=args.budget) as (port, token, fixture):
        for _ in range(args.requests):
            status, result = request(port, token, args.model)
            charge = max_cost(args.model)
            wanted = expected[args.scenario] if remaining >= charge else 429
            if wanted == 429 and remaining < charge:
                if result["status"] != "budget_exceeded" or result["attempts"] != 0:
                    return 1
            elif args.scenario in ("rate-limit", "unavailable"):
                if result["charge_state"] != "fixture_rejected":
                    return 1
            else:
                expected_state = "confirmed" if wanted == 200 else "uncertain"
                if result["charge_state"] != expected_state:
                    return 1
                remaining -= charge
            if status != wanted:
                return 1
            observations.append({"http_status": status, **result})
        snapshot_status, snapshot = usage_snapshot(port, token)
        if snapshot_status != 200 or snapshot["available_credits"] != remaining:
            return 1
        metrics_status, telemetry = metrics_snapshot(port, token)
        if metrics_status != 200:
            return 1
        if args.prometheus:
            with closing(HTTPConnection(LOOPBACK, port, timeout=3)) as client:
                client.request("GET", "/metrics", headers={"Authorization": "Bearer " + token})
                response = client.getresponse()
                if response.status != 200 or response.getheader("Content-Type") != CONTENT_TYPE:
                    return 1
                body = response.read(16385)
                if len(body) > 16384:
                    return 1
                print(body.decode("utf-8"), end="")
        elif args.requests == 1:
            print(json.dumps({**observations[0], "budget": snapshot,
                              "metrics": telemetry}, indent=2))
        else:
            print(json.dumps({"requests": observations, "budget": snapshot,
                              "metrics": telemetry}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
