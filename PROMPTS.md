# End-to-end AI-assisted build prompts

## How to use this file

Use one prompt per small milestone. Keep the files in this folder available as context. Ask the coding assistant to inspect first, state assumptions, and wait before making a broad change. Review every diff and run the stated tests yourself.

The prompts are deliberately staged. A good assistant should explain what it found, name the files it intends to touch, and report what it could not verify. If an answer invents a requirement or skips an invariant, ask it to correct the plan before allowing edits.

## Prompt 0 — Read project context

```text
We are beginning the Multi-tenant API rate limiter project. Read README.md, AGENTS.md, BLUEPRINT.md, ARCHITECTURE.md, API_CONTRACT.md, TEST_PLAN.md, and DECISIONS.md.

Do not edit files yet. Summarize the goal, first-release scope, key invariants, planned stack, and the settled v1 decisions. Check that the docs agree on precedence, scope, status codes, admin routes, retry rules, usage semantics, clocks, and Redis keys. Keep researched facts separate from design choices.
```

**Review for**  Correct project boundary, Redis and PostgreSQL responsibilities, tenant-isolation rules, and no invented production quota values.

## Prompt 1 — Inspect the workspace

```text
Inspect the current repository and environment for this project. Do not change files.

Report the current branch and working-tree status, Python version, available Redis/PostgreSQL/Docker tools, and any existing application code that could conflict with this project. Do not print environment-variable values, connection strings, or secrets. Recommend whether to create a new isolated folder or extend an existing service, and explain why.
```

**Review for**  Secret-safe output and a recommendation that preserves existing work.

## Prompt 2 — Turn the blueprint into implementation tickets

```text
Using BLUEPRINT.md and API_CONTRACT.md, produce a dependency-ordered list of small implementation tickets for M1 through M4 only.

For each ticket give the behavior, files likely to change, test to add, commands to run, and definition of done. Do not write code. Identify any unresolved policy decision that blocks a ticket. Keep each ticket small enough for one reviewable commit.
```

**Review for**  Tests before broad code edits, operator authentication included, and a clear way to test 429 without a real client.

## Prompt 3 — Verify fail behavior and policy precedence

```text
Review the failure behavior and policy precedence in ARCHITECTURE.md and DECISIONS.md.

Do not edit files. Verify that all protected routes fail closed with 503 during Redis outage and that policy precedence is route-specific API-key override, API-key override, route-specific tenant override, tenant override, then plan default. Confirm there is no service-default fallback, overrides cannot change scope, and one effective policy replaces rather than stacks with inherited policies.

Report any drift with file and line evidence. Do not reopen settled choices without implementation evidence.
```

**Review for**  The written decisions are checked as settled, and any discrepancy is tied to evidence.

## Prompt 4 — Scaffold the service

```text
Implement only milestone M1 from BLUEPRINT.md after inspecting the existing project.

Create the smallest FastAPI app, settings, health endpoint, Docker Compose services for PostgreSQL and Redis, and test fixtures. Do not add tenant, API-key, or limiter behavior yet. Do not add a dependency unless it is needed and recorded in DECISIONS.md. Keep all secrets in example variables with empty or local-only placeholders.

First show the file plan and tests. Then make the changes. Run the focused test and report the exact result and remaining limitations.
```

**Review for**  No algorithms or admin routes added early, and no leaked local credentials.

## Prompt 5 — Design the schema before creating it

```text
Propose the PostgreSQL schema for tenants, plans, API keys, and tenant/API-key policy overrides from ARCHITECTURE.md. Include optional route IDs.

Do not edit files. Include primary and foreign keys, uniqueness, status constraints, timestamps, indexes, and how key plaintext is excluded from persistence. Explain how tenant isolation is applied in queries. Then list tests for creation, immediate revocation, plan assignment, duplicate names, override precedence, and cross-tenant access.
```

**Review for**  Revocation semantics, key lookup path, bounded inputs, and tenant-scoped reads.

## Prompt 6 — Implement API-key identity

```text
Implement only API-key issuance, authentication, and revocation for the schema and API contract.

First inspect the current code and propose a short plan. Generate high-entropy key material, store only a lookup prefix and digest, return the full key only once, and check PostgreSQL key status on every request so unknown, expired, or revoked keys return 401 and revocation applies on the next request after commit. Add tests for valid, invalid, expired, revoked, suspended-tenant, and cross-tenant cases. Never log a key or its digest.

Do not implement quota algorithms in this step. After editing, run the focused auth tests and summarize the diff.
```

**Review for**  The DB row and logs never contain plaintext key material, and key IDs never substitute for authorization checks.

## Prompt 7 — Specify the limiter interface

```text
Before implementing Redis code, define a Python interface shared by fixed-window, sliding-window-log, and token-bucket strategies.

Use a result model that can represent allowed, remaining quota, retry delay, algorithm, and policy version. Define input validation and error behavior. Do not edit files. Explain which result fields are algorithm-specific, that weighted cost is supported only for token_bucket on demo.weighted with integer cost 1..10000, how cost above capacity returns 422 before Redis, and how a non-token-bucket policy returns 409. Explain how tests compare implementations with a reference model.
```

**Review for**  One stable caller contract without hiding meaningful algorithm differences.

## Prompt 8 — Fixed-window counter with tests

```text
Implement the fixed-window Redis strategy only.

Use a Lua script so increment, first-write expiry, limit check, and result are atomic. Keep the script bounded. Ensure keys have a TTL. Add tests for first request, exact limit, over-limit, expiry, the bucket-boundary burst, and concurrent callers. Include a simple reference model for the expected result.

Do not implement sliding-window or token-bucket behavior. Report exact focused test results and any Redis version assumptions.
```

**Review for**  `INCR` and expiry are atomic, denied requests follow the documented consumption rule, and boundary behavior is demonstrated honestly.

## Prompt 9 — Apply the limiter to one demo route

```text
Add rate enforcement to GET /v1/demo/resource using the existing fixed-window strategy.

Resolve identity from the verified API key. Enforce the limit before the protected operation. Return the API_CONTRACT.md error shape and 429 with a non-negative Retry-After when available. Add tests showing an allowed request reaches the route and a rejected request does not. Do not add global middleware yet.

Show the smallest plan first, implement, run focused tests, and review the OpenAPI output.
```

**Review for**  Health, metrics, and admin routes are not accidentally charged to tenant quota.

## Prompt 10 — Sliding-window log

```text
Implement the sliding-window-log strategy using a Redis sorted set and a Lua script.

Use Redis TIME inside the script, prune expired members, count the remaining events, and insert only when the request is allowed. Give each accepted request a unique member. Apply key expiry and calculate Retry-After from the oldest member that must leave the window.

Use Redis TIME in the production script. For deterministic tests, seed sorted-set state relative to current Redis time rather than adding a production clock argument. Add rolling-boundary, rejected-request, concurrency, and expiry tests. Keep the API response interface consistent with fixed window. Do not optimize prematurely.
```

**Review for**  Prune-count-decide-insert is one atomic script and memory cost is described in docs.

## Prompt 11 — Token bucket and burst policy

```text
Implement token-bucket burst behavior as a separate strategy using ARCHITECTURE.md.

Store token state and refill time in Redis. Use Redis TIME and one atomic Lua script. Support a bounded request cost for the demo weighted endpoint. The bucket must never exceed capacity, and a denied weighted request must not consume a partial cost. Support integer costs from 1 through 10,000 only on demo.weighted. Reject cost above capacity with 422 before Redis mutation.

Add tests for initial capacity, burst exhaustion, refill, max capacity, weighted costs, invalid costs, and concurrency. Do not claim this models actual AI billing.
```

**Review for**  Burst and sustained rate are independently understandable and the test clock cannot be enabled in production.

## Prompt 12 — Plan and tenant policy resolution

```text
Implement plan defaults, tenant/API-key overrides, and route policy resolution from the documented precedence.

Show the effective policy in a safe internal representation. Resolve exactly one effective policy with either tenant or API-key scope. Add tests for each precedence level, tenant isolation, a tenant quota shared across its keys, a per-key override, and policy update behavior.

Do not compose multiple independent policies in this milestone. If a future request requires multiple policies, first design one atomic composite script and prove that a rejected request cannot partially consume another policy.
```

**Review for**  No request can be charged to one policy and then rejected by another without documented semantics.

## Prompt 13 — HTTP headers and error behavior

```text
Review API_CONTRACT.md and implement the final 429 response fields and dependency error behavior.

Use Retry-After for all denied requests using the documented fixed-window, sliding-window-log, or token-bucket calculation. Return Cache-Control: no-store. Do not implement RateLimit or RateLimit-Policy in release 1. Add response tests, cache behavior checks, and OpenAPI examples.

Do not change algorithm semantics in this step.
```

**Review for**  Correct status and headers, neutral error wording, and no tenant secret disclosure.

## Prompt 14 — Usage and metrics

```text
Implement tenant-scoped GET /v1/usage and bounded-cardinality service metrics from ARCHITECTURE.md.

Do not expose raw API keys, tenant IDs as Prometheus labels, request IDs, arbitrary paths, or client IPs as metric labels. Charge GET /v1/usage as one unit under usage.read and report current algorithm state after its successful decision, not durable history. Prometheus counters are process-level aggregates. Add tests for tenant isolation, metric labels, charged usage, and rate-limit outcome counters.
```

**Review for**  Metrics can be aggregated without turning tenant activity into high-cardinality labels.

## Prompt 15 — Security review

```text
Perform a read-only security review of the current project against AGENTS.md, API_CONTRACT.md, and TEST_PLAN.md.

Check API-key storage, tenant isolation, operator access, policy bounds, Redis key design, Lua script complexity, Redis outage behavior, metrics cardinality, forwarded-header trust, logs, and rate-limit bypass paths. Do not edit files. Report findings by severity with evidence, reproduction steps, and a smallest safe fix. Separate verified findings from hypotheses.
```

**Review for**  Evidence-backed findings and no speculative blockers.

## Prompt 16 — Benchmark fairly

```text
Build or review a repeatable benchmark that compares fixed-window, sliding-window-log, and token-bucket behavior.

Use scripts/benchmark.py with asyncio and existing httpx against the local Docker Compose API and one local Redis instance. Use the same Redis deployment, client location, number of tenants and keys, request schedule, concurrency, and duration for each algorithm. Cloud deployment and cloud benchmarking are optional follow-up work. Include steady and burst traffic. Report environment, allowed and denied counts, p50/p95/p99 latency, Redis errors, and memory observations. Validate decisions against an independent reference model.

Do not edit production data. Do not call the benchmark a pass if correctness checks fail. First show a dry-run plan and exact expected duration.
```

**Review for**  Fair comparisons and clear separation between local, staging, and production results.

## Prompt 17 — Final documentation and release check

```text
Prepare the project for a portfolio handoff.

Read all project docs and inspect the final code and test results. Update README.md with architecture, setup, API usage, algorithm trade-offs, real benchmark values, security decisions, and known limits. Do not copy planned features into the implemented section. Do not claim an unpassed load test. Run the relevant test commands and report exactly what passed and what was not run.

Before committing, show the final diff summary, scan for secrets, and verify the working tree contains only intended project files.
```

## Prompt 18 — Ask AI to review its own change

Use after any implementation prompt.

```text
Review only the diff from the previous change. Do not edit it yet.

Find bugs, race conditions, tenant-isolation gaps, secret exposure, contract drift, missing tests, and unnecessary scope. For each finding, cite the file and function or test. Verify claims by reading the code. Then give a short checklist of fixes ordered by severity. Do not praise the change generically and do not invent issues without evidence.
```

## Human review checklist after every AI change

- Does the diff solve the agreed behavior and no unrelated behavior?
- Do tests assert outcomes, including concurrent and failure cases where relevant?
- Is the algorithm operation atomic in Redis?
- Can one tenant learn about or consume another tenant's state?
- Does the change preserve key secrecy and bounded metrics cardinality?
- Are failure behavior and `Retry-After` accurate?
- Did the focused tests actually run and pass?
- Does the final diff match the assistant's summary?
- Have docs and decision records been updated?
- Is the commit one reviewable step with no secrets?
