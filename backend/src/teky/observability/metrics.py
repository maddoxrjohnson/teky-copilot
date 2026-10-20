import time

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["CONTENT_TYPE_LATEST", "generate_latest"]

HTTP_REQUESTS = Counter("teky_http_requests", "API requests handled", ["method", "route", "status"])
HTTP_LATENCY = Histogram(
    "teky_http_request_duration_seconds",
    "API request latency",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
TASK_DURATION = Histogram(
    "teky_task_duration_seconds",
    "Worker task run time, by how the run ended",
    ["task", "outcome"],
    # Tasks range from a quick sweep to a half-hour ingest.
    buckets=(0.1, 0.5, 1, 5, 15, 30, 60, 120, 300, 600, 900, 1800),
)
LLM_CALLS = Counter("teky_llm_calls", "LLM requests", ["model", "outcome"])
LLM_TOKENS = Counter("teky_llm_tokens", "LLM tokens billed", ["model", "kind"])
LLM_COST = Counter("teky_llm_cost_usd", "Estimated LLM spend in USD", ["model"])
APPLICATION_TRANSITIONS = Counter(
    "teky_application_transitions", "Application status changes", ["from_status", "to_status"]
)
APPLICATION_OUTCOMES = Counter(
    "teky_application_outcomes", "Outcomes recorded on submitted applications", ["outcome"]
)
OUTREACH_TRANSITIONS = Counter(
    "teky_outreach_transitions", "Outreach status changes (sent, replied, ...)", ["to_status"]
)
INGEST_RUNS = Counter("teky_ingest_runs", "Ingestion runs", ["status"])
INGEST_ITEMS = Counter("teky_ingest_items", "What ingestion runs saw and did", ["stage"])
BLOCKED_HOSTS = Counter(
    "teky_blocked_host_refusals", "Requests to a blocked platform that were refused", ["layer"]
)


class MetricsMiddleware:
    """Counts and times requests by route template, so ids in paths don't explode the labels."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status = 500

        async def send_status(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_status)
        finally:
            route = route_template(scope)
            method = scope["method"]
            HTTP_REQUESTS.labels(method, route, str(status)).inc()
            HTTP_LATENCY.labels(method, route).observe(time.perf_counter() - started)


def route_template(scope: Scope) -> str:
    """The matched route's path with its parameters put back, e.g. /api/jobs/{job_id}."""
    if scope.get("endpoint") is None:
        return "unmatched"
    segments = scope["path"].split("/")
    # From the end, since parameters come after the static prefix they might happen to match.
    for name, value in reversed(scope.get("path_params", {}).items()):
        for i in range(len(segments) - 1, -1, -1):
            if segments[i] == str(value):
                segments[i] = f"{{{name}}}"
                break
    return "/".join(segments)
