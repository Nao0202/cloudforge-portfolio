"""Bounded, process-local operational metrics for the synthetic AI gateway."""
from threading import Lock
import time

from apps.api.ai_budget import MODEL_POLICY

OUTCOMES = (
    "ok", "budget_exceeded", "rate_limited", "unavailable",
    "upstream_timeout", "invalid_response", "upstream_unknown",
    "budget_storage_unavailable", "budget_settlement_unavailable", "gateway_error",
)
BUCKETS_MS = (10, 50, 100, 250, 500, 1000)


def new_row():
    return {
        "started": 0, "in_flight": 0, "completed": 0,
        "known_upstream_attempts": 0, "unknown_attempt_requests": 0,
        "duration_ms_total": 0, "duration_ms_max": 0,
        "duration_buckets_le_ms": {str(bound): 0 for bound in BUCKETS_MS},
        "outcomes": {outcome: 0 for outcome in OUTCOMES},
        "successful_within_250ms": 0,
    }


class GatewayMetrics:
    """Only validated synthetic generation requests; no input or identity labels.

    Completion means a response decision, not successful delivery to the client.
    A fresh instance is a new process-session sample, not a restored ledger.
    """

    def __init__(self):
        self._lock = Lock()
        self._rows = {model: new_row() for model in MODEL_POLICY}

    def begin(self, model):
        started = time.monotonic_ns()
        with self._lock:
            row = self._rows[model]
            row["started"] += 1
            row["in_flight"] += 1
        return started

    def end(self, model, started, outcome, attempts):
        # Round up so an observation above a threshold is not counted below it.
        elapsed = (max(0, time.monotonic_ns() - started) + 999_999) // 1_000_000
        with self._lock:
            row = self._rows[model]
            row["in_flight"] -= 1
            row["completed"] += 1
            row["outcomes"][outcome] += 1
            if attempts is None:
                row["unknown_attempt_requests"] += 1
            else:
                row["known_upstream_attempts"] += attempts
            row["duration_ms_total"] += elapsed
            row["duration_ms_max"] = max(row["duration_ms_max"], elapsed)
            for bound in BUCKETS_MS:
                if elapsed <= bound:
                    row["duration_buckets_le_ms"][str(bound)] += 1
            if outcome == "ok" and elapsed <= 250:
                row["successful_within_250ms"] += 1

    def snapshot(self):
        with self._lock:
            models = {}
            for model, row in self._rows.items():
                result = {
                    **row, "outcomes": dict(row["outcomes"]),
                    "duration_buckets_le_ms": {
                        **row["duration_buckets_le_ms"], "+Inf": row["completed"]},
                }
                # Budget policy refusal is shown separately, not considered a
                # service reliability failure. Other outcomes remain failures.
                eligible = row["completed"] - row["outcomes"]["budget_exceeded"]
                good = row["outcomes"]["ok"]
                result["service_sample"] = {
                    "eligible": eligible, "success": good,
                    "failure": eligible - good,
                    "success_ratio": good / eligible if eligible else None,
                    "success_within_250ms_ratio":
                        row["successful_within_250ms"] / eligible if eligible else None,
                }
                models[model] = result
            return {
                "synthetic": True, "scope": "gateway_process_session",
                "population": "validated_generation_response_decisions",
                "latency_scope": "after_validation_through_response_decision",
                "models": models,
            }
