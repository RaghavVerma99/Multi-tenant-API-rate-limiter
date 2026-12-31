"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .api import admin, health, v1
from .api import metrics as metrics_routes
from .config import Settings
from .db import Database
from .dependencies import DependencyChecks, RuntimeDependencies
from .metrics import ServiceMetrics
from .errors import (
    ApiError,
    api_error_handler,
    http_error_handler,
    unhandled_error_handler,
    validation_error_handler,
)
from .middleware import RequestBodyLimitMiddleware
from .repositories import KeyRepository, SqlAlchemyKeyRepository


def create_app(
    settings: Settings | None = None,
    dependencies: DependencyChecks | None = None,
    key_repository: KeyRepository | None = None,
) -> FastAPI:
    """Create the service application with health and API-key identity routes."""
    resolved_settings = settings or Settings.from_env()
    runtime_dependencies: DependencyChecks = (
        dependencies or RuntimeDependencies(resolved_settings)
    )

    database: Database | None = None
    if key_repository is None:
        database = Database(resolved_settings.database_url)
        key_repository = SqlAlchemyKeyRepository(database.session_factory)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await runtime_dependencies.aclose()
            if database is not None:
                await database.dispose()

    app = FastAPI(
        title="Multi-tenant API rate limiter",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    app.state.dependencies = runtime_dependencies
    app.state.key_repository = key_repository
    app.state.metrics = ServiceMetrics()
    app.add_middleware(RequestBodyLimitMiddleware)
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)
    app.include_router(health.router)
    app.include_router(admin.router)
    app.include_router(v1.router)
    app.include_router(metrics_routes.router)
    return app
