# Research notes

Research checked on 2026-12-28. Use primary documentation for algorithm behavior and protocol rules. Recheck links before implementation or release because software documentation and draft standards can change.

## Findings

### Shared state and atomic decisions

Redis documents rate limiting for per-user, per-API, and per-tenant quotas shared across distributed service instances. It describes fixed windows, sliding windows, token buckets, and atomic Lua scripts as available implementation tools. This supports the choice of Redis as a shared decision store for this learning project.

### Fixed counter trade-off

Redis' `INCR` documentation describes a rate-limiter counter pattern with expiration. The first increment and expiration need to be coordinated so a failure between operations does not leave a key without TTL. Lua can put the increment and first-write expiry in one atomic operation. A fixed-window counter is compact, while a request burst around a bucket boundary can exceed the intended rolling-window volume.

### Sliding-window trade-off

Redis' Python examples use a sorted set for a sliding-window log. Pruning old entries, checking the active count, and inserting the current request must happen atomically. This provides a true rolling-window count, with storage proportional to accepted requests in the window.

### Token-bucket trade-off

Redis' token-bucket example stores tokens and refill time and uses an atomic Lua script. Capacity controls the maximum accumulated burst, and refill controls long-term rate. It is a practical explicit burst model, but has more policy state than a fixed counter.

### HTTP behavior

RFC 6585 defines 429 for too many requests. Its guidance says a response should explain the condition and may include `Retry-After`. The project should use `Retry-After` on denied requests where the reset can be calculated.

The `RateLimit` and `RateLimit-Policy` fields are described by active Internet-Draft `draft-ietf-httpapi-ratelimit-headers-12`, updated 2026-11-20 when checked on 2026-12-28. The Datatracker lists no intended RFC status yet. Treat those fields as work in progress and verify the latest status before adopting their exact grammar.

### FastAPI integration

FastAPI dependencies provide a reusable way to inject shared request requirements such as tenant authentication or policy resolution. Middleware applies to every request and can be useful for global behavior, but a dependency or route wrapper makes the protected routes explicit and testable. Avoid accidentally rate-limiting health and admin operations with tenant policies.

## Sources

- [Redis rate limiter overview](https://redis.io/docs/latest/develop/use-cases/rate-limiter/)
- [Redis `INCR` command and rate-limiter pattern](https://redis.io/docs/latest/commands/incr/)
- [Redis algorithms with redis-py](https://redis.io/docs/latest/develop/use-cases/rate-limiter/redis-py/)
- [RFC 6585, section 4 on 429](https://httpwg.org/specs/rfc6585.html#status.429)
- [IETF draft for RateLimit HTTP fields](https://datatracker.ietf.org/doc/draft-ietf-httpapi-ratelimit-headers/)
- [FastAPI dependencies](https://fastapi.tiangolo.com/tutorial/dependencies/)
- [FastAPI middleware](https://fastapi.tiangolo.com/tutorial/middleware/)

## Research limits

The Redis examples are vendor documentation, not independent performance measurements. Their results and suggested use cases should guide hypotheses, while this project's own benchmark establishes its measured behavior. No production quota values were selected from these sources.

## Project decisions informed by the research

The sources support atomic shared limiter state and distinguish the algorithms' state and burst behavior. The following are project design decisions rather than requirements stated by those sources:

- Use one effective policy with route-specific API-key, API-key, route-specific tenant, tenant, and plan precedence. There is no service-default fallback.
- Keep tenant-scoped Redis state shared across a tenant's keys. Keep API-key-scoped state isolated to one key while retaining the tenant hash tag.
- Use token bucket as the only explicit burst and weighted-cost strategy in v1.
- Check key status in PostgreSQL on every request for immediate post-commit revocation.
- Fail closed on Redis outages, use a single environment-configured admin credential, charge usage reads, and keep usage state ephemeral.
- Use Redis `TIME` in production scripts and seed test state relative to Redis time.
- Require a local reproducible benchmark for release 1. Cloud deployment and cloud measurements are optional follow-up work.

The current API contract and decision log are the source of truth for these choices. They should be updated together if implementation evidence later motivates a change.
