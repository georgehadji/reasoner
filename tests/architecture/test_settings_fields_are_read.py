"""Every Settings field has a reader outside settings.py (audit 8 WS12-6).

Eight fields had none: an operator could set one, see nothing change, and
believe a control was off that never existed. Keep the list from regrowing.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "reasoner"
SETTINGS = SRC / "core" / "settings.py"


def test_every_settings_field_is_read_somewhere() -> None:
    tree = ast.parse(SETTINGS.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Settings")
    fields = [n.target.id for n in cls.body if isinstance(n, ast.AnnAssign)]
    fields += [n.name for n in cls.body if isinstance(n, ast.FunctionDef)]
    own = SETTINGS.read_text(encoding="utf-8")
    corpus = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in SRC.rglob("*.py")
        if p != SETTINGS
    )
    # An attribute read inside settings.py (``self.X``, ``s.X``) counts too; the
    # ``os.getenv("X")`` that defines a field does not.
    unread = [
        f for f in fields
        if not re.search(rf"\b{f}\b", corpus) and not re.search(rf"\.{f}\b", own)
    ]
    assert not unread, f"Settings fields nothing reads: {unread}"
