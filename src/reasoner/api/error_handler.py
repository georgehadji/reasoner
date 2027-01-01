"""
Global Exception Handlers for FastAPI

Captures all unhandled exceptions, HTTP errors, and validation failures
with full request context. Persists to ErrorStore and reports to Sentry.
Ensures no user-facing error goes unlogged in production.
"""

from __future__ import annotations

import json
import logging
import traceback as tb
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from reasoner.logging_utils import get_correlation_id, redact_dict, redact_sensitive

logger = logging.getLogger(__name__)

# Lazy import to avoid circular deps
_error_store = None

# Track background tasks to prevent GC
_BACKGROUND_TASKS: set = set()

# Error-store inserts allowed in flight at once. Each is a task holding an entry (with
# its traceback) until the store thread takes it; an error storm must not grow that
# without bound. Past the cap an error is logged and counted, not stored.
_MAX_INFLIGHT_STORE_TASKS = 100
# A path is attacker-chosen text; keep a row and a log line small.
_MAX_LOGGED_PATH_CHARS = 200


# Set once a Sentry report has failed and been logged with its traceback.
_sentry_failure_logged = False


def _sentry_report_failed() -> None:
    """Log the first failed Sentry report in full and later ones at debug, so an SDK
    that fails on every call cannot bury the errors it failed to report."""
    global _sentry_failure_logged
    if _sentry_failure_logged:
        logger.debug("Could not report an error to Sentry", exc_info=True)
        return
    _sentry_failure_logged = True
    logger.warning("Could not report an error to Sentry", exc_info=True)


class _StoreSaturatedError(Exception):
    """Too many error-store inserts are in flight; this error is logged, not stored."""


def _track_background_task(task, what: str) -> None:
    """Track a background task and clean up on completion."""
    _BACKGROUND_TASKS.add(task)

    def cleanup_task(t):
        _BACKGROUND_TASKS.discard(t)
        if not t.cancelled() and t.exception():
            logger.error("Background task failed (%s): %s", what, t.exception())

    task.add_done_callback(cleanup_task)


def _get_error_store():
    """Lazy initialization of error store."""
    global _error_store
    if _error_store is None:
        from reasoner.infrastructure.persistence.error_store import ErrorStore
        _error_store = ErrorStore()
    return _error_store


def _extract_user_id(request: Request) -> str | None:
    """Extract user ID from request state if available."""
    user = getattr(request.state, "user", None)
    if user is not None:
        return str(getattr(user, "id", user))
    # Try to extract from auth header for logging purposes
    auth_header = request.headers.get("authorization", "")
    if auth_header.startswith("Bearer "):
        # Don't decode JWT here, just note it's present
        return None
    return None


def _log_error(
    level: str,
    source: str,
    message: str,
    request: Request | None = None,
    status_code: int | None = None,
    traceback: str | None = None,
    extra: dict[str, Any] | None = None,
    exc: BaseException | None = None,
) -> None:
    """Log an error to structured logger and ErrorStore.

    Sentry gets one event: the exception when ``exc`` is given, else ``message``.
    """
    # `message` is usually str(exc) and `traceback` the formatted stack, and
    # either can carry a key or a DSN an upstream client echoed back. Both go
    # to the durable ErrorStore and to Sentry, which the logging record factory
    # does not cover, so redact them here once for every sink below.
    message = redact_sensitive(message)
    if traceback:
        traceback = redact_sensitive(traceback)
    correlation_id = get_correlation_id()
    user_id = _extract_user_id(request) if request else None
    path = request.url.path[:_MAX_LOGGED_PATH_CHARS] if request else None
    method = request.method if request else None
    # Only a server fault or an unclassified error is worth a stored row and a Sentry
    # event. A 4xx is the caller's mistake, and anyone can make thousands of them.
    unexpected = status_code is None or status_code >= 500

    # Structured logging
    (logger.error if unexpected else logger.warning)(
        "[%s] %s %s | %s | user=%s | corr=%s | %s",
        level.upper(),
        method or "-",
        path or "-",
        source,
        user_id or "anon",
        correlation_id,
        message,
        extra={
            "correlation_id": correlation_id,
            "source": source,
            "level": level,
            "path": path,
            "method": method,
            "status_code": status_code,
            "user_id": user_id,
            **(extra or {}),
        },
    )

    if not unexpected:
        _count_client_error(status_code)
        return

    # Persist to ErrorStore (fire and forget, don't block response)
    try:
        import asyncio

        from reasoner.infrastructure.persistence.error_store import ErrorEntry

        if len(_BACKGROUND_TASKS) >= _MAX_INFLIGHT_STORE_TASKS:
            raise _StoreSaturatedError
        store = _get_error_store()
        entry = ErrorEntry(
            level=level,
            source=source,
            message=message,
            correlation_id=correlation_id,
            user_id=user_id,
            path=path,
            method=method,
            status_code=status_code,
            traceback=traceback,
            extra=extra,
        )
        # Schedule async insert without awaiting (tracked to prevent GC)
        task = asyncio.create_task(store.insert(entry))
        _track_background_task(task, "error_store.insert")
    except _StoreSaturatedError:
        _count_store_drop()
    except Exception as store_exc:
        logger.warning("Failed to persist error to ErrorStore: %s", store_exc)

    # Report to Sentry if available. sentry-sdk 3 removed Hub and push_scope; calling
    # them raised AttributeError here, which the except below hid, so nothing reached
    # Sentry at all.
    try:
        import sentry_sdk
        if sentry_sdk.is_initialized():
            with sentry_sdk.new_scope() as scope:
                scope.set_tag("correlation_id", correlation_id)
                scope.set_tag("source", source)
                if path:
                    scope.set_tag("path", path)
                if user_id:
                    scope.set_user({"id": user_id})
                if extra:
                    for key, value in extra.items():
                        scope.set_extra(key, value)
                if exc is not None:
                    sentry_sdk.capture_exception(exc)
                else:
                    sentry_sdk.capture_message(message, level=level)
    except ImportError:
        pass
    except Exception:
        _sentry_report_failed()


def _count_client_error(status_code: int | None) -> None:
    try:
        from reasoner.metrics import REASONER_API_CLIENT_ERRORS_TOTAL

        REASONER_API_CLIENT_ERRORS_TOTAL.labels(status=str(status_code)).inc()
    except Exception as exc:
        logger.warning("Failed to count a client error: %s", exc)


def _count_store_drop() -> None:
    try:
        from reasoner.metrics import REASONER_ERROR_STORE_DROPPED_TOTAL

        REASONER_ERROR_STORE_DROPPED_TOTAL.inc()
    except Exception as exc:
        logger.warning("Failed to count a dropped error: %s", exc)


class _AsciiJSONResponse(JSONResponse):
    """JSON escaped to ASCII, so any text the client sent can be echoed back.

    Starlette writes UTF-8, which has no form for a lone surrogate: refusing a
    preset that held one raised here and turned the 422 into a 500.
    """

    def render(self, content: Any) -> bytes:
        return json.dumps(content, allow_nan=False, separators=(",", ":")).encode("ascii")


def _safe_json_response(
    status_code: int,
    detail: str,
    correlation_id: str,
    request: Request | None = None,
    extra: dict[str, Any] | None = None,
    client_detail: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build a safe JSON error response that doesn't leak internals.

    *client_detail* is a structured ``HTTPException.detail`` a route wrote for
    the client (``retry_after``, ``upgrade_url``), so it is sent in every
    environment; *extra* is diagnostic and stays out of production.
    """
    from reasoner.core.settings import settings
    env = getattr(settings, "ENVIRONMENT", "development")

    body: dict[str, Any] = {
        "error": detail,
        "status_code": status_code,
        "correlation_id": correlation_id,
    }

    if env != "production" and request is not None:
        body["path"] = request.url.path
        body["method"] = request.method

    # In development, include extra detail (validation errors, etc.)
    if env != "production" and extra:
        body["detail"] = extra
    if client_detail:
        body["detail"] = client_detail

    return _AsciiJSONResponse(status_code=status_code, content=body, headers=headers)


def _split_detail(detail: Any) -> tuple[str, dict[str, Any] | None]:
    """An HTTPException detail as (one-line message, structured detail or None).

    ``str()`` of a dict detail sent the client a Python repr ("{'error': ...}")
    that it could neither show nor parse.
    """
    if isinstance(detail, dict):
        message = detail.get("message") or detail.get("error") or detail.get("detail")
        return str(message or "Request failed"), detail
    return str(detail), None


# ═══════════════════════════════════════════════════════════════════════════════
# HANDLER FUNCTIONS
# ═══════════════════════════════════════════════════════════════════════════════

async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Handle HTTPException (4xx, 5xx from FastAPI/Starlette)."""
    # Don't log 401/403 as errors — they're expected auth failures
    level = "warning" if exc.status_code < 500 else "error"
    source = "api"

    # Skip logging for routine auth failures and rate limits
    message, client_detail = _split_detail(exc.detail)
    headers = getattr(exc, "headers", None)
    if exc.status_code in (401, 403, 429):
        return _safe_json_response(
            exc.status_code, message, get_correlation_id(), request,
            client_detail=client_detail, headers=headers,
        )

    _log_error(
        level=level,
        source=source,
        message=message,
        request=request,
        status_code=exc.status_code,
        # Headers carry Authorization, X-Admin-Key and session cookies. These
        # are written to the durable ErrorStore and attached to the Sentry
        # scope, so storing them raw put live credentials in both. redact_dict()
        # replaces the values of any credential-shaped key.
        extra={
            "headers": redact_dict(dict(request.headers)) if level == "error" else None
        },
    )

    return _safe_json_response(
        exc.status_code, message, get_correlation_id(), request,
        client_detail=client_detail, headers=headers,
    )


async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Handle RequestValidationError (malformed JSON, missing fields)."""
    errors = exc.errors()
    simplified = [
        {"loc": e.get("loc", []), "msg": e.get("msg", ""), "type": e.get("type", "")}
        for e in errors[:5]  # Limit to first 5 errors
    ]

    _log_error(
        level="warning",
        source="api",
        message=f"Request validation failed: {len(errors)} errors",
        request=request,
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        extra={"validation_errors": simplified},
    )

    return _safe_json_response(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        "Request validation failed",
        get_correlation_id(),
        request,
        extra={"validation_errors": simplified},
    )


async def generic_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all handler for unhandled exceptions (500s)."""
    traceback_str = tb.format_exc()
    exc_type = type(exc).__name__

    _log_error(
        level="error",
        source="api",
        message=f"Unhandled {exc_type}: {str(exc)}",
        request=request,
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        traceback=traceback_str,
        extra={"exception_type": exc_type},
        # One Sentry event, the exception, carrying the scope's tags. A message
        # event here as well split every 500 into two issues.
        exc=exc,
    )

    return _safe_json_response(
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "An internal server error occurred. Our team has been notified.",
        get_correlation_id(),
        request,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# REGISTRATION
# ═══════════════════════════════════════════════════════════════════════════════

def register_exception_handlers(app: FastAPI) -> None:
    """Register all exception handlers on the FastAPI app."""
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(Exception, generic_exception_handler)
    logger.info("Global exception handlers registered")
