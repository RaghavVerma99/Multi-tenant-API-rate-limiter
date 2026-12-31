# Deployment, Docker Compose, and hardening

This guide covers the production-style image and the local Docker Compose stack.
It does not replace a platform-specific deployment process, and it does not claim
that Docker validation was executed in an environment where Docker is absent.

## Container image

`Dockerfile` builds a small multi-stage image:

- Builder stage: `python:3.12-slim`, creates `/opt/venv`, and installs the package
  from `pyproject.toml` and `src/` with no pip cache.
- Runtime stage: `python:3.12-slim`, copies only `/opt/venv`, creates a system
  user `app` (UID/GID 10001), switches to `USER app`, exposes port `8000`, and
  does not copy `.env` or other local files.
- No secrets are baked into the image. `DATABASE_URL`, `REDIS_URL`,
  `ADMIN_API_KEY`, and `MAX_WEIGHTED_COST` are runtime environment values.
- The container healthcheck calls `GET /readyz` on localhost. That checks
  PostgreSQL and Redis readiness, so an API container is unhealthy when a
  required dependency is unavailable.
- Uvicorn runs the app factory with the documented selector event loop and a
  20-second graceful-shutdown timeout. FastAPI lifespan shutdown closes the
  Redis client and disposes the PostgreSQL engine.
- `.dockerignore` excludes `.git`, virtual environments, tests, logs, and `.env`
  files from the build context.

Build and run the image directly (supply real local values; do not commit them):

```powershell
docker build -t ratelimit-api:local .
docker run --rm -p 127.0.0.1:8000:8000 `
  -e DATABASE_URL="postgresql+psycopg://<user>:<password>@<host>:5432/<db>" `
  -e REDIS_URL="redis://:<password>@<host>:6379/0" `
  -e ADMIN_API_KEY="<high-entropy-admin-secret>" `
  ratelimit-api:local
```

On Linux/macOS replace the PowerShell backticks with `\` line continuations.

## Docker Compose

`docker-compose.yml` defines three services on the Compose network:

| Service | Image/build | Exposure | Healthcheck | State |
|---|---|---|---|---|
| `postgres` | `postgres:16-alpine` | `127.0.0.1:${POSTGRES_PORT:-5432}` | `pg_isready` | named volume `postgres_data` at `/var/lib/postgresql/data` |
| `redis` | `redis:7-alpine` | `127.0.0.1:${REDIS_PORT:-6379}` | authenticated `redis-cli ping` | no persistent volume (short-lived limiter state) |
| `api` | `build: .` (`Dockerfile`) | `127.0.0.1:${API_PORT:-8000}` | `GET /readyz` | stateless |

The `api` service always connects to `postgres:5432` and `redis:6379` by Compose
service name. Host `DATABASE_URL` and `REDIS_URL` values are not reused inside
the container; they remain for running the API directly on the host. `api`
waits for both dependency healthchecks (`condition: service_healthy`) before
starting.

Required and optional `.env` values (copy `.env.example` and fill the empty
secrets locally):

- `ADMIN_API_KEY`, `POSTGRES_PASSWORD`, `REDIS_PASSWORD`: required, no default.
- `POSTGRES_DB=ratelimit`, `POSTGRES_USER=ratelimit`: local defaults.
- `POSTGRES_PORT=5432`, `REDIS_PORT=6379`, `API_PORT=8000`: loopback host ports.
- `MAX_WEIGHTED_COST=10000`: maximum accepted `estimated_tokens` value.
- `APP_ENV=production`: Compose default when `APP_ENV` is unset.

Use URL-safe passwords (for example URL-safe base64/hex) because PostgreSQL and
Redis credentials are embedded into connection URLs. In Compose `.env` files,
literal `$` characters need Compose escaping (`$$`). Passwords, API keys, and
URLs must never be committed.

### Start, seed, smoke-test, and stop

```powershell
# From the repository root, with Docker Compose available.
Copy-Item .env.example .env
# Edit .env locally: set ADMIN_API_KEY, POSTGRES_PASSWORD, REDIS_PASSWORD.
docker compose build
docker compose up -d
docker compose run --rm api python -m ratelimit.seed
docker compose ps
```

Wait until all three services report `healthy`, then smoke-test from the host:

```powershell
$base = "http://127.0.0.1:8000"
Invoke-RestMethod "$base/healthz"
Invoke-RestMethod "$base/readyz"
# Load values from your local .env into the shell without printing them.
# Admin authentication and a protected request can then be checked:
$adminHeaders = @{ Authorization = "Bearer $env:ADMIN_API_KEY" }
Invoke-RestMethod "$base/admin/v1/plans" -Headers $adminHeaders
# GET /metrics requires the same admin credential and returns Prometheus text.
```

To create a smoke tenant, use `GET /admin/v1/plans` to choose a plan ID, `POST
/admin/v1/tenants`, `POST /admin/v1/tenants/{id}/keys`, and call
`GET /v1/demo/resource` with `X-API-Key`. Do not print or commit the issued
secret.

Stop and clean up:

```powershell
docker compose down          # stop containers; keep postgres_data
docker compose down -v       # also delete local PostgreSQL volume
```

Seeding is explicit rather than automatic so production startup does not
silently mutate seed data. `python -m ratelimit.seed` is idempotent by plan name.
Schema creation uses SQLAlchemy metadata `create_all` (`python -m ratelimit.db`
or the seed command); there is no migration framework yet.

## Production smoke and security checklist

- [ ] Copy `.env.example` to `.env` with local-only high-entropy values for
      `ADMIN_API_KEY`, `POSTGRES_PASSWORD`, and `REDIS_PASSWORD`; confirm `.env`
      is ignored by Git and excluded by `.dockerignore`.
- [ ] Build the image from a clean checkout and verify it contains no `.env`,
      tests, or secrets (`docker history`/`docker run ... env` review).
- [ ] Confirm the runtime container runs as non-root (`docker compose exec api id`)
      and listens only on the intended port.
- [ ] Confirm only loopback host bindings (`127.0.0.1:`) are used locally; in
      production expose the API only behind a TLS-terminating reverse proxy.
- [ ] Keep PostgreSQL and Redis on private networks with authentication enabled;
      do not publish their ports publicly. Use managed or backed-up Redis if
      limiter state must survive a Redis restart.
- [ ] Point `/readyz` at the orchestrator readiness probe and `/healthz` at the
      liveness probe. Never route production traffic to an unready instance.
- [ ] Give containers a graceful termination period of at least the configured
      20-second Uvicorn shutdown timeout so in-flight requests drain.
- [ ] Set `FORWARDED_ALLOW_IPS`/reverse-proxy trust only to explicit proxy
      addresses if client IP forwarding is enabled; never trust `*`. V1 limiter
      identity is API key based, not client IP based, so forwarded headers must
      not be used for authorization.
- [ ] Keep `ADMIN_API_KEY` separate from tenant API keys, rotate it by restart
      with a new environment value, and protect `/metrics` with the same admin
      credential. Do not scrape `/metrics` anonymously.
- [ ] Configure log collection without request bodies, API keys, passwords, or
      connection URLs. The service does not log secrets, but proxies should also
      redact headers.
- [ ] Apply container CPU/memory limits and bound PostgreSQL/Redis resources.
      Verify Redis `maxmemory` policy is appropriate for your deployment;
      evicting limiter keys can reset quotas.
- [ ] Back up the PostgreSQL volume and test restore. Redis limiter state is
      short-lived and not durable billing history.
- [ ] Set `MAX_WEIGHTED_COST` deliberately (default `10000`, maximum `100000`)
      and review policy bounds before exposing the weighted route.
- [ ] Smoke-test `/healthz`, `/readyz`, unauthenticated `401` and authenticated
      `/metrics`, admin plan listing, tenant/key creation, allowed request,
      rate-limited `429` with `Retry-After`, and `503` behavior if Redis becomes
      unavailable.
