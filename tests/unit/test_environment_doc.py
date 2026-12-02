"""docs/ENVIRONMENT.md and .env.example agree with every env read under src/ (audit 8 WS11-7).

Loads the generator by path and uses its AST scan; never imports reasoner.api or
reasoner.core.settings, so no CSRF env is needed.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "ENVIRONMENT.md"
ENV_EXAMPLE = ROOT / ".env.example"


@pytest.fixture(scope="module")
def gen():
    spec = importlib.util.spec_from_file_location(
        "gen_environment_doc", ROOT / "scripts" / "gen_environment_doc.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _doc_text() -> str:
    return DOC.read_text(encoding="utf-8")


def _rows(text: str) -> set[str]:
    return set(re.findall(r"^\| `([A-Z][A-Z0-9_]+)` \|", text, re.M))


def _generated_region(gen, text: str) -> str:
    return text.split(gen.BEGIN, 1)[1].split(gen.END, 1)[0]


def test_every_variable_read_under_src_is_documented(gen):
    read, _ = gen.scan()
    missing = sorted(set(read) - _rows(_doc_text()))
    assert not missing, f"read under src/ but not in docs/ENVIRONMENT.md: {missing}"


def test_every_generated_row_is_read_under_src(gen):
    read, _ = gen.scan()
    # Rows outside the generated region (frontend, Compose, Caddy) are excluded on purpose.
    extra = sorted(_rows(_generated_region(gen, _doc_text())) - set(read))
    assert not extra, f"documented in the generated table but nothing under src/ reads it: {extra}"


def test_generated_region_is_current(gen):
    found, _ = gen.scan()
    text = _doc_text()
    assert gen.apply(text, gen.render(found)) == text, "run: python scripts/gen_environment_doc.py"


def test_env_example_names_are_documented(gen):
    # Subset rule: .env.example may omit variables, but must not name one the docs do not know.
    names = set(
        re.findall(r"^#?[ \t]*([A-Z][A-Z0-9_]*)=", ENV_EXAMPLE.read_text(encoding="utf-8"), re.M)
    )
    unknown = sorted(names - _rows(_doc_text()))
    assert not unknown, f".env.example names undocumented variables: {unknown}"
