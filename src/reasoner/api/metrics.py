"""
Prometheus metrics endpoints (FastAPI layer).

Metric definitions are in reasoner.metrics.py (shared module, no API deps).
This file contains only the FastAPI metrics endpoint + QueryTimer.
"""

from __future__ import annotations

import asyncio
import os
import time

try:
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
    _PROMETHEUS_AVAILABLE = True
except Exception:
    _PROMETHEUS_AVAILABLE = False

    def generate_latest(*args, **kwargs):
        return b""
    CONTENT_TYPE_LATEST = "text/plain; charset=utf-8"

from fastapi import Response

# Re-export all metrics from shared module
from reasoner.core.settings import settings
from reasoner.metrics import *  # noqa: F401, F403


def require_metrics_backend(environment: str, available: bool | None = None) -> None:
    """Refuse to boot in production without prometheus_client.

    Without it every metric is a no-op and /api/metrics answers with an empty body,
    which a scraper reads as a healthy, idle service.
    """
    ok = _PROMETHEUS_AVAILABLE if available is None else available
    if environment == "production" and not ok:
        raise RuntimeError(
            "prometheus_client is not installed: metrics would be silently empty in production."
        )


require_metrics_backend(settings.ENVIRONMENT)


async def metrics_endpoint() -> Response:
    """Expose Prometheus metrics.

    Critical Enhancement 7.2: generate_latest is synchronous,
    so we run it in a thread to avoid blocking the event loop.
    """
    content = await asyncio.to_thread(_scrape)
    return Response(content=content, media_type=CONTENT_TYPE_LATEST)


def _scrape() -> bytes:
    """This process's samples, or every worker's under gunicorn.

    With PROMETHEUS_MULTIPROC_DIR set (docker-entrypoint.sh sets it), each worker
    writes its samples to files there. The default registry would report only
    the worker that took the scrape: a third of the traffic at three workers
    (audit 8 WS5-3).
    """
    if not (_PROMETHEUS_AVAILABLE and os.environ.get("PROMETHEUS_MULTIPROC_DIR")):
        return generate_latest()
    from prometheus_client import CollectorRegistry, multiprocess

    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)
    return generate_latest(registry)


class QueryTimer:
    """Explicit timer for async pipeline execution (Critical Enhancement 7.1).

    Using `.time()` context manager on an async generator only measures
    until the first yield. This class records start time and exposes
    an explicit `observe()` call after the generator completes.
    """

    def __init__(self, preset: str):
        self.preset = preset
        self._start: float | None = None

    def start(self) -> None:
        self._start = time.monotonic()

    def observe(self) -> None:
        if self._start is not None:
            REASONER_QUERY_DURATION.labels(preset=self.preset).observe(
                time.monotonic() - self._start
            )
