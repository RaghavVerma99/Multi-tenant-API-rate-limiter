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

## Local run (M1 skeleton)

M1 includes the settings, FastAPI app, health endpoints, and local dependency services. M2 adds the control-plane foundation: tenant creation/update, API-key issuance/revocation, plan seeding, policy overrides, and effective-policy inspection. Rate-limiting enforcement arrives in later milestones.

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

## Documentation map

- [Blueprint and milestones](BLUEPRINT.md)
- [Architecture and algorithm details](ARCHITECTURE.md)
- [API contract](API_CONTRACT.md)
- [Test and evaluation plan](TEST_PLAN.md)
- [Agent working instructions](AGENTS.md)
- [Architecture decisions](DECISIONS.md)
- [End-to-end AI prompts](PROMPTS.md)
- [Research notes and references](RESEARCH_NOTES.md)

## Important standards note

HTTP `429` is defined by [RFC 6585](https://httpwg.org/specs/rfc6585.html#status.429). Release 1 includes `Retry-After` and `Cache-Control: no-store`. It does not implement `RateLimit` or `RateLimit-Policy`. Those fields are described in an IETF draft and can be reconsidered after checking its current status.
