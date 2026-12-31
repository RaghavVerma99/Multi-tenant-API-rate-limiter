"""Bounded-label Prometheus metrics for the rate limiter service."""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)

from .policies import ALGORITHMS

DECISION_OUTCOMES = ("allowed", "denied", "error")
REDIS_OPERATIONS = ("eval",)
POLICY_RESOLUTION_ERROR_REASONS = ("database_unavailable", "missing_policy")

_DECISION_DURATION_BUCKETS = (
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
)


class ServiceMetrics:
    """App-scoped Prometheus registry with bounded label sets only."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.decisions = Counter(
            "rate_limit_decisions_total",
            "Rate-limit decisions recorded by the service.",
            ["algorithm", "outcome"],
            registry=self.registry,
        )
        self.decision_duration = Histogram(
            "rate_limit_decision_duration_seconds",
            "Seconds spent resolving policy and performing the Redis limiter decision.",
            ["algorithm"],
            buckets=_DECISION_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.redis_errors = Counter(
            "rate_limit_redis_errors_total",
            "Redis limiter errors recorded by the service.",
            ["operation"],
            registry=self.registry,
        )
        self.policy_resolution_errors = Counter(
            "rate_limit_policy_resolution_errors_total",
            "Effective-policy resolution failures recorded by the service.",
            ["reason"],
            registry=self.registry,
        )

    def record_decision(
        self,
        *,
        algorithm: str,
        outcome: str,
        duration_seconds: float,
    ) -> None:
        safe_algorithm = algorithm if algorithm in ALGORITHMS else "unknown"
        safe_outcome = outcome if outcome in DECISION_OUTCOMES else "error"
        bounded_duration = max(0.0, float(duration_seconds))
        self.decisions.labels(algorithm=safe_algorithm, outcome=safe_outcome).inc()
        self.decision_duration.labels(algorithm=safe_algorithm).observe(
            bounded_duration
        )

    def record_redis_error(self, operation: str = "eval") -> None:
        safe_operation = operation if operation in REDIS_OPERATIONS else "other"
        self.redis_errors.labels(operation=safe_operation).inc()

    def record_policy_resolution_error(self, reason: str) -> None:
        safe_reason = (
            reason if reason in POLICY_RESOLUTION_ERROR_REASONS else "other"
        )
        self.policy_resolution_errors.labels(reason=safe_reason).inc()

    def render(self) -> bytes:
        return generate_latest(self.registry)


__all__ = ["CONTENT_TYPE_LATEST", "ServiceMetrics"]
