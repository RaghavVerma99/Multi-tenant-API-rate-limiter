"""Repeatable local benchmark for the multi-tenant rate limiter.

Run against a seeded API (local uvicorn or Docker Compose). The script creates
one benchmark tenant/key per algorithm, configures a tenant-wide override with
the chosen policy, sends an HTTP workload, validates decisions against an
independent reference model, and writes a structured JSON report when asked.

This measures HTTP request latency through the full application path, not just
Redis execution time. Benchmark configuration is recorded separately from
measured results in the report.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

try:
    import redis.asyncio as redis_asyncio
except Exception:  # pragma: no cover - redis is a project dependency
    redis_asyncio = None  # type: ignore[assignment]

ALGORITHMS = ("fixed_window", "sliding_window_log", "token_bucket")
ROUTES = ("demo.resource", "demo.weighted")
DEFAULT_REFILL_RATE = "0.0001"
DEFAULT_WINDOW_SECONDS = 3600
MAX_POLICY_INT = 100_000

_METRIC_LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{[^}]*\})?\s+([^\s]+)$")


class BenchmarkSetupError(RuntimeError):
    """Setup or configuration failed before a benchmark run could start."""


def _safe_base_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path.rstrip("/"), "", ""))


def percentile(sorted_values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile (1-based rank ceil(pct/100 * n))."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil((pct / 100.0) * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def latency_summary(latencies_ms: list[float]) -> dict[str, Any]:
    if not latencies_ms:
        return {
            "count": 0,
            "min": None,
            "mean": None,
            "p50": None,
            "p95": None,
            "p99": None,
            "max": None,
        }
    ordered = sorted(latencies_ms)
    return {
        "count": len(ordered),
        "min": round(ordered[0], 4),
        "mean": round(sum(ordered) / len(ordered), 4),
        "p50": round(percentile(ordered, 50), 4),
        "p95": round(percentile(ordered, 95), 4),
        "p99": round(percentile(ordered, 99), 4),
        "max": round(ordered[-1], 4),
    }


def default_policy(
    algorithm: str,
    *,
    total_requests: int,
    weighted_cost: int,
    limit: int | None,
    window_seconds: int | None,
    capacity: int | None,
    refill_rate: str | None,
) -> dict[str, Any]:
    if algorithm in {"fixed_window", "sliding_window_log"}:
        resolved_limit = limit if limit is not None else max(1, total_requests // 2)
        resolved_window = window_seconds if window_seconds is not None else DEFAULT_WINDOW_SECONDS
        if not 1 <= resolved_limit <= MAX_POLICY_INT:
            raise BenchmarkSetupError("limit must be between 1 and 100000")
        if not 1 <= resolved_window <= 86_400:
            raise BenchmarkSetupError("window_seconds must be between 1 and 86400")
        return {
            "algorithm": algorithm,
            "limit": resolved_limit,
            "window_seconds": resolved_window,
        }
    if algorithm != "token_bucket":
        raise BenchmarkSetupError(f"unsupported algorithm: {algorithm}")
    if capacity is not None:
        resolved_capacity = capacity
    else:
        resolved_capacity = max(
            weighted_cost, max(1, total_requests // 2) * weighted_cost
        )
        resolved_capacity = min(resolved_capacity, MAX_POLICY_INT)
    resolved_rate = refill_rate if refill_rate is not None else DEFAULT_REFILL_RATE
    if not 1 <= resolved_capacity <= MAX_POLICY_INT:
        raise BenchmarkSetupError("capacity must be between 1 and 100000")
    try:
        rate_value = float(resolved_rate)
    except ValueError:
        raise BenchmarkSetupError("refill_rate must be numeric") from None
    if not math.isfinite(rate_value) or rate_value <= 0 or rate_value > MAX_POLICY_INT:
        raise BenchmarkSetupError("refill_rate must be greater than 0 and bounded")
    return {
        "algorithm": "token_bucket",
        "capacity": resolved_capacity,
        "refill_rate_per_second": resolved_rate,
    }


def evaluate_correctness(
    *,
    algorithm: str,
    policy: dict[str, Any],
    total_requests: int,
    weighted_cost: int,
    allowed: int,
    denied: int,
    errors: int,
    elapsed_seconds: float,
) -> dict[str, Any]:
    """Compare observed decision totals with an independent reference model."""
    notes: list[str] = []
    if allowed + denied + errors != total_requests:
        return {
            "passed": False,
            "checked": True,
            "reference": "response accounting",
            "actual_allowed": allowed,
            "expected_allowed_min": None,
            "expected_allowed_max": None,
            "notes": ["allowed + denied + errors does not equal total requests"],
        }
    if errors != 0:
        notes.append("one or more requests failed with transport or non-200/429 status")

    if algorithm in {"fixed_window", "sliding_window_log"}:
        if weighted_cost != 1:
            return {
                "passed": False,
                "checked": False,
                "reference": "fixed/sliding exact request count",
                "actual_allowed": allowed,
                "expected_allowed_min": None,
                "expected_allowed_max": None,
                "notes": ["weighted cost other than 1 is not supported for this algorithm"],
            }
        limit = int(policy["limit"])
        window_seconds = int(policy["window_seconds"])
        if elapsed_seconds >= window_seconds:
            return {
                "passed": False,
                "checked": False,
                "reference": "fixed/sliding exact request count",
                "actual_allowed": allowed,
                "expected_allowed_min": None,
                "expected_allowed_max": None,
                "notes": [
                    f"run lasted {elapsed_seconds:.3f}s, exceeding window_seconds={window_seconds}; "
                    "choose a window longer than the run for an exact reference"
                ],
            }
        expected = min(total_requests, limit)
        passed = errors == 0 and allowed == expected and denied == total_requests - expected
        if allowed != expected:
            notes.append(
                f"expected exactly {expected} allowed within one window, observed {allowed}"
            )
        return {
            "passed": passed,
            "checked": True,
            "reference": (
                f"single {algorithm} window of {window_seconds}s: "
                "expected allowed = min(total_requests, limit)"
            ),
            "actual_allowed": allowed,
            "expected_allowed_min": expected,
            "expected_allowed_max": expected,
            "notes": notes,
        }

    if algorithm == "token_bucket":
        capacity = int(policy["capacity"])
        refill_rate = float(policy["refill_rate_per_second"])
        cost = max(1, int(weighted_cost))
        # Total token budget available during the measured interval, with a
        # small tolerance for timer jitter and fractional token accumulation.
        budget = capacity + refill_rate * max(0.0, elapsed_seconds)
        upper = min(total_requests, int(math.floor((budget + 1e-9) / cost)))
        initial_budget = capacity
        lower = min(total_requests, int(math.floor((initial_budget + 1e-9) / cost)))
        passed = errors == 0 and lower <= allowed <= upper
        if not lower <= allowed <= upper:
            notes.append(
                f"allowed count {allowed} outside reference range [{lower}, {upper}]"
            )
        if upper != lower:
            notes.append(
                "refill allowed extra requests during the run; reference range accounts for elapsed time"
            )
        return {
            "passed": passed,
            "checked": True,
            "reference": (
                "token bucket: initial capacity + refill_rate * elapsed_seconds "
                "bounds accepted cost; denied requests consume nothing"
            ),
            "actual_allowed": allowed,
            "expected_allowed_min": lower,
            "expected_allowed_max": upper,
            "notes": notes,
        }

    raise BenchmarkSetupError(f"unsupported algorithm: {algorithm}")


def parse_metrics_sum(text: str, metric_name: str) -> float:
    total = 0.0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = _METRIC_LINE.match(line)
        if match is None or match.group(1) != metric_name:
            continue
        try:
            total += float(match.group(2))
        except ValueError:
            continue
    return total


async def _scrape_metrics(
    client: httpx.AsyncClient, admin_headers: dict[str, str]
) -> dict[str, float] | None:
    try:
        response = await client.get("/metrics", headers=admin_headers)
    except Exception:
        return None
    if response.status_code != 200:
        return None
    return {
        "decisions_total": parse_metrics_sum(response.text, "rate_limit_decisions_total"),
        "redis_errors_total": parse_metrics_sum(response.text, "rate_limit_redis_errors_total"),
    }


async def _redis_snapshot(redis_url: str | None) -> dict[str, Any] | None:
    if not redis_url or redis_asyncio is None:
        return None
    client = None
    try:
        client = redis_asyncio.Redis.from_url(
            redis_url,
            socket_connect_timeout=2,
            socket_timeout=2,
            decode_responses=True,
        )
        server = await client.info("server")
        memory = await client.info("memory")
        cluster = await client.info("cluster")
        return {
            "redis_version": server.get("redis_version"),
            "cluster_enabled": bool(int(cluster.get("cluster_enabled", 0) or 0)),
            "used_memory_bytes": int(memory.get("used_memory", 0)),
            "used_memory_human": memory.get("used_memory_human"),
        }
    except Exception as exc:
        return {"error": type(exc).__name__}
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


async def _prepare_run(
    admin_client: httpx.AsyncClient,
    admin_headers: dict[str, str],
    *,
    algorithm: str,
    policy: dict[str, Any],
) -> str:
    plans_response = await admin_client.get("/admin/v1/plans", headers=admin_headers)
    if plans_response.status_code != 200:
        raise BenchmarkSetupError(
            f"could not list plans (status {plans_response.status_code}); "
            "verify ADMIN_API_KEY and run python -m ratelimit.seed"
        )
    plans = [plan for plan in plans_response.json() if plan.get("is_active")]
    if not plans:
        raise BenchmarkSetupError(
            "no active plans found; run python -m ratelimit.seed before benchmarking"
        )
    plan_id = plans[0]["id"]

    tenant_name = f"benchmark-{algorithm}-{uuid.uuid4().hex[:8]}"
    tenant_response = await admin_client.post(
        "/admin/v1/tenants",
        headers=admin_headers,
        json={"name": tenant_name, "plan_id": plan_id},
    )
    if tenant_response.status_code != 201:
        raise BenchmarkSetupError(
            f"tenant creation failed (status {tenant_response.status_code})"
        )
    tenant_id = tenant_response.json()["id"]

    policy_response = await admin_client.put(
        f"/admin/v1/tenants/{tenant_id}/policy",
        headers=admin_headers,
        json=policy,
    )
    if policy_response.status_code != 200:
        raise BenchmarkSetupError(
            f"policy override failed (status {policy_response.status_code})"
        )

    key_response = await admin_client.post(
        f"/admin/v1/tenants/{tenant_id}/keys",
        headers=admin_headers,
        json={"name": "benchmark"},
    )
    if key_response.status_code != 201:
        raise BenchmarkSetupError(
            f"key issuance failed (status {key_response.status_code})"
        )
    return key_response.json()["secret"]


async def _run_workload(
    *,
    base_url: str,
    api_key: str,
    route: str,
    weighted_cost: int,
    total_requests: int,
    concurrency: int,
    pattern: str,
    burst_size: int,
    burst_pause_ms: float,
    timeout_seconds: float,
) -> tuple[list[tuple[int | None, float]], float]:
    records: list[tuple[int | None, float]] = []
    headers = {"X-API-Key": api_key}
    limits = httpx.Limits(
        max_connections=concurrency, max_keepalive_connections=concurrency
    )
    started = time.perf_counter()
    async with httpx.AsyncClient(
        base_url=base_url,
        headers=headers,
        limits=limits,
        timeout=httpx.Timeout(timeout_seconds),
    ) as client:
        async def one_request(_index: int) -> None:
            request_started = time.perf_counter()
            status: int | None
            try:
                if route == "demo.weighted":
                    response = await client.post(
                        "/v1/demo/weighted",
                        json={"estimated_tokens": weighted_cost},
                    )
                else:
                    response = await client.get("/v1/demo/resource")
                status = response.status_code
            except Exception:
                status = None
            elapsed_ms = (time.perf_counter() - request_started) * 1000.0
            records.append((status, elapsed_ms))

        if pattern == "burst":
            semaphore = asyncio.Semaphore(concurrency)

            async def limited_request(index: int) -> None:
                async with semaphore:
                    await one_request(index)

            for batch_start in range(0, total_requests, burst_size):
                batch = range(
                    batch_start, min(total_requests, batch_start + burst_size)
                )
                tasks = [
                    asyncio.create_task(limited_request(index)) for index in batch
                ]
                await asyncio.gather(*tasks)
                if batch_start + burst_size < total_requests and burst_pause_ms > 0:
                    await asyncio.sleep(burst_pause_ms / 1000.0)
        else:
            queue: asyncio.Queue[int] = asyncio.Queue()
            for index in range(total_requests):
                queue.put_nowait(index)

            async def worker() -> None:
                while True:
                    try:
                        index = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    await one_request(index)

            worker_count = min(concurrency, total_requests)
            await asyncio.gather(*[worker() for _ in range(worker_count)])
    elapsed = time.perf_counter() - started
    return records, elapsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark the multi-tenant rate limiter through its HTTP API."
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--admin-api-key",
        default=os.environ.get("ADMIN_API_KEY"),
        help="admin bearer credential (defaults to ADMIN_API_KEY env var; never written to the report)",
    )
    parser.add_argument(
        "--redis-url",
        default=os.environ.get("REDIS_URL"),
        help="optional Redis URL used only for memory/version observations (never written to the report)",
    )
    parser.add_argument(
        "--algorithm",
        action="append",
        choices=ALGORITHMS,
        dest="algorithms",
        help="algorithm to run; repeat for multiple (default: all for demo.resource, token_bucket for demo.weighted)",
    )
    parser.add_argument("--route", choices=ROUTES, default="demo.resource")
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--requests", type=int, default=300)
    parser.add_argument(
        "--pattern", choices=("steady", "burst"), default="steady"
    )
    parser.add_argument("--burst-size", type=int, default=20)
    parser.add_argument("--burst-pause-ms", type=float, default=10.0)
    parser.add_argument("--weighted-cost", type=int, default=1)
    parser.add_argument("--timeout-seconds", type=float, default=10.0)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--window-seconds", type=int, default=None)
    parser.add_argument("--capacity", type=int, default=None)
    parser.add_argument("--refill-rate", default=None)
    parser.add_argument(
        "--output",
        default=None,
        help="write the structured JSON report to this path",
    )
    return parser


def _validate_args(args: argparse.Namespace) -> list[str]:
    if not args.admin_api_key:
        raise BenchmarkSetupError(
            "missing admin credential: pass --admin-api-key or set ADMIN_API_KEY"
        )
    if args.concurrency < 1:
        raise BenchmarkSetupError("concurrency must be >= 1")
    if args.requests < 1:
        raise BenchmarkSetupError("requests must be >= 1")
    if args.burst_size < 1:
        raise BenchmarkSetupError("burst-size must be >= 1")
    if args.burst_pause_ms < 0:
        raise BenchmarkSetupError("burst-pause-ms must be >= 0")
    if args.timeout_seconds <= 0:
        raise BenchmarkSetupError("timeout-seconds must be > 0")
    if args.weighted_cost < 1 or args.weighted_cost > MAX_POLICY_INT:
        raise BenchmarkSetupError("weighted-cost must be between 1 and 100000")
    algorithms = list(args.algorithms or [])
    if not algorithms:
        algorithms = ["token_bucket"] if args.route == "demo.weighted" else list(ALGORITHMS)
    if args.route == "demo.weighted" and any(a != "token_bucket" for a in algorithms):
        raise BenchmarkSetupError(
            "route demo.weighted requires the token_bucket algorithm only"
        )
    return algorithms


async def _async_main(args: argparse.Namespace) -> int:
    algorithms = _validate_args(args)
    base_url = args.base_url.rstrip("/")
    admin_headers = {"Authorization": f"Bearer {args.admin_api_key}"}
    redis_before = await _redis_snapshot(args.redis_url)

    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "config": {
            "base_url": _safe_base_url(base_url),
            "route": args.route,
            "algorithms": algorithms,
            "total_requests_per_algorithm": args.requests,
            "concurrency": args.concurrency,
            "pattern": args.pattern,
            "burst_size": args.burst_size if args.pattern == "burst" else None,
            "burst_pause_ms": args.burst_pause_ms if args.pattern == "burst" else None,
            "weighted_cost": args.weighted_cost if args.route == "demo.weighted" else 1,
            "timeout_seconds": args.timeout_seconds,
            "policy_options": {
                "limit": args.limit,
                "window_seconds": args.window_seconds,
                "capacity": args.capacity,
                "refill_rate": args.refill_rate,
            },
            "redis_inspection_requested": bool(args.redis_url),
        },
        "environment": {
            "platform": platform.platform(),
            "python_version": platform.python_version(),
            "cpu_count": os.cpu_count(),
            "redis_before": redis_before,
        },
        "results": [],
    }

    async with httpx.AsyncClient(
        base_url=base_url, timeout=httpx.Timeout(args.timeout_seconds)
    ) as admin_client:
        try:
            health = await admin_client.get("/healthz")
            ready = await admin_client.get("/readyz")
            report["environment"]["healthz_status"] = health.status_code
            report["environment"]["readyz_status"] = ready.status_code
            if health.status_code != 200 or ready.status_code != 200:
                raise BenchmarkSetupError(
                    f"service is not ready (healthz={health.status_code}, readyz={ready.status_code})"
                )
        except BenchmarkSetupError:
            raise
        except Exception as exc:
            raise BenchmarkSetupError(
                f"could not reach API at {_safe_base_url(base_url)}: {type(exc).__name__}"
            ) from None

        for algorithm in algorithms:
            policy = default_policy(
                algorithm,
                total_requests=args.requests,
                weighted_cost=args.weighted_cost,
                limit=args.limit,
                window_seconds=args.window_seconds,
                capacity=args.capacity,
                refill_rate=args.refill_rate,
            )
            try:
                api_key = await _prepare_run(
                    admin_client,
                    admin_headers,
                    algorithm=algorithm,
                    policy=policy,
                )
            except BenchmarkSetupError:
                raise
            except Exception as exc:
                raise BenchmarkSetupError(
                    f"benchmark setup failed for {algorithm}: {type(exc).__name__}"
                ) from None

            metrics_before = await _scrape_metrics(admin_client, admin_headers)
            redis_run_before = await _redis_snapshot(args.redis_url)
            records, elapsed = await _run_workload(
                base_url=base_url,
                api_key=api_key,
                route=args.route,
                weighted_cost=args.weighted_cost if args.route == "demo.weighted" else 1,
                total_requests=args.requests,
                concurrency=args.concurrency,
                pattern=args.pattern,
                burst_size=args.burst_size,
                burst_pause_ms=args.burst_pause_ms,
                timeout_seconds=args.timeout_seconds,
            )
            redis_run_after = await _redis_snapshot(args.redis_url)
            metrics_after = await _scrape_metrics(admin_client, admin_headers)

            errors = sum(1 for status, _ in records if status not in (200, 429))
            allowed = sum(1 for status, _ in records if status == 200)
            denied = sum(1 for status, _ in records if status == 429)
            redis_error_responses = sum(
                1 for status, _ in records if status == 503
            )
            latencies = [latency for _, latency in records]
            correctness = evaluate_correctness(
                algorithm=algorithm,
                policy=policy,
                total_requests=args.requests,
                weighted_cost=args.weighted_cost if args.route == "demo.weighted" else 1,
                allowed=allowed,
                denied=denied,
                errors=errors,
                elapsed_seconds=elapsed,
            )
            redis_metrics: dict[str, Any] = {
                "error_responses": redis_error_responses,
                "errors_from_metrics": None,
                "decisions_from_metrics": None,
            }
            if metrics_before is not None and metrics_after is not None:
                redis_metrics["errors_from_metrics"] = max(
                    0.0,
                    metrics_after["redis_errors_total"]
                    - metrics_before["redis_errors_total"],
                )
                redis_metrics["decisions_from_metrics"] = max(
                    0.0,
                    metrics_after["decisions_total"]
                    - metrics_before["decisions_total"],
                )

            redis_run: dict[str, Any] = {}
            if isinstance(redis_run_before, dict) and "used_memory_bytes" in redis_run_before:
                after_bytes = (
                    redis_run_after.get("used_memory_bytes")
                    if isinstance(redis_run_after, dict)
                    else None
                )
                redis_run = {
                    "used_memory_before_bytes": redis_run_before["used_memory_bytes"],
                    "used_memory_after_bytes": after_bytes,
                    "used_memory_delta_bytes": (
                        after_bytes - redis_run_before["used_memory_bytes"]
                        if after_bytes is not None
                        else None
                    ),
                }
            elif isinstance(redis_run_before, dict) and "error" in redis_run_before:
                redis_run = {"error": redis_run_before["error"]}

            report["results"].append(
                {
                    "algorithm": algorithm,
                    "policy": policy,
                    "duration_seconds": round(elapsed, 4),
                    "throughput_requests_per_second": round(
                        len(records) / elapsed if elapsed > 0 else 0.0, 2
                    ),
                    "totals": {
                        "requests": len(records),
                        "allowed": allowed,
                        "denied": denied,
                        "errors": errors,
                        "redis_error_responses": redis_error_responses,
                    },
                    "latency_ms": latency_summary(latencies),
                    "redis": redis_metrics,
                    "memory": redis_run,
                    "correctness": correctness,
                }
            )

    redis_after = await _redis_snapshot(args.redis_url)
    report["environment"]["redis_after"] = redis_after
    if (
        isinstance(redis_before, dict)
        and "used_memory_bytes" in redis_before
        and isinstance(redis_after, dict)
        and "used_memory_bytes" in redis_after
    ):
        report["environment"]["redis_used_memory_delta_bytes"] = (
            redis_after["used_memory_bytes"] - redis_before["used_memory_bytes"]
        )

    correctness_passed = bool(report["results"]) and all(
        result["correctness"]["passed"] for result in report["results"]
    )
    report["summary"] = {
        "algorithms_run": len(report["results"]),
        "correctness_passed": correctness_passed,
        "note": (
            "Latency is measured per HTTP request from the benchmark client; "
            "percentiles use the nearest-rank method."
        ),
    }

    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    for result in report["results"]:
        latency = result["latency_ms"]
        totals = result["totals"]
        print(
            f"{result['algorithm']}: requests={totals['requests']} "
            f"allowed={totals['allowed']} denied={totals['denied']} "
            f"errors={totals['errors']} "
            f"throughput={result['throughput_requests_per_second']}/s "
            f"p50={latency['p50']}ms p95={latency['p95']}ms p99={latency['p99']}ms "
            f"correctness={'PASS' if result['correctness']['passed'] else 'FAIL'}"
        )
    if args.output:
        print(f"report written to {args.output}")
    return 0 if correctness_passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_async_main(args))
    except BenchmarkSetupError as exc:
        print(f"benchmark setup error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("benchmark interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
