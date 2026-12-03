"""Every relative markdown link in tracked docs must resolve to an existing path."""
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
_FENCE = re.compile(r"^\s*(```|~~~)")
_CODE = re.compile(r"`[^`\n]*`")
_LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+(?:\s+\"[^\"]*\")?)\)")
_LINE = re.compile(r"(:\d+(-\d+)?|#L\d+(-L?\d+)?)$")


def _files():
    out = subprocess.run(
        ["git", "ls-files", "*.md"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    for f in out.splitlines():
        in_scope = f.startswith(("docs/", ".claude/commands/")) or "/" not in f
        if in_scope or f == "graphify/README.md":
            if (ROOT / f).exists():
                yield f


def _broken(rel):
    base, bad, fenced = (ROOT / rel).parent, [], None
    text = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
    for n, line in enumerate(text.splitlines(), 1):
        m = _FENCE.match(line)
        if m:
            fenced = None if fenced == m.group(1) else (fenced or m.group(1))
            continue
        if fenced:
            continue
        for t in _LINK.findall(_CODE.sub("", line)):
            t = t.split(' "')[0].strip().strip("<>")
            if not t or t.startswith(("http:", "https:", "mailto:", "#")) or "://" in t:
                continue
            t = _LINE.sub("", t.split("?")[0].split("#")[0])
            if not t:
                continue
            p = unquote(t)
            path = ROOT / p.lstrip("/") if p.startswith("/") else base / p
            if not path.exists():
                bad.append(f"{rel}:{n}: {t}")
    return bad


def test_doc_links_resolve():
    bad = [b for f in _files() for b in _broken(f)]
    assert not bad, f"{len(bad)} broken links:\n" + "\n".join(bad)
