"""Prometheus metrics exposed by the gateway.

Each app instance owns its registry, so tests can create several gateways
in one process without the metrics colliding.
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, disable_created_metrics

# The *_created timestamp series double the scrape size and are not used.
disable_created_metrics()


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()

        self.requests = Counter(
            "gateway_requests_total",
            "Chat completion requests by final outcome.",
            ["outcome"],
            registry=self.registry,
        )
        self.inflight = Gauge(
            "gateway_inflight_requests",
            "Requests accepted and not finished yet (running or queued in the backend).",
            registry=self.registry,
        )
        self.duration = Histogram(
            "gateway_request_duration_seconds",
            "Time from request accepted to last byte sent, for admitted requests.",
            ["outcome"],
            buckets=(0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120),
            registry=self.registry,
        )
        self.ttft = Histogram(
            "gateway_ttft_seconds",
            "Time to first generated token (streaming requests only).",
            buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30),
            registry=self.registry,
        )
        self.generation_speed = Histogram(
            "gateway_generation_tokens_per_second",
            "Per-request generation speed after the first token (streaming only).",
            buckets=(1, 2, 5, 10, 15, 20, 30, 50, 100, 200),
            registry=self.registry,
        )
        self.prompt_tokens = Counter(
            "gateway_prompt_tokens_total",
            "Prompt tokens reported by the backend.",
            registry=self.registry,
        )
        self.completion_tokens = Counter(
            "gateway_completion_tokens_total",
            "Generated tokens reported by the backend.",
            registry=self.registry,
        )
