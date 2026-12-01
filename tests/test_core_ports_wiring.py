"""Every entry point fills the core ports a pipeline run needs.

The stdio MCP server filled none, so its runs searched and scraped nothing
without raising: SearchService and the scrape flows log and continue when a
port is empty (audit 8 Phase 6 review).
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def test_inject_core_ports_fills_every_pipeline_port(monkeypatch):
    from reasoner.core import search
    from reasoner.core.ports import model_registry_port, scraper_port, search_port
    from reasoner.infrastructure.wiring import inject_core_ports

    monkeypatch.setattr(search, "_BUILD_PROVIDER", None)
    monkeypatch.setattr(model_registry_port, "_REGISTRY_PORT", None)
    monkeypatch.setattr(scraper_port, "_SCRAPER", None)
    monkeypatch.setattr(search_port, "_SEARCH_CLIENT_FACTORY", None)

    inject_core_ports()

    assert search._BUILD_PROVIDER is not None
    assert model_registry_port._REGISTRY_PORT is not None
    assert scraper_port._SCRAPER is not None
    assert search_port._SEARCH_CLIENT_FACTORY is not None


@pytest.mark.parametrize("path", [
    "mcp_server.py",
    "src/reasoner/main.py",
    "src/reasoner/headless.py",
    "src/reasoner/api/__init__.py",
])
def test_entry_point_calls_inject_core_ports(path):
    assert "inject_core_ports()" in (ROOT / path).read_text(encoding="utf-8")


def test_print_presets_summary_keeps_stdout_open_on_error(monkeypatch):
    """The wrapper over sys.stdout.buffer is detached even when a row fails."""
    import gc

    import reasoner.presets as presets

    def no_port(_preset):
        raise RuntimeError("Model registry port not injected")

    monkeypatch.setattr(presets, "missing_keys", no_port)
    with pytest.raises(RuntimeError):
        presets.print_presets_summary()
    gc.collect()

    print("stdout still open")  # ValueError if the buffer was closed
