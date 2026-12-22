"""Prometheus metrics (scraped at /metrics) and OpenTelemetry tracing setup."""
from __future__ import annotations

import os

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)
CIRCUIT_VALUE = {"closed": 0, "half_open": 1, "open": 2}


class Metrics:
    def __init__(self, registry: CollectorRegistry | None = None):
        self.registry = registry or CollectorRegistry()
        r = self.registry
        self.requests = Counter("gateway_requests_total", "Chat requests by outcome",
                                ["team", "route", "status"], registry=r)
        self.request_latency = Histogram("gateway_request_latency_seconds", "End-to-end request latency",
                                         ["route"], buckets=LATENCY_BUCKETS, registry=r)
        self.upstream_attempts = Counter("gateway_upstream_attempts_total", "Upstream attempts by outcome",
                                         ["provider", "model", "outcome"], registry=r)
        self.upstream_latency = Histogram("gateway_upstream_latency_seconds", "Latency of each upstream attempt",
                                          ["provider"], buckets=LATENCY_BUCKETS, registry=r)
        self.fallbacks = Counter("gateway_fallbacks_total", "Requests served by a target other than the first",
                                 ["route", "served_by"], registry=r)
        self.tokens = Counter("gateway_tokens_total", "Tokens used", ["team", "provider", "direction"], registry=r)
        self.cost = Counter("gateway_cost_usd_total", "Estimated spend in USD", ["team", "provider"], registry=r)
        self.store_errors = Counter("gateway_store_errors_total", "Redis or DynamoDB calls that failed",
                                    ["operation"], registry=self.registry)
        self.unrecorded_cost = Counter("gateway_unrecorded_cost_usd_total",
                                       "Spend that could not be added to a team's budget", ["team"],
                                       registry=self.registry)
        self.budget_spent = Gauge("gateway_budget_spent_usd", "Spend this month", ["team"], registry=r)
        self.budget_limit = Gauge("gateway_budget_limit_usd", "Monthly budget", ["team"], registry=r)
        self.circuit = Gauge("gateway_circuit_state", "Circuit state per target: 0 closed, 1 half-open, 2 open",
                             ["target"], registry=r)

    def set_circuit(self, target: str, state: str) -> None:
        self.circuit.labels(target).set(CIRCUIT_VALUE[state])


_tracing_ready = False


def setup_tracing(service_name: str = "llm-gateway") -> None:
    """Install the OpenTelemetry SDK once per process. Spans are exported over OTLP/HTTP when
    OTEL_EXPORTER_OTLP_ENDPOINT is set (e.g. to Jaeger in docker-compose); otherwise they're created and dropped."""
    global _tracing_ready
    if _tracing_ready:
        return
    from opentelemetry import trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _tracing_ready = True
