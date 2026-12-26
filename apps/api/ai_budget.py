"""In-memory, single-process reservations for fictional AI usage credits."""
from threading import Lock

# Fixed synthetic input/output token caps and fictional integer credit rates.
MODEL_POLICY = {"fast": (8, 4, 1, 2), "quality": (8, 10, 2, 3)}
DEFAULT_BUDGET = 1000
MAX_BUDGET = 1_000_000


def max_cost(model):
    n_in, n_out, rate_in, rate_out = MODEL_POLICY[model]
    return n_in * rate_in + n_out * rate_out


def usage_cost(model, usage):
    n_in, n_out, rate_in, rate_out = MODEL_POLICY[model]
    if type(usage) is not dict or set(usage) != {"input_tokens", "output_tokens"}:
        return None
    actual_in, actual_out = usage["input_tokens"], usage["output_tokens"]
    if (type(actual_in) is not int or type(actual_out) is not int or
            not 0 <= actual_in <= n_in or not 0 <= actual_out <= n_out):
        return None
    return actual_in * rate_in + actual_out * rate_out


def counters():
    return {key: 0 for key in (
        "admitted", "budget_denied", "success", "upstream_rejected", "unknown",
        "attempts", "duration_ms_total", "duration_ms_max", "input_tokens",
        "output_tokens", "spent_credits", "uncertain_credits",
    )}


class Budget:
    """A reservation and its accounting transition are atomic per process.

    Unknown results retain the full reservation as uncertain credits. No
    provider reconciliation, persistence, reset or real money is implied.
    """
    def __init__(self, limit=DEFAULT_BUDGET):
        if type(limit) is not int or not 0 <= limit <= MAX_BUDGET:
            raise ValueError("invalid fictional credit limit")
        self._limit = limit
        self._lock = Lock()
        self._active = {}
        self._reserved = self._spent = self._uncertain = 0
        self._models = {model: counters() for model in MODEL_POLICY}

    def reserve(self, model):
        amount = max_cost(model)
        with self._lock:
            row = self._models[model]
            if self._spent + self._reserved + self._uncertain + amount > self._limit:
                row["budget_denied"] += 1
                return None
            ticket = object()  # Never appears in HTTP or logs.
            self._active[ticket] = model
            self._reserved += amount
            row["admitted"] += 1
            return ticket

    def finish(self, ticket, status, result):
        with self._lock:
            # A duplicate or unknown ticket must not release/charge again.
            model = self._active.pop(ticket)
            amount = max_cost(model)
            self._reserved -= amount
            row = self._models[model]
            row["attempts"] += result["attempts"]
            row["duration_ms_total"] += result["duration_ms"]
            row["duration_ms_max"] = max(row["duration_ms_max"], result["duration_ms"])
            cost = usage_cost(model, result["usage"]) if status == 200 else None
            if cost is not None:
                self._spent += cost
                row["spent_credits"] += cost
                row["success"] += 1
                row["input_tokens"] += result["usage"]["input_tokens"]
                row["output_tokens"] += result["usage"]["output_tokens"]
                return {"charge_state": "confirmed", "simulated_cost_credits": cost}
            if (status, result["status"]) in ((429, "rate_limited"), (503, "unavailable")):
                row["upstream_rejected"] += 1
                return {"charge_state": "fixture_rejected", "simulated_cost_credits": 0}
            self._uncertain += amount
            row["uncertain_credits"] += amount
            row["unknown"] += 1
            return {"charge_state": "uncertain", "simulated_cost_credits": None}

    def snapshot(self):
        with self._lock:
            return {
                "synthetic": True, "scope": "single_process_session",
                "unit": "fictional_credits", "limit_credits": self._limit,
                "spent_credits": self._spent, "reserved_credits": self._reserved,
                "uncertain_credits": self._uncertain,
                "available_credits": self._limit - self._spent -
                self._reserved - self._uncertain,
                "models": {model: dict(row) for model, row in self._models.items()},
            }
