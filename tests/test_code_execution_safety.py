"""Regression tests for the generated-code execution containment guard."""

from __future__ import annotations

import pytest

from reasoner.core.code_safety import CodeSafetyError, check_code_safety


def test_filesystem_imports_are_blocked() -> None:
    for source in (
        "from pathlib import Path\nPath('secret').read_text()",
        "from pathlib import Path\nPath('secret').write_text('x')",
        "import io\nio.open('secret')",
    ):
        try:
            check_code_safety(source)
        except CodeSafetyError:
            continue
        raise AssertionError("filesystem access must be rejected")


def test_pickle_deserialization_is_blocked() -> None:
    try:
        check_code_safety("import pickle\npickle.loads(b'payload')")
    except CodeSafetyError:
        return
    raise AssertionError("pickle deserialization must be rejected")


@pytest.mark.parametrize("source", [
    "print('a-b'.replace('-', '+'))",
    "from datetime import datetime\nprint(datetime(2026, 1, 1).replace(day=2))",
    "import json\nprint(json.loads('[1, 2]'))",
])
def test_plain_string_date_and_json_code_is_allowed(source: str) -> None:
    check_code_safety(source)


@pytest.mark.parametrize("source", [
    "import os\nos.replace('a', 'b')",
    "from pathlib import Path\nPath('a').replace('b')",
    "import pickle as json\njson.loads(b'payload')",
    "import marshal\nmarshal.loads(b'payload')",
    "x.loads(b'payload')",
    "import json\njson.load(x)",
])
def test_file_moves_and_other_deserializers_stay_blocked(source: str) -> None:
    with pytest.raises(CodeSafetyError):
        check_code_safety(source)
