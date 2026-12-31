# Decision log

Record the decision, why it was chosen, and what is given up. Revisit a decision only when new test or operational evidence changes the trade-off.

## D1 — FastAPI, PostgreSQL, Redis, and Lua

**Decision**  Use FastAPI for HTTP, PostgreSQL for stable tenant configuration, and Redis with Lua for request-time decisions.

**Reason**  The service needs a Python API, durable control-plane data, shared state across API instances, and atomic counter operations.

**Trade-off**  Redis is now an availability dependency for protected requests, and Lua scripts require careful bounds and tests.

## D2 — Fixed window, sliding-window log, and token bucket

**Decision**  Implement the three algorithms as explicit strategies behind one decision interface.

**Reason**  Fixed counter and sliding log directly compare simple approximate quotas with exact rolling counts. Token bucket demonstrates explicit burst capacity and refill.

**Trade-off**  Three strategies increase test surface and configuration complexity. Shared output fields and common test vectors should reduce accidental behavior drift.

## D3 — Redis is the decision store

**Decision**  Every API instance reads and updates the same Redis state through an atomic script.

**Reason**  Per-process counters cannot enforce a shared tenant limit behind multiple service instances.

**Trade-off**  A Redis outage makes protected routes unavailable. Release 1 fails closed with 503. Per-route fail-open configuration is deferred.

## D4 — API keys are random and shown once

**Decision**  Generate high-entropy API-key secrets, store only a prefix and digest, and return plaintext only when the key is created.

**Reason**  A database or log leak should not directly reveal usable keys.

**Trade-off**  The service cannot show a key again. The tenant must revoke it and issue a replacement if lost.

## D5 — One effective policy and explicit precedence

**Decision**  Resolve one policy in this order: route-specific API-key override, API-key override, route-specific tenant override, tenant override, then plan default. There is no service-default fallback. Every active tenant requires an active plan. Missing or invalid policy fails closed.

**Reason**  This gives operators route and identity-level controls without two sequential policy checks that could partially consume quota. Tenant overrides use tenant scope. API-key overrides use key scope. Plan defaults explicitly choose tenant or API-key scope. An override may change algorithm and quota values, but cannot change its owning scope.

**Trade-off**  Release 1 selects one effective policy per request. Independent stacked quotas require a future atomic composite decision.

## D6 — Single admin credential for release 1

**Decision**  Protect operator routes and `/metrics` with an environment-configured high-entropy `ADMIN_API_KEY`, compared in constant time. Missing or invalid credentials return 401. Plans are seeded and read-only through the API.

**Reason**  A single-operator learning project does not need an operator identity database or role system.

**Trade-off**  There is no per-operator audit identity or role delegation. Multi-operator authentication is a later extension.

## D7 — Immediate API-key revocation

**Decision**  Check key status in PostgreSQL on every authenticated request. Unknown, expired, or revoked keys return 401.

**Reason**  Immediate revocation is simpler to reason about and test than a cache invalidation window.

**Trade-off**  Each request depends on PostgreSQL for key verification. Add an auth cache only with an explicit revocation freshness guarantee.

## D8 — Fail-closed protected routes and explicit health paths

**Decision**  Protected requests fail closed with 503 when Redis is unavailable. `/healthz` reports process liveness only. `/readyz` checks PostgreSQL and Redis. There is no per-route fail-open setting in release 1.

**Reason**  Silently allowing requests during a Redis outage would bypass tenant and cost limits.

**Trade-off**  A Redis outage takes protected endpoints out of service until the dependency recovers.

## D9 — Weighted usage is token-bucket only

**Decision**  `/v1/demo/weighted` accepts `estimated_tokens` from 1 to a configured maximum of 10,000 and requires an effective token-bucket policy. A cost above bucket capacity returns 422 before Redis mutation. A different algorithm returns 409 `POLICY_UNSUPPORTED`.

**Reason**  Token buckets naturally consume weighted units. Fixed-window and sliding-window-log policies in release 1 count requests and do not claim to represent weighted token use.

**Trade-off**  The weighted demonstration works only when the route has a token-bucket policy. It does not measure real model usage or billing.

## D10 — Usage endpoint is charged

**Decision**  `GET /v1/usage` consumes one request unit under the same effective policy. Its response describes state after the decision. Current usage comes from the algorithm state in Redis and expires with that state. Prometheus metrics are process aggregates, not durable tenant history.

**Reason**  Charging the route avoids an unmetered read path that could be abused.

**Trade-off**  A tenant at quota may receive 429 instead of a usage snapshot. The rejection still includes a retry hint when known.

## D11 — Redis time and deterministic tests

**Decision**  Production Lua scripts use Redis `TIME` and accept no caller-controlled clock argument. Tests seed Redis keys relative to current Redis time and test pure time arithmetic with injected values outside the production script path.

**Reason**  This avoids application-instance clock drift while keeping tests deterministic without a production test-clock switch.

**Trade-off**  Some integration tests still require a live test Redis instance.

## D12 — Local benchmark is release 1 scope

**Decision**  Implement `scripts/benchmark.py` with asyncio and the existing httpx dependency. Release 1 requires a repeatable Docker Compose benchmark against one local Redis instance. Cloud deployment and publication of cloud results are optional follow-up work.

**Reason**  A reproducible local baseline is possible without new load-test services or cloud costs.

**Trade-off**  Local measurements do not represent managed or clustered production Redis.

## D13 — Canonical Redis key format

**Decision**  Use a tenant hash tag in every key. Tenant-scoped keys omit API-key ID from the limiter identity. Key-scoped keys include it after the hash tag.

```text
rl:{t:<tenant-uuid>}:scope:t:route:<route-id>:policy:<policy-id>:v:<version>:fw:<window-id>
rl:{t:<tenant-uuid>}:scope:t:route:<route-id>:policy:<policy-id>:v:<version>:swl
rl:{t:<tenant-uuid>}:scope:t:route:<route-id>:policy:<policy-id>:v:<version>:tb
rl:{t:<tenant-uuid>}:scope:k:<api-key-uuid>:route:<route-id>:policy:<policy-id>:v:<version>:fw:<window-id>
rl:{t:<tenant-uuid>}:scope:k:<api-key-uuid>:route:<route-id>:policy:<policy-id>:v:<version>:swl
rl:{t:<tenant-uuid>}:scope:k:<api-key-uuid>:route:<route-id>:policy:<policy-id>:v:<version>:tb
```

**Reason**  Tenant-scoped quotas aggregate across keys. API-key-scoped keys remain distinct. A shared tenant hash tag keeps keys for a future atomic composite script in one Redis Cluster slot.

**Trade-off**  A single-tenant composite script would map all keys for that tenant to one slot. Large tenants may need a different partitioning strategy.

## D14 — Metrics avoid tenant and key labels

**Decision**  Prometheus metrics use bounded labels such as algorithm, outcome, and operation. Tenant-specific history is served separately with tenant authentication.

**Reason**  Raw or high-cardinality labels can increase memory use and expose customer activity.

**Trade-off**  Global metrics cannot directly answer every per-tenant question. A tenant usage endpoint or a separate analytics store is needed for that.

## D15 — No provider call in the AI usage demo

**Decision**  The first AI-oriented quota example simulates token cost and does not call a model provider.

**Reason**  It keeps the project inexpensive and focuses the demo on quota correctness and weighted cost.

**Trade-off**  It does not prove provider integration, token counting, or billing reconciliation.

## D16 — M1 skeleton dependencies and health payloads

**Decision**  Use FastAPI and uvicorn for the HTTP service, SQLAlchemy 2 async with psycopg for the PostgreSQL readiness probe, redis-py asyncio for the Redis readiness probe, and python-dotenv to load the local `.env`. Tests use pytest, pytest-asyncio, and httpx. `GET /healthz` returns `200 {"status":"ok"}` without dependency checks. `GET /readyz` returns `200` with both dependencies `ready` or `503` with each dependency marked `ready` or `unavailable`, and never includes credentials, URLs, or exception text.

**Reason**  These are the smallest dependencies needed for the planned stack's API, dependency readiness checks, local `.env` flow, and async tests in M1. The readiness endpoint needs real PostgreSQL and Redis probes, and these are the stack's planned clients.

**Trade-off**  M1 installs database and Redis drivers before tenant or limiter features exist. `/readyz` exposes per-dependency availability but no diagnostic detail; operators must use local service logs to diagnose failures.

## D17 — API-key identity format, storage, and schema bootstrap

**Decision**  API keys use the format `rl_live_<8 hex prefix>.<43-character URL-safe token>`. Only the lookup prefix and a 32-byte SHA-256 digest of the complete key are stored in PostgreSQL `BYTEA`; the full key is returned once as `secret` from `POST /admin/v1/tenants/{tenant_id}/keys` with `Cache-Control: no-store`. Every tenant authentication call parses the prefix, reads the current key/tenant row from PostgreSQL with no cache, compares digests in constant time, and then checks key status/expiry (`401` for malformed, unknown, digest-mismatched, expired, or revoked keys) and tenant status (`403` for suspended tenants, checked only after key validity). Admin routes compare the bearer credential to `ADMIN_API_KEY` in constant time and return a neutral `401` on failure. The identity slice creates only `plans` (minimal columns), `tenants`, and `api_keys` from SQLAlchemy metadata via `python -m ratelimit.db`; no migration dependency is added yet. Plan policy/override tables remain deferred to the policy milestones.

**Reason**  Random high-entropy material makes a one-way digest safe for lookup verification without storing usable plaintext. Checking the row on every request satisfies immediate revocation and the no-authentication-cache rule. Metadata bootstrap keeps this step dependency-free while the schema is small and local-only.

**Trade-off**  There is no migration history yet, so schema evolution needs an explicit migration decision before real data exists. Every tenant request incurs a PostgreSQL lookup. Issuing keys requires an existing tenant row; tenant creation and plan seeding routes are deferred.

## D18 — Bounded HTTP request bodies

**Decision**  Limit every HTTP request body to 16 KiB in ASGI middleware. Reject oversized `Content-Length` values before routing and stop streamed bodies once the limit is crossed, returning `413` with the standard error envelope and `Cache-Control: no-store`.

**Reason**  The security boundary requires bounded request bodies, and validation alone cannot prevent memory or parsing work from unbounded input. Rejecting both declared and streamed bodies closes the missing-`Content-Length` path.

**Trade-off**  Legitimate request bodies above 16 KiB are rejected; current admin requests are far below this cap. The limit is fixed rather than per-route in release 1, and the streaming check is enforced inside the request path rather than by a reverse proxy.

## D19 — Selector event loop on Windows

**Decision**  Provide `ratelimit.loop.selector_loop_factory` and use it for schema bootstrap (`python -m ratelimit.db`) and the documented uvicorn startup command. On Windows, integration tests use the same selector loop via the pytest-asyncio loop factory hook; other platforms use the default loop.

**Reason**  psycopg's async driver cannot run on Windows' default Proactor event loop, so readiness checks and database-backed routes fail or integration tests hang/fail there. A selector loop keeps the documented local run path and live tests working without changing application logic or production dependencies.

**Trade-off**  Windows local runs need the explicit `--loop ratelimit.loop:selector_loop_factory` flag until the default changes. The selector loop has lower throughput for some socket I/O, which is acceptable for local verification and not a benchmarked claim.

## D20 ? M2 control-plane schema and plan seeding

**Decision**  Extend `plans` with bounded default policy fields (`scope`, `algorithm`, request/window or token-bucket quota fields, `policy_version`) and add `tenant_policy_overrides` / `api_key_policy_overrides` tables with optional `route_id`, the same bounded quota shape, and partial unique indexes for default-vs-route overrides. Plans are seeded locally by `python -m ratelimit.seed` (idempotent by plan name); HTTP plan mutation remains out of scope. Tenant/admin policy routes validate inputs, persist overrides, and resolve effective policy by the documented precedence without exposing secrets.

**Reason**  This provides the persistent control-plane foundation required before Redis limiter enforcement (M3+) while preserving the "plans seeded/read-only over HTTP" contract and fail-closed behavior for missing/invalid policy configuration.

**Trade-off**  Schema bootstrap still uses SQLAlchemy metadata create-all (no migration framework). Existing databases created before M2 need a manual migration/rebuild to pick up new columns/tables. The seed command creates only demo plans (`starter`, `growth`) and does not provide a general plan-admin API.

## D21 — App-scoped Prometheus registry and bounded metric families

**Decision**  Use `prometheus-client` with an app-scoped `CollectorRegistry` and expose `GET /metrics` only with the admin bearer credential. Emit `rate_limit_decisions_total{algorithm,outcome}` (`allowed`/`denied`/`error`), `rate_limit_decision_duration_seconds{algorithm}` (policy resolution plus Redis decision), `rate_limit_redis_errors_total{operation="eval"}`, and `rate_limit_policy_resolution_errors_total{reason}` (`database_unavailable`/`missing_policy`). Map unexpected label values to bounded fallbacks and never label by tenant, key, route, or client IP. A Redis failure increments both the error decision outcome and the Redis error counter before returning 503.

**Reason**  Operators need bounded-cardinality decision, latency, and dependency-failure visibility without leaking tenant activity or allowing label-cardinality growth. An app-scoped registry avoids cross-app leakage in tests and repeated app factories.

**Trade-off**  Metrics are process-local and reset on restart, so they cannot replace durable per-tenant usage or billing. No active-policy gauge is implemented.

## D22 — Configurable weighted cost bound and read-only plan listing

**Decision**  Bound `/v1/demo/weighted` `estimated_tokens` by a request-schema maximum of 100,000 and an environment-configurable `MAX_WEIGHTED_COST` (default 10,000, maximum 100,000). Values above the configured bound return 422 before Redis. Add admin-authenticated `GET /admin/v1/plans` so operators and the benchmark can discover seeded plans without direct database access.

**Reason**  The weighted route should accept large enough costs for realistic token-bucket demos while remaining bounded per deployment. Read-only plan listing supports repeatable setup without making plans mutable over HTTP.

**Trade-off**  Deployments must set `MAX_WEIGHTED_COST` deliberately if 10,000 does not fit their workload. Plan administration still happens through seed code/database changes rather than an HTTP API.

## D23 — Policy version changes start fresh Redis state

**Decision**  Keep the policy ID and version in every canonical Redis limiter key. Updating an existing override increments `policy_version`; deleting and recreating creates a new policy identity at version 1. Effective-policy diagnostics and `/v1/usage` expose the applied version. Old-version keys expire with their normal algorithm TTL and are not deleted synchronously on update.

**Reason**  A policy update should not inherit counters, sorted-set events, or token-bucket state from different algorithm parameters. Versioned keys make the transition deterministic while preserving atomic single-key Lua decisions.

**Trade-off**  Until old keys expire, Redis can briefly hold state for superseded policy versions. This is bounded by algorithm TTLs and avoids cross-key deletion work on the control-plane path.

## D24 — Benchmark correctness and measurement boundaries

**Decision**  `scripts/benchmark.py` creates an isolated tenant and tenant-wide override per algorithm through the admin API and runs an asyncio/httpx HTTP workload. It records configuration separately from measured results and writes no admin key, tenant secret, or Redis URL. Latency is measured per HTTP request from the client with nearest-rank percentiles. Correctness compares allowed/denied/error totals with an independent reference model: exact count for fixed/sliding windows when the run fits inside one window, and a capacity-plus-elapsed-refill range for token buckets. Redis memory/version observations are optional and require a Redis URL.

**Reason**  The benchmark must be repeatable, cannot fabricate results, and needs to distinguish client-observed HTTP latency from Redis script execution time. An independent reference check catches broken limiter behavior during load.

**Trade-off**  Local single-instance measurements are not managed or clustered production numbers. The reference model assumes a single fresh tenant/route state per run and does not model multiple tenants competing for Redis resources.

## D25 — Production-style image and Compose API service

**Decision**  Add a multi-stage `Dockerfile` based on `python:3.12-slim` that installs into `/opt/venv`, copies only the virtual environment into the runtime stage, runs as non-root `app` (UID/GID 10001), bakes no secrets, uses a `/readyz` healthcheck, and starts Uvicorn with a graceful-shutdown timeout. Extend `docker-compose.yml` with an `api` service that builds the image, connects to Compose service names `postgres` and `redis`, requires `ADMIN_API_KEY`/passwords with no defaults, waits for dependency healthchecks, publishes only loopback host ports, and keeps the named PostgreSQL volume. Keep `python -m ratelimit.seed` explicit.

**Reason**  This provides a deployable local/production-style topology with clear startup dependencies, health signals, persistence, and secret handling, while preserving local host-run workflows that use `.env` URLs.

**Trade-off**  The image does not run schema migrations; bootstrap remains `python -m ratelimit.db`/`ratelimit.seed`. Compose embeds passwords in connection URLs, so URL-safe secret values or appropriate escaping are required. Docker build/Compose execution was not validated in an environment without a Docker CLI; `DEPLOYMENT.md` records the exact commands to run when Docker is available.
