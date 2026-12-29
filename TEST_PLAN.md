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
- The weighted route accepts only token-bucket policy, rejects unsupported algorithms with 409, and rejects cost above bucket capacity with 422 before Redis mutation.
- `GET /v1/usage` consumes one request unit under the effective policy and reports post-decision state.
- Operator routes and `/metrics` require the single configured admin credential. Missing or invalid credentials return 401.
- `/healthz` reports process liveness. `/readyz` checks Redis and PostgreSQL without exposing secrets.

### Failure-injection tests

- Redis connection refusal on protected routes always returns 503 and records a dependency metric. Release 1 has no fail-open route.
- PostgreSQL failure during API-key lookup cannot produce an allowed request.
- Script timeout returns a dependency error without logging secret values.
- Key revocation takes effect on the next request after the PostgreSQL transaction commits.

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

- [ ] Every algorithm passes boundary and concurrency tests.
- [ ] Tenant isolation tests pass with two or more tenants.
- [ ] 429 body and `Retry-After` match the contract.
- [ ] Secret-handling checks show no API-key plaintext in persistence or logs.
- [ ] Redis and PostgreSQL fault tests match the documented behavior.
- [ ] Load tests produce saved, reproducible output.
- [ ] OpenAPI docs include auth, response, and error definitions.
- [ ] Project README claims match observed results.
