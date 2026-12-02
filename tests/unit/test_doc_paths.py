"""Every repo file path a doc names must exist (audit 8 WS11-6 / WS11-14).

A path is a backticked token or markdown-link target that starts with a
top-level repo directory and ends in a file extension. Skipped on purpose:
URLs, globs (``*``), placeholders (``<...>`` / ``{...}``), paths that run
through generated or runtime directories (they are absent in a clean
checkout), and ``.gitignore``d output. Paths in prose without backticks are
not scanned.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

DOCS = [
    "ARCHITECTURE_MINDMAP.md",
    "README.md",
    "PRODUCT.md",
    "CONTRIBUTING.md",
    "SAAS.md",
    "docs/METHODS.md",
    "docs/CODEBASE_MINDMAP.md",
    *sorted(str(p.relative_to(ROOT)).replace("\\", "/") for p in (ROOT / "docs" / "CODEMAPS").glob("*.md")),
    *sorted(str(p.relative_to(ROOT)).replace("\\", "/") for p in (ROOT / "docs" / "adr").glob("*.md")),
]

_TOP = r"(?:src|ui-next|scripts|tests|docs|\.github|\.claude|migrations|sdk|skills)"
_PATH = re.compile(rf"(?<![\w./-])({_TOP}/[\w./@+-]+\.[A-Za-z0-9]{{1,5}})(?![\w/])")
_TICKED = re.compile(r"`([^`\n]+)`")
_LINK = re.compile(r"\]\(([^)\s#]+)")
_RUNTIME = ("graphify-out/", "/cache/", "/logs/", "/history/", "/uploads/", "node_modules/", ".next/")


def _paths(text: str) -> set[str]:
    out: set[str] = set()
    for chunk in _TICKED.findall(text) + _LINK.findall(text):
        if "://" in chunk or any(c in chunk for c in "*<>{}"):
            continue
        out.update(m for m in _PATH.findall(chunk) if not any(r in m for r in _RUNTIME))
    return out


def _missing(text: str) -> list[str]:
    return sorted(p for p in _paths(text) if not (ROOT / p).exists())


@pytest.mark.parametrize("doc", DOCS)
def test_doc_paths_exist(doc: str) -> None:
    missing = _missing((ROOT / doc).read_text(encoding="utf-8"))
    assert not missing, f"{doc} names files that do not exist: {missing}"


def test_matcher_catches_a_fake_path() -> None:
    assert _missing("see `src/reasoner/definitely_not_a_file.py`") == ["src/reasoner/definitely_not_a_file.py"]
    assert _missing("see `src/reasoner/main.py` and [x](https://a/b/c.py)") == []
