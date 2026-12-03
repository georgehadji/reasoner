"""Environment for child Python processes that import ``reasoner``.

pytest.ini's ``pythonpath = src`` only reaches the test process. A child started
with ``sys.executable`` gets a bare interpreter, so ``import reasoner`` fails
unless the package happens to be installed.
"""

from __future__ import annotations

import os
from pathlib import Path

SRC = str(Path(__file__).resolve().parents[2] / "src")


def subprocess_env(**overrides: str) -> dict[str, str]:
    """``os.environ`` plus ``overrides``, with ``<repo>/src`` first on PYTHONPATH."""
    env = {**os.environ, **overrides}
    env["PYTHONPATH"] = os.pathsep.join(p for p in (SRC, env.get("PYTHONPATH", "")) if p)
    return env
