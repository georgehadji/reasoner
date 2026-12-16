"""scripts/ci-local.sh must gate at the limits CI uses.

It drifted three times (ruff 2243 vs 2242, then 1902 vs 1830, silent failures
87 vs 84), so the local gate passed code CI rejected.
"""

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
_LIMIT = re.compile(r"scripts/(\w+)\.py(?: --contract (\d+))? --max (\d+)")


def _limits(text: str) -> dict[tuple[str, str], int]:
    return {(script, contract or ""): int(n) for script, contract, n in _LIMIT.findall(text)}


def test_ci_local_limits_match_the_workflows():
    local = _limits((ROOT / "scripts" / "ci-local.sh").read_text(encoding="utf-8"))
    ci = _limits("\n".join(
        p.read_text(encoding="utf-8") for p in sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    ))
    assert local, "no ratchet gates found in ci-local.sh"
    drift = {k: (v, ci.get(k)) for k, v in local.items() if ci.get(k) != v}
    assert not drift, f"ci-local.sh vs workflows, (local, ci): {drift}"
