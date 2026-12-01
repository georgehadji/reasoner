"""Every contract-2 exception names the port that retires it and an owner (audit 8, WS1-7).

Contract 2 (application must not import infrastructure) only ratchets down.
A line with no `# retire:` header above it is debt nobody has planned to pay.
"""

from __future__ import annotations

import re
from pathlib import Path

IMPORTLINTER = Path(__file__).resolve().parents[2] / ".importlinter"
HEADER = re.compile(r"^# retire: .+; owner: \S")


def _contract2_ignore_block(text: str) -> list[str]:
    section = text.split("[importlinter:contract:2]", 1)[1].split("\n[", 1)[0]
    lines = section.split("ignore_imports =\n", 1)[1].splitlines()
    return [line.strip() for line in lines if line.startswith((" ", "\t")) and line.strip()]


def edges_without_header(block: list[str]) -> list[str]:
    missing, header_seen = [], False
    for line in block:
        if line.startswith("#"):
            header_seen = bool(HEADER.match(line))
        elif not header_seen:
            missing.append(line)
    return missing


def test_every_contract2_line_has_a_retirement_header():
    block = _contract2_ignore_block(IMPORTLINTER.read_text(encoding="utf-8"))
    assert any("->" in line for line in block), "contract 2 ignore block not found"
    assert edges_without_header(block) == []


def test_checker_flags_an_unheaded_line():
    block = [
        "reasoner.application.x -> reasoner.infrastructure.y",
        "# retire: core/ports/z.py; owner: WS1-10",
        "reasoner.application.a -> reasoner.infrastructure.b",
        "# a plain comment is not a header",
        "reasoner.application.c -> reasoner.infrastructure.d",
    ]
    assert edges_without_header(block) == [
        "reasoner.application.x -> reasoner.infrastructure.y",
        "reasoner.application.c -> reasoner.infrastructure.d",
    ]
