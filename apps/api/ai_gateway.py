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

LOOPBACK = "127.0.0.1"
ROUTES = {"fast": "fixture-fast", "quality": "fixture-quality"}
USAGE = {"fixture-fast": (8, 4), "fixture-quality": (8, 10)}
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
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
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
    if (type(usage) is not dict or set(usage) != {"input_tokens", "output_tokens"} or
            any(type(n) is not int or not 0 <= n <= 100 for n in usage.values())):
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


def gateway_handler(port, token):
    class Gateway(LocalHandler):
        def do_POST(self):
            if self.path != "/v1/generate" or not self.local_host():
                return self.reply(404, {"error": "not_found"})
            auth = self.headers.get_all("Authorization")
            if (not auth or len(auth) != 1 or not auth[0].isascii() or
                    not hmac.compare_digest(auth[0], "Bearer " + token)):
                return self.reply(401, {"error": "unauthorized"})
            try:
                data = self.read_json()
                if (set(data) != {"model", "input"} or type(data["model"]) is not str or
                        data["model"] not in ROUTES or data["input"] != FIXTURE_INPUT):
                    raise InvalidInput("unsupported request")
            except (InvalidInput, OSError):
                return self.reply(400, {"error": "invalid_request"})
            status, result = route(port, data["model"])
            return self.reply(status, result)

    return Gateway


@contextmanager
def gateway_demo(scenario):
    fixture = Fixture(scenario)
    token = secrets.token_hex(32)
    with running(fixture.handler()) as upstream:
        with running(gateway_handler(upstream.server_port, token)) as gateway:
            yield gateway.server_port, token, fixture


def request(port, token, model):
    with closing(HTTPConnection(LOOPBACK, port, timeout=3)) as client:
        client.request("POST", "/v1/generate",
                       json.dumps({"model": model, "input": FIXTURE_INPUT}),
                       {"Content-Type": "application/json", "Authorization": "Bearer " + token})
        response = client.getresponse()
        return response.status, decode(response.read(MAX_BODY + 1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, default="success")
    parser.add_argument("--model", choices=ROUTES, default="fast")
    args = parser.parse_args()
    with gateway_demo(args.scenario) as (port, token, fixture):
        status, result = request(port, token, args.model)
        print(json.dumps({"http_status": status, **result}, indent=2))
    expected = {"success": 200, "recover": 200, "rate-limit": 429,
                "unavailable": 503, "timeout": 504, "invalid": 502}
    return int(status != expected[args.scenario])


if __name__ == "__main__":
    raise SystemExit(main())
