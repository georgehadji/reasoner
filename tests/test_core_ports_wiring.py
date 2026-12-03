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
    from reasoner.core.ports import memory_port, model_registry_port, scraper_port, search_port
    from reasoner.infrastructure.wiring import inject_core_ports
    from reasoner.neuro import server as neuro_server

    sentinel = object()
    monkeypatch.setattr(neuro_server, "get_neuro_service", lambda: sentinel)
    monkeypatch.setattr(model_registry_port, "_REGISTRY_PORT", None)
    monkeypatch.setattr(scraper_port, "_SCRAPER", None)
    monkeypatch.setattr(search_port, "_SEARCH_CLIENT_FACTORY", None)
    monkeypatch.setattr(memory_port, "_MEMORY_PORT", None)

    inject_core_ports()

    assert memory_port._MEMORY_PORT is sentinel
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
    source = (ROOT / path).read_text(encoding="utf-8")
    assert "inject_core_ports()" in source
    # One composition root (audit 8 WS1-10): no entry point wires these itself.
    for setter in ("set_memory_port(", "inject_decision_port(", "set_build_provider("):
        assert setter not in source, f"{path} wires {setter} by hand"


def test_a_broken_memory_service_does_not_stop_wiring(monkeypatch):
    from reasoner.core.ports import scraper_port
    from reasoner.infrastructure.wiring import inject_core_ports
    from reasoner.neuro import server as neuro_server

    def broken():
        raise RuntimeError("bad neuro config")

    monkeypatch.setattr(neuro_server, "get_neuro_service", broken)
    monkeypatch.setattr(scraper_port, "_SCRAPER", None)

    inject_core_ports()  # must not raise

    assert scraper_port._SCRAPER is not None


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
