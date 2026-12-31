# API contract draft

This is the v1 contract. Keep route IDs, status codes, and error shapes stable once implementation begins. Update this file and OpenAPI together if the contract changes.

## Authentication and policy resolution

Tenant requests send `X-API-Key: <one-time-issued-secret>`. PostgreSQL key status is checked on every request. Unknown, expired, and revoked keys return 401. A valid key belonging to a suspended tenant returns 403.

Admin requests send `Authorization: Bearer <ADMIN_API_KEY>`. This is one high-entropy secret supplied through environment configuration and compared in constant time. Missing or invalid credentials return 401. V1 has no operator identity or role model. Plans are seeded and read-only over HTTP; `GET /admin/v1/plans` lists them without exposing secrets.

Effective-policy precedence is `route-specific API-key override → API-key override → route-specific tenant override → tenant override → plan default`. There is no service-default fallback. The plan default chooses tenant or API-key scope. Tenant overrides always use tenant scope. API-key overrides always use API-key scope. Overrides may change algorithm and quota values but cannot change scope. Every active tenant must have an active plan with a valid default policy.

Route IDs are `demo.resource`, `demo.weighted`, and `usage.read`. Algorithm IDs are `fixed_window`, `sliding_window_log`, and `token_bucket`.

## Error envelope

```json
{"error":{"code":"RATE_LIMITED","message":"Request quota exceeded","details":{"algorithm":"fixed_window","retry_after_seconds":12}}}
```

Other API errors use the same envelope with codes such as `UNAUTHORIZED` (401), `TENANT_SUSPENDED` (403), `NOT_FOUND` (404), `PAYLOAD_TOO_LARGE` (413), `VALIDATION_ERROR` (422), and `SERVICE_UNAVAILABLE` (503). Authentication failures do not distinguish unknown, expired, or revoked keys and never include key material or digests.

## Admin routes

All routes below require the admin bearer credential.

### `POST /admin/v1/tenants`

Create a tenant and assign an existing seeded plan.

Request `{"name":"Example tenant","plan_id":"<plan-uuid>"}`

Response `201` `{"id":"<tenant-id>","name":"Example tenant","plan_id":"<plan-uuid>","status":"active"}`

### `PATCH /admin/v1/tenants/{tenant_id}`

Update the assigned plan or tenant status (`active` or `suspended`). Response `200` includes the updated tenant fields.

### `POST /admin/v1/tenants/{tenant_id}/keys`

Issue a high-entropy tenant API key and return the secret once.

Request body is optional: `{"name":"CI key","expires_at":"<optional RFC 3339 timestamp with timezone in the future>"}`. `name` defaults to `default` and is bounded to 100 characters. Request bodies are capped at 16 KiB; oversized requests return 413 before endpoint handling. Unknown fields are rejected.

Response `201` `{"id":"<key-id>","prefix":"rl_live_ab12","secret":"<shown-once>","status":"active"}`

The `secret` value is the complete one-time `X-API-Key` value. The database stores only the lookup `prefix` and a one-way digest of the full key. The response sets `Cache-Control: no-store` and the full secret must not be written to the database or logs. Unknown tenant returns 404.

### `DELETE /admin/v1/keys/{key_id}`

Revoke a key. Return `204` only after the database transaction commits. Because key status is checked on every request, revocation applies to the next request after commit. Revoking an already revoked key returns 204; an unknown key returns 404.

### `GET /admin/v1/plans`

List seeded plans read-only. Response `200` contains each plan's `id`, `name`, `is_active`, `scope`, `algorithm`, `version`, and bounded `quota` object. No secrets are exposed.

### `PUT /admin/v1/tenants/{tenant_id}/policy`

Create or replace the tenant override. Optional `route_id` selects a route-specific override. Tenant overrides always have tenant scope. Updating an existing override increments its `version`; deleting and recreating creates a new policy `id` with version `1`. The policy ID and version are part of the Redis limiter key, so an update starts fresh algorithm state and older versions expire with their normal TTLs.

### `DELETE /admin/v1/tenants/{tenant_id}/policy?route_id=...`

Clear the selected tenant override. Omit `route_id` to clear the tenant-wide override.

### `PUT /admin/v1/keys/{key_id}/policy`

Create or replace the API-key override. Optional `route_id` selects a route-specific override. API-key overrides always have key scope. Versioning matches tenant overrides.

### `DELETE /admin/v1/keys/{key_id}/policy?route_id=...`

Clear the selected API-key override. Omit `route_id` to clear the key-wide override.

### `GET /admin/v1/tenants/{tenant_id}/effective-policy?route_id=demo.resource&api_key_id=<key-uuid>`

`api_key_id` is optional. When present, verify that the key belongs to the path tenant before resolving the key-specific precedence chain. Return the selected policy ID, source level, algorithm, scope, bounded quota values, and policy version. This is an operator diagnostic and never returns secrets. Missing or inactive plan configuration returns 503.

## Tenant routes

### `GET /v1/demo/resource`

Protected low-cost endpoint. Consumes one request unit from its resolved policy and returns `200` while allowed.

### `POST /v1/demo/weighted`

Protected weighted endpoint that simulates AI usage without calling a model provider. Request `{"estimated_tokens":1200}`. Only supported when the effective algorithm is `token_bucket`. The integer cost must be from 1 through the request schema maximum of 100,000 and no greater than the configured `MAX_WEIGHTED_COST` (default 10,000; maximum 100,000). A configured-bound violation returns `422` with code `VALIDATION_ERROR`; a cost above bucket capacity returns `422` before Redis is touched. A non-token-bucket effective policy returns `409` with code `POLICY_UNSUPPORTED`.

### `GET /v1/usage`

Tenant-key authenticated and charged one request unit under route ID `usage.read` under that route's resolved effective policy. This route is self-limiting: it can use tenant, tenant-route, API-key, or API-key-route overrides (including a route-specific `usage.read` override), and if the caller is already at the `usage.read` quota the response is `429` with a retry hint rather than a snapshot. It never consumes quota from `demo.resource` or `demo.weighted`, and a tenant-scoped quota shared across multiple keys is reported against the authenticated tenant.

On success, return current limiter state after this request's own decision. This endpoint is not historical billing data. Example:

```json
{"tenant_id":"<tenant-id>","route_id":"usage.read","algorithm":"fixed_window","scope":"tenant","policy_source":"plan_default","policy_version":1,"observed_at":"2026-12-28T12:00:00Z","window_seconds":60,"limit":20,"used":4,"remaining":16,"reset_after_seconds":23}
```

Token-bucket state uses `capacity`, `available_tokens`, and `refill_rate_per_second` instead of `used` and `remaining`. Do not expose another tenant's activity, raw API keys, Redis keys, or internal secrets. Redis state expires with its algorithm state and is not durable history.

## Health and metrics

### `GET /healthz`

Process liveness only. Does not query PostgreSQL or Redis.

Response `200`: `{"status":"ok"}`

### `GET /readyz`

Checks PostgreSQL and Redis. Returns 200 when both are ready and 503 if either is unavailable. Do not include credential or connection details.

Response `200`: `{"status":"ready","dependencies":{"postgres":"ready","redis":"ready"}}`

Response `503`: `{"status":"not_ready","dependencies":{"postgres":"unavailable","redis":"ready"}}`

### `GET /metrics`

Prometheus text exposition format, protected by the admin bearer credential; missing or invalid credentials return `401`. Response sets `Cache-Control: no-store`. Labels have bounded cardinality and never include tenant ID, API-key ID, raw keys, arbitrary route values, or client addresses. Metric families:

- `rate_limit_decisions_total{algorithm,outcome}` — `algorithm` is one of the three bounded identifiers or `unknown`; `outcome` is `allowed`, `denied`, or `error`.
- `rate_limit_decision_duration_seconds{algorithm}` — histogram covering effective-policy resolution and the Redis limiter decision, with buckets from 0.5 ms to 2.5 s.
- `rate_limit_redis_errors_total{operation}` — currently `operation="eval"` (unexpected values map to `other`).
- `rate_limit_policy_resolution_errors_total{reason}` — `database_unavailable` or `missing_policy` (unexpected values map to `other`).

Metrics are in-process aggregates and reset on process restart. A Redis failure records both a decision with outcome `error` and a Redis error counter increment before the protected route returns `503`.

## Rate-limit behavior

Denied requests return `429 Too Many Requests`, `Retry-After` rounded up to whole seconds, and `Cache-Control: no-store`. The body identifies the algorithm and retry hint without exposing tenant or key IDs. Fixed-window retry is time to the next boundary. Sliding-window-log retry is time until enough oldest accepted events expire. Token-bucket retry is `ceil(deficit / refill_rate)` when cost is within capacity and refill rate is positive. A denied attempt does not consume quota. A retry is a new decision and is charged only if accepted.

All protected routes fail closed with 503 when Redis is unavailable. V1 has no per-route fail-open setting. Release 1 does not implement `RateLimit` or `RateLimit-Policy` headers.

## Status code guide

| Status | Meaning |
|---|---|
| 200 | Allowed protected request, successful read, or dependency-ready health response |
| 201 | Tenant or key resource created |
| 204 | Key revocation or policy deletion committed |
| 401 | Missing, unknown, expired, or revoked tenant key, or missing/invalid admin credential |
| 403 | Valid tenant key belongs to a suspended tenant |
| 404 | Resource absent or intentionally hidden across tenant boundaries |
| 409 | Conflicting update or weighted route used with a non-token-bucket policy |
| 413 | Request body exceeds the configured size limit |
| 422 | Invalid request or policy parameters, including cost greater than bucket capacity |
| 429 | Quota exceeded |
| 500 | Unexpected application failure |
| 503 | Required PostgreSQL or Redis dependency unavailable, or readiness failure |

HTTP 429 semantics are defined by [RFC 6585](https://httpwg.org/specs/rfc6585.html#status.429). The RFC says the response may include `Retry-After` and should explain the condition.
