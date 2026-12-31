"""Metrics and monitoring endpoints."""

from __future__ import annotations

import logging
import multiprocessing
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from ..auth import get_api_key
from ..config import Settings, get_settings
from ..dependencies import BatchSemaphoreDep, PDFSemaphoreDep
from ..metrics import get_metrics_collector


class _NoRedisError(Exception):
    """Sentinel exception when optional `redis` extra is not installed."""


_REDIS_ERROR: type[Exception] = _NoRedisError
try:
    from redis.exceptions import RedisError as _RedisError

    _REDIS_ERROR = _RedisError
except ImportError:
    pass

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/metrics")
async def get_metrics(_api_key: str | None = Depends(get_api_key)) -> Response:
    """Get Prometheus-formatted metrics for monitoring."""
    collector = get_metrics_collector()
    return Response(
        content=collector.get_prometheus_metrics(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@router.get("/metrics/performance")
async def get_performance_metrics(_api_key: str | None = Depends(get_api_key)) -> dict[str, Any]:
    """Get detailed performance metrics in JSON format."""
    return get_metrics_collector().get_performance_summary()


@router.get("/metrics/health-score")
async def get_health_score(_api_key: str | None = Depends(get_api_key)) -> dict[str, Any]:
    """Get system health score and diagnostics."""
    return get_metrics_collector().get_system_health_score()


@router.get("/metrics/live")
async def get_live_metrics(
    request: Request,
    pdf_semaphore: PDFSemaphoreDep,
    batch_semaphore: BatchSemaphoreDep,
    _api_key: str | None = Depends(get_api_key),
) -> dict[str, Any]:
    """Get live system metrics including current concurrency and connection stats."""
    performance = get_metrics_collector().get_performance_summary()

    active_settings: Settings = getattr(request.app.state, "settings", None) or get_settings()
    pdf_limit = active_settings.pdf.concurrency
    batch_limit = active_settings.batch.concurrency
    pdf_in_use = max(0, pdf_limit - pdf_semaphore._value)
    batch_in_use = max(0, batch_limit - batch_semaphore._value)

    redis_stats: dict[str, Any] = {}
    job_manager = getattr(request.app.state, "job_manager", None)
    if job_manager is not None and hasattr(job_manager, "get_connection_stats"):
        try:
            redis_stats = await job_manager.get_connection_stats()
        except (_REDIS_ERROR, OSError, RuntimeError) as exc:
            redis_stats = {"status": "error", "error": str(exc)}

    http_stats: dict[str, Any] = {}
    http_client = getattr(request.app.state, "http_client", None)
    if http_client is not None and hasattr(http_client, "get_connection_stats"):
        try:
            http_stats = http_client.get_connection_stats()
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            http_stats = {"status": "error", "error": str(exc)}

    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "concurrency": {
            "pdf": {
                "limit": pdf_limit,
                "active": pdf_in_use,
                "available": pdf_semaphore._value,
                "utilization_percent": round((pdf_in_use / pdf_limit) * 100, 1)
                if pdf_limit > 0
                else 0,
            },
            "batch": {
                "limit": batch_limit,
                "active": batch_in_use,
                "available": batch_semaphore._value,
                "utilization_percent": round((batch_in_use / batch_limit) * 100, 1)
                if batch_limit > 0
                else 0,
            },
        },
        "performance": performance,
        "connections": {"redis": redis_stats, "http_client": http_stats},
        "system": {
            "cpu_cores": multiprocessing.cpu_count(),
            "pdf_scaling": (
                f"Pool-bounded ({active_settings.pdf.pool_size} browsers, concurrency {pdf_limit})"
            ),
            "batch_scaling": "8x CPU cores (max 50)",
        },
    }
