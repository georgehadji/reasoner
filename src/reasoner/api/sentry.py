"""Sentry initialization for FastAPI.

Critical Enhancement 7.5: traces_sample_rate starts at 1.0 for early-stage
products and can be reduced as traffic grows.
"""

from __future__ import annotations

import logging
from typing import Any

from reasoner.core.logging_utils import redact_capped
from reasoner.core.settings import settings

logger = logging.getLogger(__name__)

try:
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration
    _HAS_SENTRY = True
except ImportError:
    _HAS_SENTRY = False


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_capped(value)
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _redact_event(event: Any, hint: Any) -> Any:
    """Redact every string in an outgoing event: exception values, messages,
    breadcrumbs, frame variables, span names and attributes.

    An exception's text can carry a key or a DSN an upstream client echoed back.
    The SDK's own data collection filters headers, query strings and bodies, but
    sends exception values and messages as they are.
    """
    return _redact(event)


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
        # api/error_handler.py reports every 5xx itself, with its correlation id,
        # path and user. Left at their default (500-599), these integrations sent a
        # second event for the same failure.
        integrations=[
            StarletteIntegration(failed_request_status_codes=set()),
            FastApiIntegration(failed_request_status_codes=set()),
        ],
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        before_send=_redact_event,
        before_send_span=_redact_event,
        # No profiling. sentry-sdk 3 rejects profiles_sample_rate ("Unknown option"),
        # which stopped the app importing whenever SENTRY_DSN was set, and its
        # replacement is continuous profiling, billed per profile hour: an opt-in
        # decision, not a rename.
    )
