"""Port: the tracing client phase spans are written to.

The Langfuse adapter fills it when it creates its client, so
``core/observability/phase_span.py`` no longer reaches into
``infrastructure.observability`` by module path (audit 8, WS1-4). ``None``
means tracing is off.
"""

from __future__ import annotations

from typing import Any

_TRACING_CLIENT: Any = None


def set_tracing_client(client: Any) -> None:
    global _TRACING_CLIENT
    _TRACING_CLIENT = client


def get_tracing_client() -> Any:
    return _TRACING_CLIENT
