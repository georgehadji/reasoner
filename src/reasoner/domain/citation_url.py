"""How a cited web address is found in prose, and when two of them are the same page.

One owner for both rules (hunt 2026-12-31 #5). The synthesis phase uses them to
keep or unlink a citation, and the evidence service to keep or cap ``VERIFIED``.
Those two must agree. When the match took markdown or punctuation into the
address, or the comparison was by spelling, genuine links were removed as
inventions: ``**https://x.org/a**``, ``<https://x.org/a>``, ``https://x.org/a#s2``.

Pure functions, no I/O.
"""

from __future__ import annotations

import re
from urllib.parse import quote, unquote, urlsplit, urlunsplit

# One level of balanced parentheses or brackets is part of a URL (Wikipedia's
# ``Foo_(bar)``, a query's ``ids[]=1``). An unbalanced one is prose, and so are
# markup, quotation marks, an em dash, an ellipsis and CJK punctuation.
_URL = (
    r"https?://(?:[^\s()\[\]<>\"|*«»“”‘’—…。、，；：！？「」『』（）【】]"
    r"|\([^\s()]*\)|\[[^\s\[\]]*\])+"
)
MARKDOWN_LINK_RE = re.compile(
    rf"\[([^\[\]]+)\]\(\s*<?({_URL})>?(?:\s+\"[^\"\n]*\")?\s*\)", re.IGNORECASE
)
# An autolink matches with its angle brackets, so removing one leaves no "<>".
BARE_URL_RE = re.compile(rf"<{_URL}>|{_URL}", re.IGNORECASE)

_TRACKING_PARAMS = frozenset({"gclid", "fbclid", "msclkid"})


def _is_tracking(name: str) -> bool:
    name = name.lower()
    return name.startswith("utm_") or name in _TRACKING_PARAMS


def _decoded(text: str, delimiters: str) -> str:
    """Percent-decoded, except the characters that would then split the URL differently."""
    text = unquote(text)
    for char in delimiters:  # "%" comes first, so it does not encode the others twice
        text = text.replace(char, quote(char, safe=""))
    return text


def url_identity(url: str) -> str:
    """The page a URL points at, as a comparable string.

    Ignores what does not change the page: case of scheme and host, the
    fragment, tracking parameters, percent-encoding, a trailing
    slash, and trailing punctuation or markup. A different host, path or
    ordinary query is a different page. Idempotent, and never raises.
    """
    text = url.strip().strip("<>").rstrip(".,;:!?'_*")
    if text.lower().endswith("'s"):
        text = text[:-2]
    try:
        parts = urlsplit(text)
    except ValueError:  # e.g. an unclosed IPv6 host
        return text
    query = "&".join(
        _decoded(pair, "%&#") for pair in parts.query.split("&")
        if pair and not _is_tracking(pair.partition("=")[0])
    )
    path = _decoded(parts.path, "%?#").rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))
