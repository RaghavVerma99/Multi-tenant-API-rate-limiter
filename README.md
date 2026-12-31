# Multi-tenant API rate limiter

## Project goal

Build a small, deployable API service that applies configurable quotas to multiple tenants and their API keys. It should support short bursts, return useful quota information to clients, and expose safe aggregate usage metrics. The project compares three Redis-backed algorithms so the design can be explained with measured evidence.

The project is backend-first. The first version has a FastAPI control API, PostgreSQL for tenant and policy configuration, and Redis for atomic request decisions. It does not need a frontend or an external payment or AI provider.

## Why this project is worth building

Rate limiting protects service availability, databases, third-party APIs, and model-provider spend. A per-process counter becomes inconsistent when requests land on different API instances. A shared Redis store gives instances common limiter state, while an atomic Lua script keeps the read-decide-update operation together. Redis documents this pattern for fixed windows, sliding windows, and token buckets. See [Redis rate limiter guidance](https://redis.io/docs/latest/develop/use-cases/rate-limiter/) and the [redis-py token bucket example](https://redis.io/docs/latest/develop/use-cases/rate-limiter/redis-py/).

This is also a useful AI-platform exercise. An optional later milestone can add weighted quotas for model requests, such as requests per minute plus estimated or reported tokens per minute. The first version can simulate a model endpoint without calling a paid provider.

## Planned capabilities

- Tenant and API-key identity with plan defaults and tenant/API-key overrides, including route-specific overrides
- Fixed-window counter, sliding-window log, and token-bucket algorithms
- Configurable sustained quota and explicit burst capacity through token bucket only
- Atomic Redis decisions implemented with Lua
- `429 Too Many Requests` responses with `Retry-After`
- Tenant-facing usage views and low-cardinality service metrics
- Redis outage behavior that always fails closed for protected routes and is tested
- A repeatable local benchmark that reports latency, decisions, and correctness

Policy resolution uses one effective policy in the order `route-specific API-key override → API-key override → route-specific tenant override → tenant override → plan default`. The plan chooses tenant or API-key scope. Tenant overrides always use tenant scope, and API-key overrides always use key scope. There is no service-default fallback. See [the API contract](API_CONTRACT.md) and [the architecture](ARCHITECTURE.md) for settled v1 semantics.

## Proposed stack

| Part | Choice |
|---|---|
| HTTP API | Python 3.12+ and FastAPI |
| Persistent configuration | PostgreSQL and SQLAlchemy 2 async |
| Shared limiter state | Redis and redis-py asyncio |
| Atomic algorithms | Redis Lua scripts |
| Tests | pytest, pytest-asyncio, and httpx |
| Local services | Docker Compose |
| Metrics | Prometheus-compatible counters and histograms, plus a tenant-scoped usage endpoint |

These choices are a proposal for this project, not requirements from the standards. Keep the first implementation small and record changes in `DECISIONS.md`.

## Algorithm comparison at a glance

| Algorithm | State | Strength | Cost or limitation | Best demonstration use |
|---|---|---|---|---|
| Fixed-window counter | One expiring counter per identity and time bucket | Very small memory use and simple operations | A client can use quota at the end of one bucket and again at the beginning of the next | Baseline quota and cost comparison |
| Sliding-window log | Sorted set of request timestamps | Exact rolling-window count | Memory grows with accepted request volume in the active window | Precision-sensitive policy |
| Token bucket | Token count and last-refill time | Explicit, bounded bursts with a sustained refill rate | More state and arithmetic per request | Interactive APIs and AI workloads with known burst needs |

Redis describes the sliding-window log as exact and more memory-intensive, and the sliding-window counter as near-exact with lower state. The project starts with fixed-window and sliding-window log because their behavior is easy to compare. Token bucket provides the explicit burst rule. See [Redis algorithm examples](https://redis.io/docs/latest/develop/use-cases/rate-limiter/redis-py/).

## First version boundaries

Included in the first version:

1. Create a tenant and issue an API key through protected admin routes. Plans are seeded and read-only over HTTP.
2. Authenticate a demo request using `X-API-Key`.
3. Select an algorithm and effective tenant/key/route policy.
4. Run an atomic decision in Redis.
5. Return an allowed response or a structured 429 response.
6. Show the tenant its own recent aggregate usage.
7. Compare algorithms with deterministic unit/integration tests and a repeatable load script.

Deferred until the core works:

- Distributed plan editing UI
- Redis Cluster deployment and cross-slot scripting
- Global quotas spanning multiple Redis regions
- Model-provider integrations and billing reconciliation
- Adaptive limits driven by AI or traffic forecasts
- A general-purpose policy language

## Local run

The service implements the full release-1 path: PostgreSQL control plane and
identity, policy resolution with overrides, atomic Redis Lua decisions for the
three algorithms, weighted token-bucket requests, tenant usage, admin-protected
Prometheus metrics, failure-injection tests, a repeatable benchmark, and a
production-style container/Compose definition.

```text
1. Create and activate a Python 3.12+ virtual environment.
2. Install the package and test tools: pip install -e ".[dev]"
3. Copy .env.example to .env and fill the empty values with local-only credentials and connection URLs.
4. Start PostgreSQL and Redis: docker compose up -d postgres redis
5. Apply the schema: python -m ratelimit.db
6. Seed demo plans (idempotent): python -m ratelimit.seed
7. Start the API: uvicorn ratelimit.main:create_app --factory --loop ratelimit.loop:selector_loop_factory --host 127.0.0.1 --port 8000
8. Check GET /healthz and GET /readyz.
9. Run pytest. Live integration tests also need RUN_INTEGRATION=1 and running services.
```

The `--loop ratelimit.loop:selector_loop_factory` flag is required on Windows
because psycopg async requires a selector loop there; it is harmless on Linux.

## Docker Compose and deployment

To run the complete local stack (PostgreSQL, Redis, and the API image) with
loopback-only published ports, healthchecks, startup dependencies, and a
persistent PostgreSQL volume:

```powershell
Copy-Item .env.example .env
# Set ADMIN_API_KEY, POSTGRES_PASSWORD, and REDIS_PASSWORD locally.
docker compose build
docker compose up -d
docker compose run --rm api python -m ratelimit.seed
```

Then check `GET /healthz`, `GET /readyz`, admin routes, `GET /metrics` with the
admin bearer credential, and stop with `docker compose down`. See
[DEPLOYMENT.md](DEPLOYMENT.md) for exact smoke-test commands, the production
image details (multi-stage, non-root, no baked secrets, graceful shutdown), and
the deployment/security checklist.

## Tenant usage behavior

`GET /v1/usage` is a protected route with route ID `usage.read`. It is charged
one request unit under its own effective policy before returning current
limiter state after that decision. Because it is a normal route for policy
resolution, tenants or operators can configure a tenant-wide override, a
route-specific `usage.read` override, or an API-key override, and the response
reports the applied `algorithm`, `scope`, `policy_source`, and `policy_version`.
A tenant at its `usage.read` quota receives `429` with a retry hint instead of a
snapshot. Usage reflects the short-lived Redis algorithm state for that route;
it is not durable billing history and does not include another tenant's data.

## Service metrics

`GET /metrics` returns Prometheus text exposition format and requires the same
`Authorization: Bearer <ADMIN_API_KEY>` credential as admin routes; missing or
invalid credentials return `401`. Implemented metric families are:

- `rate_limit_decisions_total{algorithm,outcome}` with `outcome` in
  `allowed`, `denied`, `error`
- `rate_limit_decision_duration_seconds{algorithm}` histogram covering policy
  resolution plus the Redis limiter decision
- `rate_limit_redis_errors_total{operation="eval"}`
- `rate_limit_policy_resolution_errors_total{reason}` with bounded reasons
  `database_unavailable` and `missing_policy`

Labels never include tenant IDs, API-key IDs, arbitrary route strings, or raw
keys. Metrics are process-local aggregates that reset when an API process
restarts; use tenant `/v1/usage` for tenant-scoped current state.

## Benchmark

`scripts/benchmark.py` uses asyncio and the existing `httpx` dependency. It
creates an isolated benchmark tenant and policy override per algorithm through
the admin API, sends a configurable steady or burst workload, compares observed
allowed/denied totals with an independent reference model, and can write a
structured JSON report. Topology, policy, concurrency, and request volume are
recorded separately from measured results. The report never contains admin
credentials, tenant API keys, or Redis URLs.

```powershell
python scripts/benchmark.py --base-url http://127.0.0.1:8000 `
  --concurrency 16 --requests 300 --output benchmark-resource.json
python scripts/benchmark.py --base-url http://127.0.0.1:8000 `
  --route demo.weighted --algorithm token_bucket --weighted-cost 2 `
  --concurrency 16 --requests 300 --output benchmark-weighted.json
```

`ADMIN_API_KEY` is read from the environment by default. Latency is measured
per HTTP request from the client (full application path, not just the Lua call),
with nearest-rank percentiles. Results from a local run are specific to that
machine and single Redis instance; do not treat them as managed or clustered
production numbers.

## Documentation map

- [Blueprint and milestones](BLUEPRINT.md)
- [Architecture and algorithm details](ARCHITECTURE.md)
- [API contract](API_CONTRACT.md)
- [Test and evaluation plan](TEST_PLAN.md)
- [Deployment, Compose, and security checklist](DEPLOYMENT.md)
- [Agent working instructions](AGENTS.md)
- [Architecture decisions](DECISIONS.md)
- [End-to-end AI prompts](PROMPTS.md)
- [Research notes and references](RESEARCH_NOTES.md)

## Important standards note

HTTP `429` is defined by [RFC 6585](https://httpwg.org/specs/rfc6585.html#status.429). Release 1 includes `Retry-After` and `Cache-Control: no-store`. It does not implement `RateLimit` or `RateLimit-Policy`. Those fields are described in an IETF draft and can be reconsidered after checking its current status.
