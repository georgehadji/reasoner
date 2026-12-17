"""What reasoner.api.sentry hands to sentry_sdk.init, and what leaves in an event."""

from __future__ import annotations

import pytest

from reasoner.api import sentry

# Shaped like an OpenRouter key; matches the sk- rule in core/logging_utils.
FAKE_KEY = "sk-or-v1-" + "a1b2c3d4" * 6


def test_exception_text_and_breadcrumbs_are_redacted_before_sending():
    """An upstream error can echo a key back. Sentry's own data collection scrubs
    headers, query strings and bodies, not exception values or messages."""
    event = {
        "exception": {"values": [{"type": "RuntimeError", "value": f"rejected {FAKE_KEY}"}]},
        "logentry": {"message": f"Unhandled RuntimeError: rejected {FAKE_KEY}"},
        "breadcrumbs": {"values": [{"message": f"POST with Bearer {FAKE_KEY}"}]},
        "level": "error",
        "timestamp": 1.5,
    }

    out = sentry._redact_event(event, {})

    assert FAKE_KEY not in repr(out)
    assert out["exception"]["values"][0]["type"] == "RuntimeError"
    assert out["level"] == "error" and out["timestamp"] == 1.5


def test_init_sentry_redacts_events_and_leaves_5xx_to_the_error_handler(monkeypatch):
    pytest.importorskip("sentry_sdk")
    seen: dict = {}
    monkeypatch.setattr(sentry.sentry_sdk, "init", lambda **kw: seen.update(kw))
    monkeypatch.setattr(sentry.settings, "SENTRY_DSN", "https://k@o0.ingest.sentry.io/1")

    sentry.init_sentry()

    assert seen["before_send"] is sentry._redact_event
    assert seen["before_send_span"] is sentry._redact_event
    # error_handler reports each 5xx with its correlation id; the integrations
    # capturing them too split one failure into two events.
    for integration in seen["integrations"]:
        assert not integration.failed_request_status_codes, type(integration).__name__
    # sentry-sdk 3's profiling is continuous and billed per profile hour: opt-in only.
    assert not {k for k in seen if k.startswith("profile")}
