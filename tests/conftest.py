import os

# docs/plans/root-cause-remediation-2026-09-07.md P3 step 1. core/settings.py's
# ~90 fields are plain class attributes computed once at that module's first
# import, not a pydantic-settings model rebuilt per test -- so the only way to
# keep a developer's own .env out of the suite is to stop it from ever loading,
# before anything below imports a reasoner module and triggers that first
# import. D7 (test_deprecated_alias_still_routes) failed on any machine whose
# .env set DEEPSEEK_API_KEY, because build_provider() then took the
# DeepSeek-direct branch. setdefault, not assignment: a developer who runs the
# slow/integration lane by hand and deliberately wants real .env credentials
# can `export REASONER_SKIP_DOTENV=0` first.
os.environ.setdefault("REASONER_SKIP_DOTENV", "1")

# REASONER_SKIP_DOTENV keeps .env out, not keys a developer shell exports, and
# settings reads those at its first import. A real ANTHROPIC_API_KEY there lets
# build_provider pick the direct adapter and a mocked test make a billed call.
# CI exports none of these; the live lane needs only OPENROUTER_API_KEY.
# Set REASONER_KEEP_VENDOR_KEYS=1 to keep them for a deliberate live run.
if os.environ.get("REASONER_KEEP_VENDOR_KEYS") != "1":
    for _vendor_key in (
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "MISTRAL_API_KEY", "DEEPSEEK_API_KEY",
        "XAI_API_KEY", "PERPLEXITY_API_KEY", "NVIDIA_API_KEY", "GOOGLE_API_KEY",
        "GEMINI_API_KEY", "DASHSCOPE_API_KEY", "COHERE_API_KEY", "DEEPL_API_KEY",
        "BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY", "TAVILY_API_KEY", "CORE_API_KEY",
        "RESEND_API_KEY",
    ):
        os.environ.pop(_vendor_key, None)

# Mirror the env the CI test job sets (.github/workflows/test.yml) so a local
# `pytest tests/` behaves the same as CI. Without JWT_SECRET_KEY in particular,
# ~9 test modules fail at COLLECTION -- LocalAuthAdapter validates the key's
# length when it is constructed at module import time (e.g. test_ocr.py), so
# the error happens before any test runs and takes the whole file with it.
#
# setdefault, not assignment: a value already exported by CI or by a developer
# with real credentials always wins. These are placeholders, never credentials,
# and they are confined to the test process -- production still requires the
# real values via settings.
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-not-for-production-use-only")
os.environ.setdefault("CSRF_ENFORCE_BACKEND", "false")
# Must look like a real key (sk-/sk-or- prefix): health_validator.validate_all(),
# triggered by any test that starts the FastAPI app lifespan, treats a
# malformed key as "missing" and permanently flips settings.COHERE_RERANK_ENABLED /
# DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED to False via direct attribute assignment on the
# frozen settings singleton -- no restore, so it silently poisons every later
# test sharing that xdist worker.
os.environ.setdefault("OPENROUTER_API_KEY", "sk-or-test-dummy-openrouter-key-placeholder")
os.environ.setdefault("RATE_LIMITER_REDIS_FAILURE_MODE", "fail_open")
# The suite runs with no Valkey, like CI. Linux refuses that connection at once;
# Windows takes the full 2s connect timeout per attempt, about 4s per endpoint
# test. Testing against a real Valkey? Export a longer value, and on Windows put
# 127.0.0.1 in VALKEY_URL: localhost tries ::1 first, which can use up 0.05s.
os.environ.setdefault("VALKEY_CONNECT_TIMEOUT_SECONDS", "0.05")
# JEV_MODE defaults to "active" in settings, and the placeholder key above
# looks real -- so without this, any test that starts the app lifespan would
# install a live jev adapter and send real requests to OpenRouter. Tests that
# exercise jev inject a fake DecisionPort and set the mode themselves.
os.environ.setdefault("JEV_MODE", "off")
# Tests that start the app lifespan must not start the maintenance loop.
os.environ.setdefault("MAINTENANCE_LOOP_ENABLED", "false")
# The event store (and pipeline ownership, which shares its file) defaulted to
# src/reasoner/events.db, so the suite wrote into the developer's own store and
# its rows outlived the run. Ownership is first-writer-wins (SEC-7), so a test
# with a fixed client_run_id then got 409 on the next run, from a row a random
# user had claimed last time. One fresh file per process (each xdist worker).
import tempfile  # noqa: E402

_db_dir = tempfile.mkdtemp(prefix="reasoner-test-")
os.environ.setdefault("EVENT_STORE_DB_PATH", os.path.join(_db_dir, "events.db"))
# Same reason: its default is under the developer's home directory.
os.environ.setdefault("ACR_TELEMETRY_DB_PATH", os.path.join(_db_dir, "call_telemetry.db"))

import asyncio

import pytest

from reasoner.application.event_bus.bus import reset_event_bus
from reasoner.core.ports.model_registry_port import set_model_registry_port
from reasoner.core.ports.scraper_port import set_scraper
from reasoner.core.ports.search_port import set_search_client_factory
from reasoner.core.ports.shared_cache_port import set_shared_cache_port
from reasoner.core.rerank import reset_rerank_circuit
from reasoner.infrastructure.llm.registry import RegistryAdapter
from reasoner.infrastructure.observability.langfuse_subscriber import reset_langfuse
from reasoner.infrastructure.rate_limiter import reset_rate_limiter_state
from reasoner.infrastructure.scraper import scrape_urls
from reasoner.infrastructure.search.discovery import get_search_client
from reasoner.token_cache import reset_token_cache

# A CI job that provides an optional dependency sets its REQUIRE_* flag. There a skip
# for that dependency means the job is broken, not that the dependency is absent, so
# fail the run instead of reporting green with every such test skipped.
#   REQUIRE_MCP: job `mcp-extra` installs the `mcp` extra (audit 8 WS7-1).
#   REQUIRE_PG: job `alembic-schema-contract` runs a Postgres service (audit 8 WS7-3).
_REQUIRED = {"REQUIRE_MCP": "mcp", "REQUIRE_PG": "REASONER_TEST_PG_DSN not set"}
_REQUIRED_SKIPS: list[str] = []


def _note_required_skip(report) -> None:
    if not report.skipped:
        return
    for flag, reason in _REQUIRED.items():
        if os.environ.get(flag) == "1" and reason in str(report.longrepr):
            _REQUIRED_SKIPS.append(f"{flag}: {report.nodeid}")


def pytest_collection_modifyitems(config, items):
    """Skip the live-provider tests unless a real OpenRouter key was exported.

    The placeholder key set above (and CI's own) passes every
    skipif(not os.environ.get("OPENROUTER_API_KEY")) guard, so an unfiltered
    `pytest tests/` sent the live tests' requests with it. Those are the
    integration tests whose skipif names OPENROUTER_API_KEY. The offline tests in
    test_openrouter.py carry the same guard but no integration mark: they only
    build providers, and need the placeholder to do it. Placeholder markers as
    in tests/test_methods.py::_is_usable_api_key.
    """
    key = os.environ.get("OPENROUTER_API_KEY", "").lower()
    markers = ("dummy", "placeholder", "not-for-production", "ci-test", "test-")
    if key and not any(marker in key for marker in markers):
        return
    skip = pytest.mark.skip(reason="no real OPENROUTER_API_KEY (only a placeholder)")
    for item in items:
        if item.get_closest_marker("integration") and any(
            "OPENROUTER_API_KEY" in str(m.kwargs.get("reason", ""))
            for m in item.iter_markers("skipif")
        ):
            item.add_marker(skip)


def pytest_collectreport(report):
    _note_required_skip(report)


def pytest_runtest_logreport(report):
    _note_required_skip(report)


def pytest_sessionfinish(session, exitstatus):
    if _REQUIRED_SKIPS:
        print(f"\n{len(_REQUIRED_SKIPS)} required test(s) were skipped: {_REQUIRED_SKIPS[:5]}")
        session.exitstatus = 1

# The port is a process-global injected by each composition root (api/__init__.py,
# main.py, headless.py). Tests have no composition root, so anything reaching
# get_model_registry_port() raised "ModelRegistryPort not injected" unless some
# earlier test happened to import the app first — making failures depend on
# collection order and on how xdist sharded the run. Done at import time rather
# than in a fixture so it is in place before collection, and once per worker.
set_model_registry_port(RegistryAdapter())
set_search_client_factory(get_search_client)
set_scraper(scrape_urls)


@pytest.fixture(autouse=True)
def no_direct_vendor_fallback(request, monkeypatch):
    """REASONER_SKIP_DOTENV keeps .env out, but a developer shell can still
    export real ANTHROPIC/PERPLEXITY/... keys, and a test whose fake OpenRouter
    call fails would then walk the direct-vendor chain and make a billed call.
    Off unless a test sets it True itself; the live lane keeps the real default."""
    if request.node.get_closest_marker("integration") or request.node.get_closest_marker("slow"):
        return
    from reasoner.core.settings import settings

    monkeypatch.setattr(settings, "MULTI_PROVIDER_FALLBACK_ENABLED", False)


@pytest.fixture(autouse=True)
def reset_shared_pg_pool():
    """The shared Postgres pool is process-global; tests that fake create_pool
    must not leak a fake pool into the next test."""
    from reasoner.infrastructure.persistence import pg_pool

    pg_pool._slots.clear()
    yield
    pg_pool._slots.clear()


@pytest.fixture(autouse=True)
def no_unsettled_retry_task(monkeypatch):
    """A settlement failure with no Valkey queues the run and starts a task that
    sleeps 60s; left behind, it is destroyed pending at loop close. Queue only;
    tests of the retry await run_observability._drain_pending themselves."""
    from reasoner.api import run_observability

    run_observability._pending.clear()
    monkeypatch.setattr(run_observability, "_drainer", None)
    monkeypatch.setattr(run_observability, "_start_drainer", lambda: None)


@pytest.fixture(autouse=True)
def no_real_provision_pool(monkeypatch):
    """The deleted-account lookup fails closed (503) when Postgres is unreachable.
    Tests that exercise JWT auth have no database, so answer "not deleted";
    tests of the lookup itself patch _get_provision_pool again."""

    class _Pool:
        async def fetchval(self, *_a):
            return None

        async def execute(self, *_a):
            return None

    async def _pool():
        return _Pool()

    monkeypatch.setattr("reasoner.api.dependencies._get_provision_pool", _pool)


@pytest.fixture(autouse=True)
async def auto_clean_state():
    """Fixture to reset all global state between tests."""
    # core.rerank latches a module-level failure counter open after 3 failures.
    # test_cohere_rerank.py drives enough failing calls to trip it, and the
    # circuit then short-circuits rerank_documents() for every later test on the
    # same xdist worker -- which looked like an unrelated broken fallback in
    # test_auto_rollback.py. Sync and loop-independent, so it runs outside the
    # loop branches below.
    reset_rerank_circuit()

    # The rate limiter keys its in-memory buckets by client IP, and every
    # TestClient request presents the same one, so the bucket drains as a
    # session progresses and later API tests get 429s instead of the response
    # they assert on. Same shape as the rerank circuit above: sync and
    # loop-independent, so it runs outside the loop branches below.
    reset_rate_limiter_state()

    # /api/discover keeps a per-worker TTL cache; a result cached by one test
    # must not answer another test's request.
    from reasoner.api.routes.legacy_widgets import _discover_cache

    _discover_cache.clear()

    # api/__init__.py's lifespan injects a real SharedCachePort on startup
    # and (as of this fix) clears it on shutdown -- but any test that starts
    # the app without a matching clean shutdown, or that ran before this
    # fix landed, can still leave a real adapter injected. A test whose
    # fake gate has no .router attribute then breaks only when this global
    # happens to be non-None, which depends on xdist worker assignment and
    # collection order, not on the test's own logic. Same shape as the
    # rerank circuit and rate limiter above.
    set_shared_cache_port(None)

    # Ensure event loop is running for async resets
    if asyncio.get_event_loop().is_running():
        reset_event_bus()
        reset_langfuse()
        await reset_token_cache()
    else:
        # If loop is not running, create a new one for the reset operations
        async def _run_resets():
            reset_event_bus()
            reset_langfuse()
            await reset_token_cache()
        asyncio.run(_run_resets())

    yield

    # Also reset after the test
    if asyncio.get_event_loop().is_running():
        reset_event_bus()
        reset_langfuse()
        await reset_token_cache()
    else:
        async def _run_resets_after():
            reset_event_bus()
            reset_langfuse()
            await reset_token_cache()
        asyncio.run(_run_resets_after())


@pytest.fixture
def anonymous_trial_open(monkeypatch):
    """Let anonymous runs past the per-IP trial cap.

    Audit 8 D13 made an unreachable Valkey refuse anonymous runs (503). Tests that
    exercise a route as an anonymous caller are about the route, not the counter, so
    they must not depend on a Valkey being up. The cap itself is tested in
    tests/test_anonymous_trial_policy.py.
    """
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "reasoner.api.run_admission.enforce_anonymous_trial_cap", AsyncMock(return_value=None)
    )
