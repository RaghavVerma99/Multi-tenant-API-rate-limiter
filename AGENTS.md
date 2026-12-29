# Agent instructions

## Mission

Build a small, correct, observable multi-tenant API rate limiter. Read `README.md`, `BLUEPRINT.md`, `ARCHITECTURE.md`, `API_CONTRACT.md`, `TEST_PLAN.md`, and `DECISIONS.md` before changing code. Keep `PROMPTS.md` as the staged workflow guide.

## Working rules

- Start with a concise diagnosis and a proposed small step. Do not edit until the user-approved step is clear.
- Keep one feature or fix per change and one commit per completed step.
- Write or update the test alongside behavior changes.
- Run focused tests first, then the full suite when practical.
- Inspect the final diff for accidental scope, secret exposure, and changed API contracts.
- Update the relevant docs and add a decision entry when a design choice changes.
- State what was run and what was not run. Never claim a load test passed unless its acceptance checks passed.
- Prefer the existing stack. Add dependencies or services only with a documented reason.
- Never print or commit API keys, passwords, database URLs, Redis URLs, or production values.
- This project folder is nested inside the parent ACCIO Git repository. Run Git commands from that repository root and do not initialize a second repository here.

## Invariants

1. Limiter decisions for one identity and policy are atomic across application instances.
2. Tenant A cannot inspect or consume Tenant B's keys, quota, or usage.
3. A request that exceeds quota does not consume additional quota unless the policy explicitly says otherwise.
4. Redis keys expire or are explicitly cleaned so identity cardinality cannot grow without a bound.
5. Tenant policy is resolved deterministically, with documented precedence.
6. Redis time is used inside Lua for time-sensitive algorithms where possible.
7. A Redis outage returns 503 for every protected route and emits a dependency metric.
8. A limit rejection returns 429 and a valid retry hint when the reset time is known.
9. Metrics avoid raw API keys and unbounded user-controlled labels.
10. Rate limits are enforced before expensive protected work begins.

## Policy precedence and scope

Resolve exactly one effective policy in this order:

`route-specific API-key override → API-key override → route-specific tenant override → tenant override → plan default`

There is no implicit service-default policy. Every active tenant must have an active plan. Missing or invalid policy configuration fails closed with 503. Overrides may change algorithm and quota values, while scope remains tied to their owner. Tenant overrides use tenant scope. API-key overrides use API-key scope. Plan defaults explicitly choose tenant or API-key scope.

The effective policy must be visible in safe administrative diagnostics. It must not reveal secret API-key material.

## Security boundaries

- API keys are high-entropy random values. Store a non-secret lookup prefix and a one-way digest, and show the full value only at creation.
- Admin credentials come from environment configuration or a local-only seed command. There is no public default admin credential.
- Release 1 uses a single high-entropy `ADMIN_API_KEY` environment credential for operator routes and `/metrics`. Missing or invalid credentials return 401. No operator identity or role model is included.
- Treat tenant identifiers and request headers as untrusted input.
- Trust forwarded client IP headers only from explicitly trusted proxies.
- Use parameterized SQL, bounded request bodies, and bounded policy values.
- Do not expose raw Redis keys, API keys, or tenant secrets in logs or metrics labels.
- All protected routes fail closed with 503 when Redis cannot make a decision. `/healthz` is process-only, and `/readyz` checks Redis and PostgreSQL. Release 1 has no per-route fail-open setting.
- Check API-key status in PostgreSQL on every request. Unknown, expired, and revoked keys return 401. Release 1 has no authentication cache.
- `GET /v1/usage` consumes one request unit under the same effective policy and reports state after the decision.
- The weighted demo route requires a token-bucket policy. Cost above bucket capacity returns 422 before Redis mutation. Fixed-window and sliding-window policies return 409 `POLICY_UNSUPPORTED` for that route.
- Use algorithm identifiers exactly as `fixed_window`, `sliding_window_log`, and `token_bucket`. Route identifiers are bounded values such as `demo.resource`, `demo.weighted`, and `usage.read`.
- Production scripts use Redis server time. Tests seed state relative to Redis time and test time arithmetic separately. Do not add a caller-controlled clock to production Lua scripts.
