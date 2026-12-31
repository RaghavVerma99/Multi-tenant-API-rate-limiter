# Technical architecture

## 1. System shape

```mermaid
flowchart LR
    Client[Tenant client] --> Edge[FastAPI service]
    Operator[Operator with admin credential] --> Edge
    Edge -->|tenant, plan, key metadata| PG[(PostgreSQL)]
    Edge -->|atomic quota decision| Lua[Redis Lua scripts]
    Lua --> R[(Redis)]
    Edge --> Protected[Demo protected routes]
    Edge --> Usage[Tenant usage endpoint]
    Edge --> Metrics[Prometheus metrics]
```

The service has a control plane and a request path. PostgreSQL stores tenant, plan, API-key, and policy-override metadata. Redis stores short-lived algorithm state. Each application instance uses the same Redis service so quota state is shared across instances.

A quota decision is one Redis operation from the application's perspective. A script performs the check and state update atomically. Separate `GET`, decision, and `INCR` calls can let simultaneous requests exceed the quota.

## 2. Request path

1. Parse and bound the API-key header.
2. Resolve the key prefix to a stored digest and tenant identity.
3. Check current key status in PostgreSQL on every request. Unknown, expired, or revoked keys return 401. A suspended tenant returns 403.
4. Resolve the bounded route ID and one effective policy using the precedence in section 4.
5. Build Redis keys from tenant UUID, effective quota scope, route ID, policy ID, version, and algorithm state. Tenant-scoped keys omit API-key UUID so a tenant's keys aggregate.
6. Call the selected Lua script once for the effective policy.
7. If allowed, call the protected route. If denied, return 429.
8. Emit bounded-cardinality decision/error metrics and `Retry-After` on denial. Decision duration spans policy resolution plus the Redis decision.

Authentication precedes quota decisions so an invalid key cannot consume a valid tenant's quota. Admin operations use a separate high-entropy environment credential. A separate IP limiter for authentication and admin routes is deferred.

## 3. Core data model

### `tenants`

- `id` UUID primary key
- `name` bounded text
- `status` active or suspended
- `plan_id` foreign key
- `created_at`, `updated_at`

### `plans`

- `id` UUID primary key
- `name` unique text
- `is_active`
- default algorithm
- quota scope, tenant or API key
- default sustained limit and window
- token-bucket capacity and refill rate where applicable
- maximum values for overrides

Plans are seeded and read-only over HTTP in v1. Every active tenant must have an active plan with a valid default policy. There is no service-default fallback.

### `api_keys`

- `id` UUID primary key
- `tenant_id` foreign key
- `key_prefix` unique non-secret lookup value
- `key_digest` unique digest of the high-entropy secret
- `name` bounded text
- `status` active or revoked
- `created_at`, optional `expires_at`, optional `last_used_at`

The full API key is returned once at creation. The database stores the lookup prefix and digest, not the plaintext secret. Key status is checked in PostgreSQL on every request, making revocation effective on the next request after its transaction commits.

### `tenant_policy_overrides`

- `tenant_id` foreign key
- optional bounded route ID
- algorithm and bounded quota settings
- `updated_at`

Tenant overrides always have tenant scope.

### `api_key_policy_overrides`

- `api_key_id` foreign key
- optional bounded route ID
- algorithm and bounded quota settings
- `updated_at`

API-key overrides always have API-key scope. Overrides may change algorithm and quota values but cannot change scope. Route-specific fail mode is not configurable in v1. All protected routes fail closed.

### Usage and metrics

Do not start by writing every request to PostgreSQL. Redis holds current limiter state, which expires with the algorithm state. It is not durable billing history. Prometheus counters and histograms are process-level aggregates that reset on restart. Durable billable usage is deferred until delivery and reconciliation semantics are designed.

## 4. Policy resolution

The sole precedence order is:

`route-specific API-key override → API-key override → route-specific tenant override → tenant override → plan default`

Select one effective policy. The plan default chooses tenant or API-key scope. Tenant overrides always use tenant scope. API-key overrides always use API-key scope. An override replaces its inherited policy instead of adding a second independent charge. Overrides can change algorithm and quota values but not scope. This avoids partial consumption across sequential algorithms. Multi-policy composition is deferred and would require one atomic composite decision with its own tests.

Policy values are bounded at write time. Validate maximum windows, request costs, capacities, and refill rates.

## 5. Algorithms

Algorithm identifiers are `fixed_window`, `sliding_window_log`, and `token_bucket`. Route IDs are `demo.resource`, `demo.weighted`, and `usage.read`.

### 5.1 Fixed-window counter

State is a Redis string counter scoped to identity, route, policy version, and aligned time bucket. A Lua script checks the counter and increments only when under limit, setting expiry atomically. With limit `L` per minute, a client can use close to `L` requests just before a boundary and another `L` just after it. This algorithm is compact. Explicit burst capacity is available only through token bucket in v1.

Canonical tenant-scoped key:

```text
rl:{t:<tenant-uuid>}:scope:t:route:<route-id>:policy:<policy-id>:v:<version>:fw:<window-id>
```

Canonical key-scoped key:

```text
rl:{t:<tenant-uuid>}:scope:k:<api-key-uuid>:route:<route-id>:policy:<policy-id>:v:<version>:fw:<window-id>
```

### 5.2 Sliding-window log

State is a sorted set of accepted request IDs scored by Redis timestamps. A script uses Redis `TIME`, removes scores at or before the rolling cutoff, checks cardinality, and inserts the current request only if under limit. Set a TTL so inactive keys disappear. A unique member avoids same-timestamp collisions. Denied attempts do not add events. A retry is a new quota check and consumes an event only if accepted.

Canonical tenant-scoped key:

```text
rl:{t:<tenant-uuid>}:scope:t:route:<route-id>:policy:<policy-id>:v:<version>:swl
```

Canonical key-scoped key:

```text
rl:{t:<tenant-uuid>}:scope:k:<api-key-uuid>:route:<route-id>:policy:<policy-id>:v:<version>:swl
```

### 5.3 Token bucket

State stores available tokens and the last refill time. The script calculates refill from Redis time, caps at capacity, and consumes one or more tokens only when available. Capacity controls the maximum accumulated burst. Refill controls the long-term rate.

Weighted requests are supported only by `POST /v1/demo/weighted` when the effective algorithm is `token_bucket`. `estimated_tokens` must be an integer from 1 through the schema maximum of 100,000 and no greater than the configured `MAX_WEIGHTED_COST` (default 10,000, maximum 100,000). Cost above capacity returns 422 before Redis is touched. A non-token-bucket effective policy returns 409 `POLICY_UNSUPPORTED`. The demonstration does not call an external model.

Canonical tenant-scoped key:

```text
rl:{t:<tenant-uuid>}:scope:t:route:<route-id>:policy:<policy-id>:v:<version>:tb
```

Canonical key-scoped key:

```text
rl:{t:<tenant-uuid>}:scope:k:<api-key-uuid>:route:<route-id>:policy:<policy-id>:v:<version>:tb
```

### 5.4 Atomicity and Redis Cluster

Lua runs as one atomic Redis operation. Keep script work bounded. Each release-1 script operates on a single canonical key, and all canonical keys use `{t:<tenant-uuid>}` as the hash tag. Tenant-scoped keys omit API-key UUID. Key-scoped keys include `scope:k:<api-key-uuid>` after the hash tag, so a tenant and all its keys map to one hash slot. The policy ID and version are part of every key: updating an override increments its version and yields a fresh key, while old-version keys expire by TTL and are never reused.

Redis Cluster is not deployed or validated in this repository. The key layout is designed to be slot-compatible for a future cluster deployment, but key inspection alone is not proof of cluster compatibility; no cluster integration tests were executed. A Redis Cluster deployment would still need single-node/primary access, cluster-aware client configuration, and explicit tests before claiming support.

## 6. HTTP behavior and retry hints

Allowed requests return their normal response. Denied requests return 429, `Cache-Control: no-store`, and `Retry-After` rounded up to whole seconds. The error body reports algorithm and retry seconds without tenant or key identifiers. Release 1 does not implement `RateLimit` or `RateLimit-Policy` headers.

Retry calculations:

- Fixed window: time to the next bucket boundary.
- Sliding-window log: time until enough oldest accepted events expire to admit the request.
- Token bucket: `ceil(deficit / refill_rate)` when cost is within capacity and refill rate is positive.
- Cost above capacity: 422 before Redis and no retry hint.

Denied attempts do not consume quota. A client retry is a new decision and is charged once only if accepted.

All protected routes fail closed with 503 when Redis is unavailable. V1 has no per-route fail-open setting. Authentication or readiness failures never infer an allow decision.

## 7. Tenant isolation and revocation

- Resolve tenant identity from a verified API key, never from a request parameter.
- Put tenant UUID in every Redis hash tag. Add API-key UUID only for key-scoped state.
- Use tenant predicates in every usage and configuration query.
- Test identical policy names across tenants to prove state isolation.
- Map routes to bounded IDs rather than using user-controlled strings in Redis keys.
- Check key status in PostgreSQL on every request. Unknown, expired, or revoked keys return 401. Suspended tenants return 403. Revocation applies to the next request after commit.

## 8. Metrics and usage

Implemented service metrics exposed by the admin-authenticated `GET /metrics` endpoint:

- `rate_limit_decisions_total{algorithm,outcome}` where `algorithm` is bounded to the three algorithm IDs (or `unknown`) and `outcome` is `allowed`, `denied`, or `error`
- `rate_limit_decision_duration_seconds{algorithm}` histogram covering policy resolution plus the Redis decision
- `rate_limit_redis_errors_total{operation="eval"}`
- `rate_limit_policy_resolution_errors_total{reason}` with bounded reasons `database_unavailable` and `missing_policy`

A Redis failure increments both the `error` decision outcome and the Redis error counter before returning 503. Metrics use an app-scoped Prometheus registry so tests and service instances do not leak into a global default registry. Do not put tenant ID, API-key ID, arbitrary route, or raw client address in Prometheus labels. Metrics are process-local aggregates that reset on restart; an active-policy gauge is not implemented.

`GET /v1/usage` is charged one request unit under route ID `usage.read` under that route's own effective policy. It is self-limiting and can be overridden like any other route; if the caller is at quota it returns 429 instead of a snapshot. Because a tenant-wide override applies to `usage.read` as well as `demo.resource` and `demo.weighted`, operators should account for the usage route when setting a very small shared tenant quota. The endpoint reports current state after its own successful decision, not durable history. Fixed-window and sliding-window policies report `used` and `remaining`. Token bucket reports `capacity`, `available_tokens`, and `refill_rate_per_second` because its tokens may represent weighted cost, not request count.

## 9. Failure and recovery cases

| Failure | Expected behavior |
|---|---|
| PostgreSQL unavailable during key lookup | Return 503 and do not infer tenant identity |
| Redis unavailable | Return 503 for every protected route and increment dependency error metric |
| Redis script timeout | Return 503 and log operation plus bounded policy ID only |
| Redis key expires | First request recreates clean algorithm state atomically |
| API key revoked or expired | Return 401 based on the current database check |
| Tenant suspended | Return 403 |
| Policy update races with requests | Each decision uses one resolved policy version; expose version in internal diagnostics |
| A later feature applies several limits | Require one atomic composite decision and tests before enabling |

## 10. Admin and health surface

Admin endpoints use one high-entropy `ADMIN_API_KEY` supplied through environment configuration and compared in constant time. Missing or invalid credentials return 401. V1 has no operator identity or role-based 403 response. Plans are seeded and read-only over HTTP. Admin routes create or suspend/reactivate tenants, issue and revoke keys, set or clear tenant/key overrides, and read effective-policy diagnostics. Diagnostics may include an optional API-key ID, which must be verified as belonging to the requested tenant. `/metrics` uses the same admin credential.

`GET /healthz` reports process liveness only and does not depend on PostgreSQL or Redis. `GET /readyz` checks both dependencies and returns 503 if either is unavailable.

## 11. Test time and deployment

Production Lua scripts always use Redis `TIME`. Tests do not pass an injected clock into production scripts. Seed Redis counters, sorted-set events, and bucket state relative to the current Redis time. Test pure retry and arithmetic functions separately with injected timestamps. This keeps test controls out of the production request path.

Local development uses FastAPI, PostgreSQL, and Redis via Docker Compose. The production-style `Dockerfile` is multi-stage, installs into `/opt/venv`, runs as non-root UID/GID 10001, copies no `.env`, uses a `/readyz` container healthcheck, and relies on FastAPI lifespan plus Uvicorn's graceful-shutdown timeout to close clients. Compose defines PostgreSQL, Redis, and the API on a private network with loopback-only published ports, healthchecks, `depends_on` healthy conditions, and a named PostgreSQL data volume. Seeding remains an explicit `python -m ratelimit.seed` step.

Release 1 includes `scripts/benchmark.py`, a reproducible local benchmark using asyncio and existing `httpx` against one API process and one Redis instance. It creates an isolated tenant/override per algorithm, records configuration separately from measurements, reports throughput, p50/p95/p99 HTTP-request latency, allowed/denied/error totals, Redis error counters from `/metrics`, Redis memory observations, and a correctness comparison against an independent reference model. A cloud deployment and benchmark against a named managed Redis topology are optional follow-up work. Start with a single region. Cross-region quotas need a different consistency and latency design.
