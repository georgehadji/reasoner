from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer

from reasoner.core.constants import (
    CORS_MAX_AGE_SECONDS,
    TRUNCATION,
)
from reasoner.core.logging_utils import configure_logging
from reasoner.core.settings import settings

# Gunicorn configures only its own loggers, so the root logger sat at WARNING
# with no handler and every INFO line from the app was dropped; LOG_LEVEL in
# .env did nothing (audit 8 WS8-12). basicConfig leaves an already-configured
# root alone (main.py, pytest).
configure_logging(settings.LOG_LEVEL, json_output=settings.LOG_JSON)

# Setup logger
logger = logging.getLogger(__name__)

# Secret redaction (install_global_redaction) is installed at the package level
# in reasoner/__init__.py so it applies to CLI, tests, and all entry points.

# Initialize Sentry (Critical Enhancement 7.2)
from reasoner.api.sentry import init_sentry

init_sentry()

# --- Action 1.2: Observability Strictness & Metrics --- START
if settings.ENVIRONMENT == "production":
    # validate_production_settings() has already refused a boot without the keys.
    # Lightweight Langfuse connectivity probe: verify the SDK is reachable
    # by attempting a simple public-key check.  Connection errors are logged
    # but non-fatal — the app can run without observability in degraded mode.
    try:
        from langfuse import Langfuse
        _langfuse = Langfuse(
            public_key=settings.LANGFUSE_PUBLIC_KEY,
            secret_key=settings.LANGFUSE_SECRET_KEY,
        )
        _langfuse.auth_check()
        logger.info("Langfuse connectivity probe: OK")
    except Exception as probe_exc:
        logger.warning(
            "Langfuse connectivity check failed (non-fatal): %s", probe_exc
        )
# --- Action 1.2: Observability Strictness & Metrics --- END

# Register global exception handlers (Critical Enhancement 7.7)
from reasoner.api.error_handler import register_exception_handlers

# Security dependencies
security = HTTPBearer(auto_error=False)

# Import rate limiter and auth
from reasoner.api.middleware import BodySizeLimitMiddleware, SecurityHeadersMiddleware


async def _check_storage_config(uvicorn_workers: int) -> None:
    """Refuse a production storage setup that loses data or exhausts Postgres."""
    # The SQLite event store is a file on one container's disk: not shared between
    # workers or replicas, lost with an ephemeral container, and its payload
    # encryption is not a database-level control (audit 8 WS6-11).
    if settings.ENVIRONMENT == "production" and settings.EVENT_STORE_BACKEND == "sqlite":
        message = (
            "EVENT_STORE_BACKEND=sqlite is for development only. Set DATABASE_URL and "
            "EVENT_STORE_BACKEND=postgres in production."
        )
        logger.critical(message)
        raise RuntimeError(message)

    # Workers x (pool + probe) must fit under Postgres' max_connections (audit 8 WS5-7).
    if settings.DATABASE_URL:
        from reasoner.infrastructure.persistence.pg_pool import check_connection_budget

        # Outside production the verdict only logs, so a stopped dev database must
        # not hold every reload for long.
        budget_timeout = 10.0 if settings.ENVIRONMENT == "production" else 2.0
        try:
            budget_problem = await asyncio.wait_for(
                check_connection_budget(settings.DATABASE_URL, uvicorn_workers),
                timeout=budget_timeout,
            )
        except Exception as budget_exc:
            # An unreachable database is reported by the health probe; it is not a
            # budget verdict, so it does not stop startup here.
            budget_problem = None
            logger.warning("Postgres connection budget not checked: %s", budget_exc)
        if budget_problem:
            logger.critical(budget_problem)
            if settings.ENVIRONMENT == "production":
                raise RuntimeError(budget_problem)


async def _stop_background_task(task: asyncio.Task, name: str) -> None:
    """Cancel and await a background task; its own failure is logged, not raised."""
    task.cancel()
    result = (await asyncio.gather(task, return_exceptions=True))[0]
    if isinstance(result, Exception):
        logger.warning("%s ended with an error: %s", name, result)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: startup and shutdown orchestration."""
    # ── Startup ──
    from reasoner.application.event_bus.bus import get_event_bus
    from reasoner.bootstrap import init_default_subscribers
    bus = get_event_bus()
    await bus.start()
    await init_default_subscribers(bus)

    from reasoner.infrastructure.websocket import setup_event_bus_integration
    await setup_event_bus_integration()

    from reasoner.core.health_validator import validate_all
    await validate_all()

    # Valkey probe for production — warn on failure, don't block startup.
    # All Valkey consumers handle unreachable Valkey gracefully via in-memory fallback.
    if settings.ENVIRONMENT == "production":
        try:
            from reasoner.infrastructure.valkey.client import get_valkey_pool
            _probe_valkey = get_valkey_pool()
            await _probe_valkey.set("_prod_startup_probe", "1", ex=10, nx=True)
            logger.info("Valkey probe (production): reachable")
        except Exception as probe_exc:
            logger.warning(
                "Valkey is unreachable in production: %s. "
                "All Valkey consumers have in-memory fallbacks, but cross-worker "
                "cancellation and distributed rate limiting will not work. "
                "Start Valkey or set RATE_LIMITER_MODE=memory (single-worker only).",
                probe_exc,
            )

    # Production refuses these at import (core/settings.validate_production_settings);
    # elsewhere they are only warnings.
    uvicorn_workers = settings.UVICORN_WORKERS
    if uvicorn_workers > 1:
        for name in ("RATE_LIMITER_MODE", "CIRCUIT_BREAKER_MODE"):
            if getattr(settings, name) == "memory":
                logger.warning(
                    "%s=memory but UVICORN_WORKERS=%d: each worker keeps its own state. "
                    "Set %s=redis.", name, uvicorn_workers, name,
                )

    await _check_storage_config(uvicorn_workers)

    if not settings.neuro_internal_key:
        logger.warning(
            "NEURO_INTERNAL_KEY is unset: /api/neuro/* is unauthenticated. "
            "Set the same value on every API worker and on the Next server "
            "(its /api/neuro/* proxy routes forward it upstream)."
        )

    # Single-worker SSE warning: health checks time out during long pipeline runs
    if uvicorn_workers == 1 and settings.ENVIRONMENT != "development":
        logger.warning(
            "Single-worker mode detected (UVICORN_WORKERS=1). "
            "Health checks and other concurrent requests will block during "
            "long-running SSE pipeline streams (typically 30-60s). "
            "Consider UVICORN_WORKERS >= 2 for production to keep health "
            "endpoints responsive."
        )

    # Valkey reachability probe when RATE_LIMITER_MODE requires shared backend
    if settings.RATE_LIMITER_MODE in ("redis", "valkey"):
        try:
            from reasoner.infrastructure.valkey.client import get_valkey_pool
            _probe_valkey = get_valkey_pool()
            await _probe_valkey.set("_startup_probe", "1", ex=10, nx=True)
            logger.info("Valkey rate limiter probe: reachable")
        except Exception as probe_exc:
            if settings.ENVIRONMENT == "production":
                raise RuntimeError(
                    f"RATE_LIMITER_MODE={settings.RATE_LIMITER_MODE} but Valkey is "
                    f"unreachable at startup: {probe_exc}. "
                    f"Fix the Valkey connection or set RATE_LIMITER_MODE=memory "
                    f"(only safe for UVICORN_WORKERS=1)."
                ) from probe_exc
            else:
                logger.warning(
                    f"RATE_LIMITER_MODE={settings.RATE_LIMITER_MODE} but Valkey is "
                    f"unreachable at startup: {probe_exc}. "
                    f"Continuing since ENVIRONMENT={settings.ENVIRONMENT}, but rate limiting "
                    f"will fall back to in-memory (split-brain if UVICORN_WORKERS > 1)."
                )

    # ── Inject core → infra boundary dependencies ──
    # Inverts the dependency: core defines ports, infra provides impls.
    try:
        # First, so a failure further down cannot leave runs without search.
        from reasoner.infrastructure.wiring import inject_core_ports
        inject_core_ports()
        from reasoner.api.credit_deps import _get_credit_service
        from reasoner.application.services.billing_service import set_credit_service_provider
        set_credit_service_provider(_get_credit_service)
        from reasoner.infrastructure.valkey import inject_shared_cache_port
        await inject_shared_cache_port()
        logger.info("Core→infra dependencies injected (infrastructure/wiring.py)")
    except Exception as exc:
        logger.warning("Failed to inject core→infra deps: %s", exc)

    logger.info("Reasoner startup complete")
    logger.info(f"Web UI: http://{settings.SERVER_HOST}:{settings.SERVER_PORT}")
    logger.info(f"API Docs: http://{settings.SERVER_HOST}:{settings.SERVER_PORT}/docs")
    logger.info(f"WebSocket: ws://{settings.SERVER_HOST}:{settings.SERVER_PORT}/ws")
    logger.info(f"Memory limit: {MEMORY_LIMIT_MB}MB (warning at {MEMORY_WARNING_MB}MB)")
    logger.info(f"Request timeout: {REQUEST_TIMEOUT_SECONDS}s")

    # Background task: token cache eviction (B-18 fix)
    from reasoner.infrastructure.token_cache import get_token_cache
    _token_cache = get_token_cache()
    _cache_cleanup_task = await _token_cache.start_background_cleanup(interval_seconds=300)

    _maintenance_task = None
    if settings.MAINTENANCE_LOOP_ENABLED:
        from reasoner.api.maintenance import maintenance_loop

        _maintenance_task = asyncio.create_task(maintenance_loop())

    yield

    # Cancel background tasks on shutdown (reverse order). A task that already
    # died with an error re-raised it here and skipped every close below.
    if _maintenance_task is not None:
        await _stop_background_task(_maintenance_task, "maintenance loop")
    await _stop_background_task(_cache_cleanup_task, "token cache cleanup")

    try:
        from reasoner.infrastructure.websocket import get_websocket_manager
        await get_websocket_manager().stop_bridge()
    except Exception as exc:
        logger.warning("WS bridge stop failed: %s", exc)

    # Drain event bus before closing connections
    await bus.stop()

    # ── Shutdown (each close wrapped in try/except so one failure doesn't skip others) ──
    global _event_store

    try:
        # Awaits an async backend close: Postgres' is a coroutine over both pools.
        from reasoner.infrastructure.persistence import close_event_store
        await close_event_store()
        _event_store = None  # this module caches its own binding (see ~line 400)
    except Exception as exc:
        logger.warning("Event store close failed: %s", exc)

    try:
        from reasoner.infrastructure.llm.providers.openai_compat import OpenAICompatibleProvider
        await OpenAICompatibleProvider.close_shared_pool()
    except Exception as exc:
        logger.warning("OpenAI shared pool close failed: %s", exc)

    try:
        from reasoner.scraper import close_scraper_client
        await close_scraper_client()
    except Exception as exc:
        logger.warning("Scraper client close failed: %s", exc)

    try:
        # Close Valkey connection pool
        from reasoner.infrastructure.valkey.client import close_valkey_pool
        await close_valkey_pool()
    except Exception as exc:
        logger.warning("Valkey close failed: %s", exc)

    try:
        # Close shared neuro HTTP client (B4 fix — resource leak)
        from reasoner.clients import close_neuro_client
        await close_neuro_client()
    except Exception as exc:
        logger.warning("Neuro client close failed: %s", exc)

    try:
        # Close resilient neuro wrappers (Phase 0.4 — httpx leak)
        from reasoner.neuro.providers import close_all_resilient_wrappers
        await close_all_resilient_wrappers()
    except Exception as exc:
        logger.warning("Resilient wrapper close failed: %s", exc)

    await close_tier_lookup()

    from reasoner.application.services.health_service import close_health_pool
    await close_health_pool()

    try:
        from reasoner.infrastructure.valkey import close_shared_cache_port
        await close_shared_cache_port()
    except Exception as exc:
        logger.warning("Shared cache port close failed: %s", exc)

    logger.info("Reasoner shutdown complete")


app = FastAPI(title="Reasoner v2.0", lifespan=lifespan)
register_exception_handlers(app)

# Add security middleware
app.add_middleware(SecurityHeadersMiddleware)

# Add audit middleware (Critical Enhancement 6.3)
from reasoner.api.middleware import AuditMiddleware

app.add_middleware(AuditMiddleware)

# Add CORS middleware — production-aware (Critical Enhancement 6.1.2)
_env = settings.ENVIRONMENT
_allowed_origins = settings.effective_allowed_origins
if _env != "production":
    logger.warning(
        "CORS is in development mode with allow_credentials=True. "
        "Ensure no malicious sites are running on allowed origins: %s",
        _allowed_origins,
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=[
        "authorization",
        "content-type",
        "accept",
        "accept-language",
        "x-csrf-token",
        "x-requested-with",
    ],
    max_age=CORS_MAX_AGE_SECONDS,
)

# Neuro Integration
from reasoner.neuro.server import create_neuro_router

app.include_router(create_neuro_router())

from reasoner.api.dependencies import close_tier_lookup

# ─────────────────────────────────────────────────────────────────────
# CACHE
# ─────────────────────────────────────────────────────────────────────
from .cache import (
    _MEMORY_CACHE,
    CACHE_DIR,
    _cache_key,
    _load_cache,
    _save_cache,
)

# ─────────────────────────────────────────────────────────────────────
# API Endpoints
# ─────────────────────────────────────────────────────────────────────

@app.post("/api/csrf")
async def get_csrf_token():
    """Generate a signed CSRF token for frontend use."""
    from reasoner.api.csrf import generate_signed_csrf_token
    return {"token": generate_signed_csrf_token()}


# ── Agent-Facing Endpoints ──────────────────────────────────────
# Moved to reasoner.api.routes.agent: bearer-key auth (account keys or JWT,
# via get_current_user), idempotency-guarded, and metered identically to a
# web run. See that module's docstring for why this replaced the previous
# legacy-key-authenticated, unmetered handlers.

from reasoner.api.routes.agent import router as agent_router

app.include_router(agent_router)

# Run, follow-up, search, cache and stop endpoints.
from reasoner.api.routes.run import router as run_router

app.include_router(run_router)


# ─────────────────────────────────────────────────────────────────────
# FILE UPLOADS
# ─────────────────────────────────────────────────────────────────────

from reasoner.api.routes.uploads import router as uploads_router

app.include_router(uploads_router)

from reasoner.api.routes.images import router as images_router

app.include_router(images_router)

from reasoner.api.routes.provenance import router as provenance_router

app.include_router(provenance_router)


# ─────────────────────────────────────────────────────────────────────
# EXTERNAL CONTEXT INTEGRATION
# ─────────────────────────────────────────────────────────────────────

# ContextAnalysisRequest imported from .schemas


from reasoner.api.routes.context import router as context_router

app.include_router(context_router)

from reasoner.api.routes.widgets import router as widgets_router

app.include_router(widgets_router)

from reasoner.api.routes.pipelines import router as pipelines_router

app.include_router(pipelines_router)


# ─────────────────────────────────────────────────────────────────────
# LEGACY WIDGET ENDPOINTS (Fallback)
# ─────────────────────────────────────────────────────────────────────

from reasoner.api.routes.legacy_widgets import router as legacy_widgets_router

app.include_router(legacy_widgets_router)


# ─────────────────────────────────────────────────────────────────────
# SEARCH HISTORY
# ─────────────────────────────────────────────────────────────────────

from reasoner.api.routes.history import router as history_router

app.include_router(history_router)


from reasoner.api.routes.websocket import router as websocket_router

app.include_router(websocket_router)


# ─────────────────────────────────────────────────────────────────────
# API KEY VALIDATION ENDPOINT
# ─────────────────────────────────────────────────────────────────────

from reasoner.api.routes.keys import router as keys_router

app.include_router(keys_router)

from reasoner.api.routes.account_keys import router as account_keys_router
from reasoner.api.routes.credits import router as credits_router

app.include_router(credits_router)
app.include_router(account_keys_router)

from reasoner.api.routes.contact import router as contact_router
from reasoner.api.routes.estimate import router as estimate_router
from reasoner.api.routes.feedback import router as feedback_router
from reasoner.api.routes.gate import router as gate_router

app.include_router(feedback_router)
app.include_router(contact_router)
app.include_router(estimate_router)
app.include_router(gate_router)

from reasoner.api.routes.gdpr import router as gdpr_router

app.include_router(gdpr_router)

from reasoner.api.routes.errors import router as errors_router

app.include_router(errors_router)

from reasoner.api.routes.health import router as health_router
from reasoner.api.routes.telemetry import router as telemetry_router

app.include_router(health_router)
app.include_router(telemetry_router)

from reasoner.api.routes.admin import router as admin_router

app.include_router(admin_router)

# Mount SaaS router
from reasoner.api import saas_router

app.include_router(saas_router.router)

# Mount Billing router
from reasoner.api import billing_router

app.include_router(billing_router.router)

# Optional MCP Streamable-HTTP transport, off by default. Most installs use
# the stdio transport (mcp_server.py) instead; this is for hosted deployments
# that want an MCP endpoint without a second process. A missing 'mcp' extra
# must not take the whole app down -- log and continue without it.
if settings.ENABLE_MCP_HTTP:
    try:
        from reasoner.api.mcp import build_mcp_server
        app.mount("/mcp", build_mcp_server().streamable_http_app())
    except ImportError as exc:
        logger.warning("ENABLE_MCP_HTTP is set but could not be mounted: %s", exc)

# Mount Metrics endpoint (Critical Enhancement 6.1: restrict by IP)
from reasoner.api.client_ip import get_client_ip, ip_in_networks
from reasoner.api.metrics import metrics_endpoint


async def _metrics_ip_restricted(request: Request):
    allowed = [item.strip() for item in settings.METRICS_ALLOWED_IPS.split(",") if item.strip()]
    client_ip = get_client_ip(request)
    if not allowed or not ip_in_networks(client_ip, allowed):
        raise HTTPException(status_code=403, detail="Metrics access denied")

app.add_api_route("/api/metrics", metrics_endpoint, methods=["GET"], dependencies=[Depends(_metrics_ip_restricted)])


# ─────────────────────────────────────────────────────────────────────
# MEMORY LIMITS & REQUEST TIMEOUT MIDDLEWARE
# ─────────────────────────────────────────────────────────────────────


# Note: 'resource' module is Unix-only, not available on Windows
# Memory limits use psutil instead


from reasoner.api.middleware import MemoryLimitMiddleware, RequestTimeoutMiddleware

# Add memory and timeout middleware (using centralized settings)
MEMORY_LIMIT_MB = settings.MEMORY_LIMIT_MB
MEMORY_WARNING_MB = settings.MEMORY_WARNING_MB
REQUEST_TIMEOUT_SECONDS = settings.REQUEST_TIMEOUT_SECONDS

app.add_middleware(
    MemoryLimitMiddleware,
    memory_limit_mb=MEMORY_LIMIT_MB,
    warning_mb=MEMORY_WARNING_MB,
)
app.add_middleware(
    RequestTimeoutMiddleware,
    timeout_seconds=REQUEST_TIMEOUT_SECONDS,
)

# Added last, so it runs first: nothing reads a body over its cap.
app.add_middleware(BodySizeLimitMiddleware, **BodySizeLimitMiddleware.app_limits())

# ─────────────────────────────────────────────────────────────────────
# ROOT ENDPOINT
# ─────────────────────────────────────────────────────────────────────

@app.get("/")
async def root():
    return {
        "message": "Reasoner v2.0 API",
        "docs": "/docs",
        "health": "/api/health",
        "api": "/api/run",
    }


# ─────────────────────────────────────────────────────────────────────


# ─────────────────────────────────────────────────────────────────────
