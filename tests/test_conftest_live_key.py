"""The conftest hook that keeps live-provider tests from running on a placeholder key."""
from __future__ import annotations

from pathlib import Path

import pytest

_GUARD = pytest.mark.skipif(False, reason="OPENROUTER_API_KEY not set").mark
_INTEGRATION = pytest.mark.integration.mark


class _Item:
    def __init__(self, *marks):
        self.marks = list(marks)

    def get_closest_marker(self, name):
        return next((m for m in self.marks if m.name == name), None)

    def iter_markers(self, name):
        return (m for m in self.marks if m.name == name)

    def add_marker(self, marker):
        self.marks.append(marker.mark)

    def skipped(self):
        return any(m.name == "skip" for m in self.marks)


def _hook(pytestconfig):
    tests_dir = Path(__file__).parent
    for plugin in pytestconfig.pluginmanager.get_plugins():
        path = getattr(plugin, "__file__", None)
        if path and Path(path) == tests_dir / "conftest.py":
            return plugin.pytest_collection_modifyitems
    raise AssertionError("tests/conftest.py is not loaded")


@pytest.mark.parametrize("key", ["", "sk-or-placeholder-key", "dummy", "ci-test-key"])
def test_a_placeholder_key_skips_only_the_live_tests(pytestconfig, monkeypatch, key):
    monkeypatch.setenv("OPENROUTER_API_KEY", key)
    live, offline = _Item(_INTEGRATION, _GUARD), _Item(_GUARD)
    _hook(pytestconfig)(pytestconfig, [live, offline])
    assert live.skipped() and not offline.skipped()


def test_a_real_key_runs_the_live_tests(pytestconfig, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-abcdef")
    live = _Item(_INTEGRATION, _GUARD)
    _hook(pytestconfig)(pytestconfig, [live])
    assert not live.skipped()
