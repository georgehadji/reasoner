"""FastAPI dependency providers for application services, the event bus and store.

Moved out of ``api/dependencies.py`` (audit 8 WS12-14), which re-exports them.
"""

from __future__ import annotations

from fastapi import Request

from reasoner.application.services.pipeline_service import PipelineService
from reasoner.application.services.preset_service import PresetService
from reasoner.application.services.search_service import SearchService
from reasoner.application.services.watermark_service import WatermarkService

# ── Pipeline & Preset Services ──

def get_preset_service() -> PresetService:
    """Dependency provider for PresetService."""
    from reasoner.application.services.preset_service import PresetService
    return PresetService()

def get_pipeline_service() -> PipelineService:
    """Dependency provider for PipelineService."""
    from reasoner.application.services.pipeline_service import PipelineService
    return PipelineService()

def get_search_service() -> SearchService:
    """Dependency provider for SearchService."""
    from reasoner.application.services.search_service import SearchService
    return SearchService()

def get_watermark_service() -> WatermarkService:
    """Dependency provider for WatermarkService."""
    from reasoner.infrastructure.watermark.pixel.noop import NoopPixelScrubber
    from reasoner.infrastructure.watermark.scrubber import ImageMarkScrubber
    return WatermarkService(image_scrubber=ImageMarkScrubber(), pixel=NoopPixelScrubber())

# ── Event Bus & Event Store Dependency Providers ──

def get_event_bus(request: Request):
    """FastAPI dependency: provides the shared EventBus."""
    from reasoner.application.event_bus.bus import get_event_bus
    return get_event_bus()


def get_event_store(request: Request):
    """FastAPI dependency: provides the shared EventStore."""
    from reasoner.infrastructure.persistence.event_store import get_event_store
    return get_event_store()
