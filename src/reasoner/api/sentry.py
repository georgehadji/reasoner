"""Sentry initialization for FastAPI.

Critical Enhancement 7.5: traces_sample_rate starts at 1.0 for early-stage
products and can be reduced as traffic grows.
"""

from __future__ import annotations

import logging

from reasoner.core.settings import settings

logger = logging.getLogger(__name__)

try:
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration
    _HAS_SENTRY = True
except ImportError:
    _HAS_SENTRY = False


def init_sentry() -> None:
    if not settings.SENTRY_DSN:
        return

    if not _HAS_SENTRY:
        # A DSN says the operator expects error tracking. Skipping silently in
        # production would run with none and report nothing.
        if settings.ENVIRONMENT == "production":
            raise RuntimeError("SENTRY_DSN is set but sentry-sdk is not installed.")
        logger.warning("SENTRY_DSN is set but sentry-sdk is not installed; Sentry disabled.")
        return

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.ENVIRONMENT,
        integrations=[
            StarletteIntegration(),
            FastApiIntegration(),
        ],
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        # sentry-sdk 3 rejects profiles_sample_rate ("Unknown option"), which made the
        # app fail to import whenever SENTRY_DSN was set. This is its replacement:
        # profile 10% of sessions, while a transaction is running.
        profile_session_sample_rate=0.1,
        profile_lifecycle="trace",
    )
