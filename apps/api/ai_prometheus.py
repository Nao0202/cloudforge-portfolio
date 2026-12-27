"""Prometheus 0.0.4 text projection of a single synthetic gateway snapshot."""
from apps.api.ai_metrics import BUCKETS_MS, OUTCOMES
from apps.api.ai_budget import MODEL_POLICY

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
PREFIX = "cloudforge_ai_gateway_"


def seconds(milliseconds):
    whole, fraction = divmod(milliseconds, 1000)
    return f"{whole}.{fraction:03d}".rstrip("0").rstrip(".")


def exposition(snapshot):
    """Only fixed metric/label names and allowlisted model/outcome values."""
    lines = []
    models = snapshot["models"]

    def family(name, kind, help_text):
        metric = PREFIX + name
        lines.extend((f"# HELP {metric} {help_text}", f"# TYPE {metric} {kind}"))
        return metric

    def sample(metric, model, value, suffix=""):
        lines.append(f'{metric}{{model="{model}"{suffix}}} {value}')

    for name, kind, help_text, get_value in (
        ("requests_started_total", "counter", "Validated generation requests started.",
         lambda row: row["started"]),
        ("requests_in_flight", "gauge", "Validated generation requests in flight.",
         lambda row: row["in_flight"]),
        ("upstream_attempts_total", "counter", "Known upstream HTTP attempts.",
         lambda row: row["known_upstream_attempts"]),
        ("unknown_attempt_requests_total", "counter", "Requests with unknown upstream attempt count.",
         lambda row: row["unknown_attempt_requests"]),
        ("sli_eligible_total", "counter", "Response decisions excluding budget policy refusal.",
         lambda row: row["service_sample"]["eligible"]),
        ("sli_success_total", "counter", "Eligible response decisions with successful outcome.",
         lambda row: row["service_sample"]["success"]),
        ("sli_success_within_250ms_total", "counter", "Successful eligible decisions within 250ms.",
         lambda row: row["successful_within_250ms"]),
    ):
        metric = family(name, kind, help_text)
        for model in MODEL_POLICY:
            sample(metric, model, get_value(models[model]))

    metric = family("response_decisions_total", "counter",
                    "Validated generation response decisions by fixed outcome.")
    for model in MODEL_POLICY:
        for outcome in OUTCOMES:
            sample(metric, model, models[model]["outcomes"][outcome],
                   f',outcome="{outcome}"')

    metric = family("decision_duration_seconds", "histogram",
                    "Validation-complete to response-decision duration rounded up to milliseconds.")
    for model in MODEL_POLICY:
        row = models[model]
        for bound in BUCKETS_MS:
            sample(metric + "_bucket", model, row["duration_buckets_le_ms"][str(bound)],
                   f',le="{seconds(bound)}"')
        sample(metric + "_bucket", model, row["completed"], ',le="+Inf"')
        sample(metric + "_sum", model, seconds(row["duration_ms_total"]))
        sample(metric + "_count", model, row["completed"])
    return "\n".join(lines) + "\n"
