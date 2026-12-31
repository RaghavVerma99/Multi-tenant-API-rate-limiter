"""Admin-authenticated Prometheus metrics endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response

from ..auth import require_admin
from ..errors import ErrorEnvelope
from ..metrics import CONTENT_TYPE_LATEST, ServiceMetrics

router = APIRouter()


@router.get(
    "/metrics",
    dependencies=[Depends(require_admin)],
    responses={
        200: {
            "description": "Prometheus text exposition format",
            "content": {"text/plain": {}},
        },
        401: {
            "description": "Missing or invalid admin credential",
            "model": ErrorEnvelope,
        },
    },
)
async def metrics(request: Request) -> Response:
    service_metrics: ServiceMetrics | None = getattr(
        request.app.state, "metrics", None
    )
    if service_metrics is None:
        service_metrics = ServiceMetrics()
    return Response(
        content=service_metrics.render(),
        media_type=CONTENT_TYPE_LATEST,
        headers={"Cache-Control": "no-store"},
    )
