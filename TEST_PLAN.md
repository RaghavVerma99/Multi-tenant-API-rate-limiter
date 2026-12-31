# Test and evaluation plan

## Testing objectives

Prove the limiter makes correct decisions under concurrency, keeps tenant state isolated, communicates rejections clearly, and behaves predictably when Redis or PostgreSQL is unavailable. Compare algorithms using the same workload and infrastructure.

## Test layers

### Unit tests

- Policy validation rejects zero, negative, oversized, or inconsistent values.
- Policy precedence resolves route-specific API-key override, API-key override, route-specific tenant override, tenant override, then plan default.
- Missing or inactive plan configuration fails closed. There is no service-default fallback.
- Retry calculations for each algorithm round up and never return negative values. A token cost above bucket capacity is rejected as 422 rather than assigned a retry time.
- API-key parsing and digest verification handle valid, invalid, expired, and revoked cases.
- Metric label construction cannot include raw keys or arbitrary user input.

### Redis integration tests

Use a real Redis service for script behavior. Keep a small test database number or isolated container.

#### Fixed window

1. First request is allowed and sets expiration.
2. Requests up to the limit are allowed.
3. The next request is denied.
4. Denied attempts do not increment beyond the documented policy semantics.
5. Key expires at the correct boundary.
6. Requests on either side of a bucket boundary demonstrate the known burst behavior.
7. Concurrent callers do not exceed one window's limit.

#### Sliding-window log

1. Events older than the cutoff are pruned.
2. A request inside the rolling quota is allowed.
3. A request that would exceed the rolling count is denied.
4. Denied attempts are not inserted as accepted events.
5. Same-time requests use unique member IDs.
6. Retry time is based on the oldest event that must expire.
7. Concurrent callers do not exceed the exact rolling limit.

#### Token bucket

1. A new bucket begins at configured capacity.
2. A burst up to capacity is allowed.
3. Additional immediate requests are denied.
4. The bucket refills at the configured rate.
5. Refill never exceeds capacity.
6. Weighted cost larger than current tokens is denied without consuming partial tokens.
7. Concurrent requests cannot spend the same token twice.

Use Redis server time inside production scripts. Keep tests deterministic without adding a production clock override. For fixed-window boundary cases, read Redis time and seed adjacent bucket keys directly. For sliding-window and token-bucket cases, seed state relative to Redis time. Test pure time arithmetic separately with injected timestamps. Do not add caller-supplied time arguments to production Lua scripts.

### API integration tests

- Missing, invalid, revoked, and expired API keys produce 401 and the documented error shape. Revocation is checked from PostgreSQL on each request.
- Tenant A cannot read Tenant B's usage, policies, or keys.
- Effective-policy diagnostics resolve tenant-only and key-specific precedence, and reject a key ID belonging to another tenant.
- A limit rejection is 429 and includes `Retry-After` when available.
- The protected operation is not called after a rejected limiter decision.
- An allowed request reaches the protected endpoint.
- The single resolved effective policy is applied at the documented tenant or API-key scope.
- Tenant-scoped quotas aggregate requests across multiple keys. API-key overrides remain isolated to that key.
- Policy overrides increment policy version on update, start fresh Redis state under the new versioned key, and route-specific overrides do not affect other routes. Effective-policy diagnostics, `/v1/usage`, and plan listing agree on policy source/scope/version/quota without exposing secrets.
- The weighted route accepts only token-bucket policy, rejects unsupported algorithms with 409, rejects cost above the configured `MAX_WEIGHTED_COST` bound or bucket capacity with 422 before Redis mutation.
- `GET /v1/usage` consumes one request unit under its own effective policy, reports post-decision state including `policy_version`, and returns 429 instead of a snapshot when that route is at quota.
- Operator routes and `/metrics` require the single configured admin credential. Missing or invalid credentials return 401. Metric labels remain bounded and exclude secrets/tenant/key identifiers.
- `/healthz` reports process liveness. `/readyz` checks Redis and PostgreSQL without exposing secrets.

### Failure-injection tests

- Redis connection refusal on every protected route (`demo.resource`, `demo.weighted`, `usage.read`) returns 503, `/readyz` reports Redis unavailable, and the service records `rate_limit_redis_errors_total` and an `error` decision. Release 1 has no fail-open route.
- Injected Redis timeout/connection errors on a live Redis client return 503, increment dependency metrics, and the next request recovers when Redis is available again without process restart.
- PostgreSQL failure during API-key lookup cannot produce an allowed request; missing/inactive plan configuration fails closed with 503 and records a policy-resolution error.
- Key revocation takes effect on the next request after the PostgreSQL transaction commits.
- Unit tests cover Redis failure metric/error behavior with scripted clients; integration tests cover real Redis failure/recovery.

### Deployment and benchmark checks

- Static unit contract tests check `Dockerfile` (multi-stage, non-root, no baked secrets, healthcheck, graceful shutdown), `.dockerignore` secret exclusions, `docker-compose.yml` service/healthcheck/depends-on/volume/loopback requirements, and `.env.example` empty secret placeholders.
- Benchmark helper unit tests cover percentile arithmetic, URL redaction, policy bounds, correctness reference checks, and metrics parsing.
- Actual Docker image build, `docker compose up`, and container smoke tests require a Docker CLI; if unavailable, record that limitation and run the documented commands in `DEPLOYMENT.md` on a Docker-capable host.
- Redis Cluster integration tests require cluster infrastructure; key-format slot compatibility is inspected in unit tests, but cluster behavior is not claimed without executing cluster tests.

## Benchmark method

The release-1 benchmark tool is `scripts/benchmark.py`, implemented with asyncio and httpx already in the application stack. It runs against the local Docker Compose API and one local Redis instance. A cloud deployment and cloud benchmark are optional follow-up work.

### Baseline dimensions

Record:

- Redis version, topology, region, and service tier
- API instance count and process configuration
- Client location and network path
- Algorithm and policy values
- Tenant count and API-key count
- Request concurrency and duration
- Request cost distribution for weighted routes
- Redis memory before and after the run
- Allowed and rejected totals
- p50, p95, and p99 limiter decision latency
- Redis operation error count and API response error count

### Comparison runs

Run the same request trace against fixed-window, sliding-window log, and token-bucket modes. Include both steady traffic and controlled bursts. Keep test data unique per run or reset isolated Redis state.

Report:

- Correctness against an independent model of the algorithm
- Throughput and latency percentiles
- Memory per active tenant/key/policy
- Boundary behavior
- Refill behavior for token bucket
- Behavior under concurrent requests

Do not compare results from different hardware or regions without labeling the difference. Do not claim Redis' documented latency as a benchmark result for this project.

## Acceptance checklist

- [x] Every algorithm passes boundary and concurrency tests (fixed window, sliding window log, token bucket, including weighted concurrency).
- [x] Tenant isolation tests pass with two or more tenants and multiple keys.
- [x] 429 body and `Retry-After` match the contract.
- [x] Secret-handling checks show no API-key plaintext in persistence or logs; metrics tests check no secret/tenant/key labels.
- [x] Redis and PostgreSQL fault tests match the documented behavior.
- [x] Load tests produce saved, reproducible structured output (run locally against isolated PostgreSQL/Redis; Docker-hosted results still require Docker).
- [ ] OpenAPI docs include auth, response, and error definitions (error models are declared on admin/health/metrics routes; verify generated OpenAPI completeness before publishing).
- [x] Project README claims match observed results.
- [ ] Docker image build and Compose smoke tests executed (blocked where Docker CLI is unavailable; static contract tests pass).
