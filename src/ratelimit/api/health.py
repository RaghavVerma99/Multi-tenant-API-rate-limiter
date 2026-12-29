"""Process liveness and dependency readiness endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()

Probe = Callable[[], Awaitable[bool]]


async def _safe_probe(probe: Probe) -> bool:
    try:
        return bool(await probe())
    except Exception:
        return False


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """Report process liveness without touching PostgreSQL or Redis."""
    return {"status": "ok"}


@router.get(
    "/readyz",
    responses={503: {"description": "One or more dependencies are unavailable"}},
)
async def readyz(request: Request) -> JSONResponse:
    """Check PostgreSQL and Redis and report readiness without connection details."""
    dependencies = request.app.state.dependencies
    postgres_ready, redis_ready = await asyncio.gather(
        _safe_probe(dependencies.check_postgres),
        _safe_probe(dependencies.check_redis),
    )
    ready = postgres_ready and redis_ready
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "dependencies": {
                "postgres": "ready" if postgres_ready else "unavailable",
                "redis": "ready" if redis_ready else "unavailable",
            },
        },
    )
