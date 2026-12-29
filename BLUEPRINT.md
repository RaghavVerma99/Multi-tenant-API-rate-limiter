# Project blueprint

## 1. Outcome

Deliver a documented, tested, deployable API that enforces tenant-aware quotas across multiple service processes. A user should be able to create isolated tenants and API keys, choose a plan, send requests to a protected endpoint, observe a 429 when the quota is exhausted, and inspect safe usage metrics.

The project must provide an honest comparison of a Redis fixed-window counter, a Redis sliding-window log, and a token bucket. It should identify latency, Redis memory, burst behavior, and correctness for each tested workload.

## 2. Users and use cases

### Tenant API consumer

- Sends a request with `X-API-Key`.
- Receives the protected response while under quota.
- Receives 429, `Retry-After`, and the standard error body when limited.
- Can retrieve usage for their own tenant without seeing another tenant's data.

### Service operator

- Creates, updates, or suspends tenants, assigns plans, issues API keys, and revokes API keys.
- Assigns a plan or an explicit tenant override.
- Sets and clears tenant- or API-key-scoped route overrides.
- Reads the effective policy for a tenant and route.
- Compares algorithm metrics and Redis behavior.
- Can read aggregate allow, deny, error, and latency metrics through the protected metrics endpoint.

## 3. Functional requirements

### Identity and configuration

- Each tenant has a stable opaque identifier, status, and plan.
- Each API key belongs to exactly one tenant, has a display prefix, and can be revoked.
- Plans define default algorithm and quota parameters.
- Plans define whether their default quota is tenant-scoped or API-key-scoped.
- Tenant and API-key override records may be route-specific. The route-specific API-key override wins first, then the API-key override, route-specific tenant override, tenant override, and plan default.
- No service-default policy exists. An active tenant must have an active plan. Missing or invalid policy configuration fails closed with 503.
- An override may change the algorithm and quota values. Its scope remains tenant for tenant overrides and API key for API-key overrides.
- API-key secrets are shown once and stored as digests.
- A local seed path creates reproducible demo fixtures without production defaults.

### Rate decisions

- Every protected request resolves tenant, API key, route, and effective policy.
- Fixed-window, sliding-window-log, and token-bucket strategies are selectable.
- An optional explicit burst capacity is supported by the token-bucket strategy.
- Decision state is stored in Redis and updated atomically.
- Denied requests do not add a new request event or consume a token.
- Each request resolves to one effective policy scoped either to a tenant or to one API key. Tenant-scoped quotas are shared across that tenant's keys. A key override replaces the inherited policy for that key.
- Rate decisions run before expensive endpoint work.
- API-key status is checked from PostgreSQL on every request, so revocation is immediate in release 1.
- `POST /v1/demo/weighted` accepts a cost from 1 through the configured maximum of 10,000 and requires an effective token-bucket policy. A cost above bucket capacity returns 422 without mutating Redis. Other algorithms return 409 `POLICY_UNSUPPORTED` for this route.
- `GET /v1/usage` consumes one unit under the same effective policy and reports state after the request is charged.

### Client response

- Allowed request returns the configured endpoint response. Release 1 only adds `Retry-After` to denied responses.
- Rejected request returns 429, structured JSON, and `Retry-After` when calculable.
- Redis failure on protected routes always returns 503 in release 1. No per-route fail-open mode is exposed.
- `/healthz` reports process liveness only. `/readyz` checks Redis and PostgreSQL. `/metrics` requires the admin credential.
- Release 1 returns `Retry-After` on 429 when calculable. It does not implement draft `RateLimit` or `RateLimit-Policy` fields.

### Usage and metrics

- Tenant usage is scoped to the authenticated tenant.
- Operator metrics expose allowed, limited, Redis error, and decision-latency aggregates.
- Labels remain bounded. Do not label Prometheus samples by raw API key or arbitrary path.
- Metrics may be approximate or delayed if that is documented. The allow/deny decision remains authoritative in Redis.

## 4. Non-goals for the first release

- A visual plan editor
- User billing or invoicing
- Multi-region global quota coordination
- Adaptive AI-generated policies
- Automatic key rotation
- A production-grade API gateway replacement
- Calling a third-party LLM provider

## 5. Proposed demo API

The canonical contract is in `API_CONTRACT.md`. The initial surface includes:

- Operator route to create a tenant and key
- Operator route to assign a plan or override
- `GET /v1/demo/resource` as a protected, low-cost request
- `POST /v1/demo/weighted` as a protected weighted request for token-cost demonstrations
- `GET /v1/usage` for current policy-state usage. The call consumes one request unit.
- Operator routes to assign plans, set or clear tenant/API-key policy overrides, suspend tenants, revoke keys, and inspect effective policy
- `GET /healthz`, `GET /readyz`, and admin-authenticated `GET /metrics`

The weighted route is a simulation. It demonstrates quotas measured in units such as estimated tokens without making an external AI call.

## 6. Proposed initial policy examples

These are examples for a demo seed only. They are not researched industry defaults.

| Plan | Sustained quota example | Burst example | Intended demonstration |
|---|---:|---:|---|
| Starter | 60 requests per minute | 8 immediately available tokens | Friendly request rate with a small burst |
| Growth | 600 requests per minute | 40 immediately available tokens | Higher steady rate with a larger burst |

Use small values in tests so the behavior is easy to reproduce. Make values configurable and avoid describing these examples as recommendations for production traffic.

## 7. Acceptance checks

| ID | Acceptance check | Evidence |
|---|---|---|
| A1 | Two tenants with the same plan have isolated quota state | Integration test with identical load against both tenants |
| A2 | A revoked key is rejected immediately | API test, expected 401 after a database status check |
| A3 | Fixed-window limit is atomic under concurrent requests | Race test where accepted count never exceeds quota within one bucket |
| A4 | Fixed-window boundary behavior is demonstrated | Seed adjacent buckets from Redis time and show the known boundary burst |
| A5 | Sliding-window log enforces a true rolling window | Seed sorted-set state relative to Redis time and verify cutoff behavior |
| A6 | Token bucket permits a configured burst and then refills at the configured rate | Seed bucket state relative to Redis time. Production scripts accept no caller-supplied clock |
| A7 | Every algorithm returns a retry estimate when one is calculable | Response tests for fixed-window boundary, sliding-log expiration, and token refill. Token costs over capacity return 422 before Redis |
| A8 | Limit response follows HTTP 429 behavior | Verify status, body, `Retry-After`, and `Cache-Control: no-store` |
| A9 | Redis-down behavior is fail-closed and produces a metric | Integration test with unavailable Redis or a fault-injection fake |
| A10 | Usage endpoint cannot read across tenants | Authorization test |
| A11 | API key plaintext is absent from database, logs, and metrics | Persistence and log-capture tests |
| A12 | Load report includes throughput, latency percentiles, allow/deny counts, Redis errors, and memory observations | Saved benchmark output with environment noted |
| A13 | OpenAPI describes routes, error shapes, and auth headers | Schema assertion and docs smoke check |
| A14 | Local startup and test commands work from a clean checkout | Reproducible setup run |

## 8. Build milestones

### M0 — Scope and design

The v1 policy, auth, failure, usage, time, and benchmark decisions are recorded in `DECISIONS.md`. Reopen one only when implementation evidence requires a change.

### M1 — Service skeleton

Create configuration, FastAPI app, process-only `/healthz`, dependency-checking `/readyz`, Docker Compose, and test fixtures. No limiter algorithm yet.

### M2 — Tenant and key control plane

Add PostgreSQL schema, tenant/plan/key models, key issuance and immediate revocation, plan assignment, tenant suspension, override CRUD, effective-policy diagnostics, and admin authorization. Prove tenant isolation.

### M3 — Fixed-window counter

Add the first Redis Lua script with atomic increment and first-write expiry. Return allow/deny, remaining count, and reset time.

### M4 — HTTP enforcement and error contract

Protect a demo route, add 429 response shape and `Retry-After`, and prove that rejected requests do not call the protected operation.

### M5 — Sliding-window log

Add sorted-set algorithm, Redis server time, pruning, retry calculation, and exact rolling-window tests.

### M6 — Token bucket and burst behavior

Add capacity/refill policy, atomic state update, and tests for burst exhaustion and gradual refill.

### M7 — Plan resolution and quota scope

Add plan defaults, tenant and API-key overrides, route-specific overrides, and deterministic scope resolution. Prove that tenant-scoped quotas aggregate across keys and API-key overrides isolate one key. Multi-policy composition remains out of release 1.

### M8 — Usage and observability

Add tenant-scoped current Redis usage state and service metrics. Charge one request unit for `/v1/usage`. Document that Redis state expires and metrics are not durable tenant history.

### M9 — Benchmark and failure testing

Use `scripts/benchmark.py` with the same request schedule, concurrency, tenant count, and single local Redis instance. Test restart and connection-failure behavior. Cloud deployment and cloud benchmark are optional follow-up work.

### M10 — Deployment and handoff

Complete the local Docker Compose release, run smoke tests, publish truthful local measurements and known limits, and complete the security checklist. A cloud deployment is optional and must be measured separately.

## 9. Definition of done

- The API contract is stable and appears in OpenAPI.
- Every algorithm has behavior, boundary, concurrency, and failure tests.
- Tenant isolation and secret-handling tests pass.
- Local setup is reproducible from documented commands.
- Benchmarks include environment and workload details.
- No raw secret appears in repository history or logs.
- All docs reflect the behavior that was actually tested.
