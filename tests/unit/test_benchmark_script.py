"""Pure helper tests for scripts/benchmark.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "ratelimit_benchmark", PROJECT_ROOT / "scripts" / "benchmark.py"
)
assert _SPEC is not None and _SPEC.loader is not None
benchmark = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(benchmark)


def test_nearest_rank_percentiles_and_summary() -> None:
    values = sorted(float(value) for value in range(1, 101))

    assert benchmark.percentile(values, 50) == 50.0
    assert benchmark.percentile(values, 95) == 95.0
    assert benchmark.percentile(values, 99) == 99.0
    assert benchmark.percentile([], 95) is None

    summary = benchmark.latency_summary([1.0, 2.0, 3.0, 4.0, 100.0])
    assert summary["count"] == 5
    assert summary["p50"] == 3.0
    assert summary["p95"] == 100.0
    assert summary["p99"] == 100.0
    assert summary["max"] == 100.0


def test_safe_base_url_removes_credentials_query_and_trailing_slash() -> None:
    safe = benchmark._safe_base_url(
        "http://user:secret@example.test:8000/base/?token=abc#frag"
    )

    assert safe == "http://example.test:8000/base"
    assert "secret" not in safe
    assert "token" not in safe


def test_default_policy_values_are_bounded_and_explicit() -> None:
    fixed = benchmark.default_policy(
        "fixed_window",
        total_requests=100,
        weighted_cost=1,
        limit=None,
        window_seconds=None,
        capacity=None,
        refill_rate=None,
    )
    assert fixed == {"algorithm": "fixed_window", "limit": 50, "window_seconds": 3600}

    bucket = benchmark.default_policy(
        "token_bucket",
        total_requests=100,
        weighted_cost=2,
        limit=None,
        window_seconds=None,
        capacity=None,
        refill_rate=None,
    )
    assert bucket == {
        "algorithm": "token_bucket",
        "capacity": 100,
        "refill_rate_per_second": "0.0001",
    }

    with pytest.raises(benchmark.BenchmarkSetupError):
        benchmark.default_policy(
            "fixed_window",
            total_requests=10,
            weighted_cost=1,
            limit=0,
            window_seconds=60,
            capacity=None,
            refill_rate=None,
        )
    with pytest.raises(benchmark.BenchmarkSetupError):
        benchmark.default_policy(
            "token_bucket",
            total_requests=10,
            weighted_cost=1,
            limit=None,
            window_seconds=None,
            capacity=10,
            refill_rate="0",
        )


def test_fixed_and_sliding_correctness_requires_exact_allowed_count() -> None:
    policy = {"algorithm": "sliding_window_log", "limit": 5, "window_seconds": 60}
    passed = benchmark.evaluate_correctness(
        algorithm="sliding_window_log",
        policy=policy,
        total_requests=10,
        weighted_cost=1,
        allowed=5,
        denied=5,
        errors=0,
        elapsed_seconds=1.0,
    )
    failed = benchmark.evaluate_correctness(
        algorithm="sliding_window_log",
        policy=policy,
        total_requests=10,
        weighted_cost=1,
        allowed=6,
        denied=4,
        errors=0,
        elapsed_seconds=1.0,
    )
    too_long = benchmark.evaluate_correctness(
        algorithm="sliding_window_log",
        policy=policy,
        total_requests=10,
        weighted_cost=1,
        allowed=5,
        denied=5,
        errors=0,
        elapsed_seconds=60.0,
    )

    assert passed["passed"] is True
    assert failed["passed"] is False
    assert failed["expected_allowed_min"] == 5
    assert failed["expected_allowed_max"] == 5
    assert too_long["passed"] is False
    assert too_long["checked"] is False


def test_token_bucket_correctness_accounts_for_elapsed_refill() -> None:
    policy = {
        "algorithm": "token_bucket",
        "capacity": 10,
        "refill_rate_per_second": "2",
    }
    passed = benchmark.evaluate_correctness(
        algorithm="token_bucket",
        policy=policy,
        total_requests=20,
        weighted_cost=2,
        allowed=7,
        denied=13,
        errors=0,
        elapsed_seconds=60.0,
    )
    failed = benchmark.evaluate_correctness(
        algorithm="token_bucket",
        policy=policy,
        total_requests=20,
        weighted_cost=2,
        allowed=3,
        denied=17,
        errors=0,
        elapsed_seconds=60.0,
    )
    weighted_errors = benchmark.evaluate_correctness(
        algorithm="token_bucket",
        policy=policy,
        total_requests=20,
        weighted_cost=2,
        allowed=5,
        denied=14,
        errors=1,
        elapsed_seconds=0.1,
    )

    assert passed["passed"] is True
    assert passed["expected_allowed_min"] == 5
    assert passed["expected_allowed_max"] == 20
    assert failed["passed"] is False
    assert weighted_errors["passed"] is False


def test_parse_metrics_sum_ignores_help_and_other_metric_names() -> None:
    text = "\n".join(
        [
            "# HELP rate_limit_redis_errors_total Redis limiter errors.",
            "# TYPE rate_limit_redis_errors_total counter",
            'rate_limit_redis_errors_total{operation="eval"} 2.0',
            'rate_limit_redis_errors_total{operation="other"} 1.0',
            'rate_limit_decisions_total{algorithm="fixed_window",outcome="allowed"} 5.0',
            "rate_limit_redis_errors_total_bucket 99",
        ]
    )

    assert benchmark.parse_metrics_sum(text, "rate_limit_redis_errors_total") == 3.0
    assert benchmark.parse_metrics_sum(text, "missing_metric") == 0.0
