"""Lazily built event store and CQRS handler registry for the API routes.

Moved out of ``api/__init__.py`` (audit 8 WS12-14) so route modules import it
from here instead of reaching back into the package that mounts them. Callers
look it up as ``components.get_architecture_components()`` so a test patching
this module's attribute reaches every route.
"""

from __future__ import annotations

from reasoner.application.handlers import get_handler_registry
from reasoner.infrastructure.persistence import get_event_store

_event_store = None
_handler_registry = None


def get_architecture_components():
    """Lazy initialization of new architecture components."""
    global _event_store, _handler_registry

    if _event_store is None:
        _event_store = get_event_store()

    if _handler_registry is None:
        # Create a simple router for new architecture components
        # Uses Claude as primary by default, falls back to legacy router for actual LLM calls
        from reasoner.infrastructure.llm.registry import _REGISTRY, build_provider

        # Try to get a primary provider (use first available OpenRouter model)
        primary_provider = None
        for model_id in sorted(_REGISTRY):
            if _REGISTRY[model_id].get("is_local"):
                continue
            try:
                primary_provider = build_provider(model_id)
                break
            except Exception:
                continue

        # If no provider available, create a dummy one
        if primary_provider is None:
            from reasoner.infrastructure.llm.providers.noop import NoopProvider
            primary_provider = NoopProvider(model="dummy")

        from reasoner.api.execution.pipeline import PipelineExecutionService
        _handler_registry = get_handler_registry(
            primary_provider, _event_store,
            pipeline_executor=PipelineExecutionService(),
        )

    return _event_store, _handler_registry
