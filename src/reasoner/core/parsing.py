"""
Reasoner Pipeline - Response Parsing Utilities
Robust JSON extraction from LLM responses.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Collection, Iterator
from typing import TYPE_CHECKING, Any, overload

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from reasoner.domain.core_types import EvidenceBundle

from reasoner.domain.core_types import Assumption, CritiqueScore, ReviewHypothesis
from reasoner.domain.models import PerspectiveRegistry
from reasoner.utils.json_safe import JSONDepthExceededError, safe_json_loads


class ParseError(Exception):
    """Raised when LLM response cannot be parsed into expected structure."""
    def __init__(self, message, original_content=None):
        super().__init__(message)
        self.original_content = original_content


def strip_perplexity_citations(text: str) -> str:
    """Remove Perplexity-style citation markers and source sections."""
    # The lookbehind starts a match only at the head of a run of whitespace, so
    # a long run is read once.
    text = re.sub(r"(?<!\s)\s*\[\d+\]", "", text)
    for header in ("Sources:", "Citations:"):
        idx = text.find(header)
        if idx != -1:
            text = text[:idx].rstrip()
    return text


# Known provider-injected artifacts that leak into LLM responses.
_PROVIDER_ARTIFACTS: tuple[str, ...] = (
    "Please sign in to continue your reasoning session",
    "Please sign in to continue",
    "Sign in to continue your session",
    "Your session has expired",
    "Rate limit exceeded. Please try again",
    "This content has been blocked",
    "I'm sorry, but I can't assist with that",
)


def strip_provider_artifacts(text: str) -> str:
    """Remove known provider-injected artifacts from LLM responses."""
    for artifact in _PROVIDER_ARTIFACTS:
        idx = text.find(artifact)
        if idx != -1:
            # Remove the artifact and everything after it (usually trailing junk)
            text = text[:idx].rstrip()
    return text


def strip_prose_preamble(text: str) -> str:
    """Remove leading prose before the first JSON object or array."""
    start = min(
        (text.find("{"), text.find("[")),
        default=-1,
        key=lambda x: float("inf") if x == -1 else x,
    )
    return text[start:] if start != -1 else text


def extract_json(text: str) -> dict[str, Any]:
    """
    Extract JSON object (dict) from LLM response.
    Returns {} for empty input; raises ParseError if no object found.
    """
    if not text or not text.strip():
        return {}

    # The engine reads code fences itself. Cutting an opening and a closing one
    # here broke a reply that holds more than one block (hunt 2026-12-31).
    parsed = extract_json_any(text)

    # Validate - if it's already a dict, it was successfully extracted
    if isinstance(parsed, dict):
        return parsed

    # If it's a list (which extract_json_any can return if the JSON root is an array),
    # treat it as a list of results wrapped in a "results" key to maintain dict-like behavior.
    if isinstance(parsed, list):
        return {"results": parsed}

    raise ParseError(
        f"Could not extract valid JSON object from response. "
        f"Parsed type: {type(parsed).__name__}. "
        f"First 200 chars: {text[:200]!r}"
    )


def extract_json_list(text: str) -> list[Any]:
    """
    Extract JSON array (list) from LLM response.
    Raises ParseError if no array found.
    """
    parsed = extract_json_any(text)
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        # Graceful degradation: extract values from dict
        return list(parsed.values())

    raise ParseError(
        f"Could not extract valid JSON list from response. "
        f"First 200 chars: {text[:200]!r}"
    )


def _drop_spans(text: str, opening: str, closing: str) -> str:
    """Remove each ``opening``...``closing`` span, in one pass over the text."""
    kept: list[str] = []
    pos = 0
    while (start := text.find(opening, pos)) != -1:
        end = text.find(closing, start + len(opening))
        if end == -1:
            break
        kept.append(text[pos:start])
        pos = end + len(closing)
    return "".join([*kept, text[pos:]])


def _strip_reasoning_tags(text: str) -> str:
    """Strip <think>...</think> and similar reasoning artifacts from LLM output.

    Models like Gemini 3.5 Flash, DeepSeek R1, and Qwen thinking-mode can leak
    chain-of-thought inside <think> tags even when JSON-only output is requested.
    """
    text = _drop_spans(text, "<think>", "</think>")
    text = _drop_spans(text, "<reasoning>", "</reasoning>")
    # A close with no opening tag: the model narrated its reasoning as plain
    # content ("Thinking Process: 1. Analyze...") and closed it with a bare
    # </think>, as qwen3.5-flash does. Everything before it is narration.
    _, close, answer = text.rpartition("</think>")
    if close:
        text = answer
    return text.strip()


# Public alias for use by coding phases (verbalized sampling)
strip_reasoning_tags = _strip_reasoning_tags


def coerce_list(value: Any) -> list[Any]:
    """A model-written field that should be a list, as a list.

    Model output is untrusted input, so ``json_data.get("x", [])`` is not
    enough: the default applies only to a missing key, and a reply of
    ``"x": null`` crashed the reader (docs/plans/audit-remediation-2-2026-10-20.md
    FLOW-4). ``None`` and ``""`` become ``[]``, a list or tuple is copied, and
    any other single value is wrapped.
    """
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def coerce_str(value: Any, default: str = "") -> str:
    """A model-written field that should be text: the text, or *default*."""
    return value.strip() if isinstance(value, str) else default


def coerce_text(value: Any) -> str:
    """A model-written passage as text, without losing any of it.

    For an answer, a draft or code, where an odd shape is still paid work: a
    list of lines is joined, and any other object is shown as JSON.
    """
    if value is None or value in ([], {}):
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(line, str) for line in value):
        return "\n".join(value)
    return json.dumps(value, ensure_ascii=False, default=str)


def coerce_str_list(value: Any) -> list[str]:
    """A model-written list of texts, without the entries that are not text."""
    return [text for item in coerce_list(value) if (text := coerce_str(item))]


def coerce_bool(value: Any, default: bool = False) -> bool:
    """A model-written flag. ``bool("false")`` is True, so words are read as words."""
    if isinstance(value, str):
        word = value.strip().lower()
        if word in ("true", "yes", "1"):
            return True
        return False if word in ("false", "no", "0") else default
    return bool(value) if isinstance(value, (bool, int, float)) else default


def coerce_records(value: Any, key: str) -> list[dict[str, Any]]:
    """A model-written list of objects, each with text under *key*.

    A bare string becomes ``{key: string}``, which is what a model means by
    ``"test_files": ["tests/test_app.py"]``. An object without text there keeps
    its other fields and gets "". Anything else holds nothing to read and is
    dropped, with a log line (hunt 2026-12-31 #9).
    """
    records: list[dict[str, Any]] = []
    dropped = 0
    for item in coerce_list(value):
        if isinstance(item, dict):
            records.append({**item, key: coerce_str(item.get(key))})
        elif text := coerce_str(item):
            records.append({key: text})
        else:
            dropped += 1
    if dropped:
        logger.warning("Dropped %d unreadable %r record(s) from a model reply", dropped, key)
    return records


_NO_FACTS = frozenset({"", "none", "n/a", "na", "null", "nothing", "nil", "-"})


def parse_missing_facts(value: Any) -> list[str]:
    """The facts a model lists as missing; "none" in words means an empty list."""
    facts = [str(f).strip() for f in coerce_list(value or None) if f]
    return [f for f in facts if f.rstrip(".").lower() not in _NO_FACTS]


def coerce_verdict(value: Any) -> str:
    """A model-written verdict such as ``"Accept"``, normalised to ``"ACCEPT"`` (FLOW-7)."""
    return str(value or "").strip().upper()


def extract_json_any(text: str) -> Any:
    """
    Core extraction engine. Handles markdown fences, prose, and malformed JSON.
    Returns dict, list, or None.
    """
    # CRITICAL: Limit input length to prevent regex DoS (ReDoS) attacks
    MAX_INPUT_LENGTH = 100000
    if len(text) > MAX_INPUT_LENGTH:
        # json.loads needs no such limit, and a cut reply loses its last records.
        try:
            return safe_json_loads(text, max_depth=100)
        except (json.JSONDecodeError, JSONDepthExceededError):
            text = text[:MAX_INPUT_LENGTH]

    text = _keep_latex(text)

    # Strict first. The citation, "Sources:" and artifact strippers below also
    # match inside JSON strings, so they ran on valid output and corrupted it:
    # {"selected": [2]} lost its [2], and a value containing "Sources:" cut off
    # the rest of the object (docs/plans/audit-remediation-2026-10-20.md DAT-1).
    # They now run only when the text does not parse as it stands. The syntax
    # repairs come before them too: they keep every string's content.
    raw = text.strip()
    text = _strip_reasoning_tags(raw)
    candidates = [text, _sanitize_json_escapes(_strip_trailing_commas(text))]
    # Stripping would cut {"note": "a </think> b"} at the tag, so a reply that
    # starts with its JSON is tried untouched first. Any other is tried so last:
    # JSON before a closing tag may be a draft inside the reasoning.
    candidates.insert(0 if raw.startswith(("{", "[", "```")) else 2, raw)
    for candidate in candidates:
        strict = _parse_strict(candidate)
        if strict is not None:
            return strict
    text = strip_perplexity_citations(text)
    text = strip_provider_artifacts(text)
    text = strip_prose_preamble(text)
    if not text:
        return None

    # Strip markdown fences
    if text.startswith("```json"):
        text = text[7:].lstrip()
    elif text.startswith("```"):
        text = text[3:].lstrip()
    if text.rstrip().endswith("```"):
        text = text.rstrip()[:-3].rstrip()

    for body in _fenced_bodies(text):
        try:
            return safe_json_loads(
                _sanitize_json_escapes(_strip_trailing_commas(body)), max_depth=100
            )
        except (json.JSONDecodeError, JSONDepthExceededError):
            pass

    # Try direct parse
    try:
        return safe_json_loads(_sanitize_json_escapes(_strip_trailing_commas(text)), max_depth=100)
    except (json.JSONDecodeError, JSONDepthExceededError):
        pass

    # Try to extract partial JSON with just core_analysis if full parse fails
    # This helps with graceful degradation
    partial_match = re.search(r'"core_analysis"\s*:\s*"((?:[^"\\]|\\.)*?)"(?:,\s*"|\s*})', text, re.DOTALL)
    if partial_match:
        core_analysis = partial_match.group(1)
        insights_match = re.search(r'"key_insights"\s*:\s*\[(.*?)\]', text, re.DOTALL)
        insights = []
        if insights_match:
            insights_str = insights_match.group(1)
            for m in re.finditer(r'"((?:[^"\\]|\\.)*)"', insights_str):
                insights.append(m.group(1))
        return {
            "core_analysis": core_analysis,
            "key_insights": insights[:5],
        }

    # Find outermost structural boundaries
    start_obj = text.find("{")
    start_arr = text.find("[")

    # Always prefer objects over arrays — objects carry semantic meaning (keys)
    # while arrays are often incidental or decorative in LLM responses.
    if start_obj != -1:
        obj = _extract_balanced_structure(text, start_obj, "{", "}")
        if obj is not None:
            try:
                return safe_json_loads(_sanitize_json_escapes(_strip_trailing_commas(obj)), max_depth=100)
            except (json.JSONDecodeError, JSONDepthExceededError):
                pass

    # Repair truncated JSON (token-limit cutoffs) BEFORE the array fallback.
    # Ordering is load-bearing: a response cut mid-object still contains whole
    # inner arrays, so trying arrays first returned that inner array and threw
    # away every named key of the outer object — the opposite of the
    # prefer-objects rule above. Repair is a no-op on already-balanced text.
    repaired = _repair_truncated_json(text)
    if repaired:
        try:
            return safe_json_loads(_sanitize_json_escapes(_strip_trailing_commas(repaired)), max_depth=100)
        except (json.JSONDecodeError, JSONDepthExceededError):
            pass

    # Fallback to array extraction only if no object found
    if start_arr != -1:
        arr = _extract_balanced_structure(text, start_arr, "[", "]")
        if arr is not None:
            try:
                return safe_json_loads(_sanitize_json_escapes(_strip_trailing_commas(arr)), max_depth=100)
            except (json.JSONDecodeError, JSONDepthExceededError):
                pass

    # Fallback for objects with unescaped quotes
    reconstructed = _extract_json_dict_fallback(text)
    if reconstructed:
        return reconstructed

    return None


_FENCE_LINE_RE = re.compile(r"^[ \t]*```", re.MULTILINE)


def _fenced_bodies(text: str) -> Iterator[str]:
    """The content of each closed code fence, without its ``json`` tag.

    Fences that open and close a line come first: a string inside the JSON may
    hold its own backticks. Splitting takes one pass; the lazy patterns this
    replaces took minutes on a fence followed by 100 KB of line breaks
    (hunt 2026-12-31 #10).
    """
    for parts in (_FENCE_LINE_RE.split(text), text.split("```")):
        for body in parts[1:-1:2]:
            yield body.removeprefix("json").strip()


def _parse_strict(text: str) -> Any:
    """Parse JSON in *text* without altering any of its content, or return None.

    Tries the text itself when it opens with a bracket, every fenced block, the
    text from its first bracket, and the balanced object starting at the first
    ``{``. The last covers trailing prose such as a "Sources:" list after the
    JSON. An empty ``{}`` or ``[]`` is returned only when nothing else parses.
    """
    candidates = [text] if text.startswith(("{", "[")) else []
    candidates += [body for body in _fenced_bodies(text) if body.startswith(("{", "["))]
    candidates.append(strip_prose_preamble(text))
    start_obj = text.find("{")
    if start_obj != -1:
        span = _extract_balanced_structure(text, start_obj, "{", "}")
        # An array that encloses the first object is the payload, not that object.
        start_arr = text.find("[")
        if 0 <= start_arr < start_obj:
            arr = _extract_balanced_structure(text, start_arr, "[", "]")
            if arr is not None and start_arr + len(arr) > start_obj:
                span = arr
        if span is not None:
            candidates.append(span)
    empty = None
    for candidate in candidates:
        try:
            parsed = safe_json_loads(candidate, max_depth=100)
        except (json.JSONDecodeError, JSONDepthExceededError):
            continue
        if parsed or not isinstance(parsed, (dict, list)):
            return parsed
        empty = parsed if empty is None else empty
    return empty


# LaTeX a model wrote without doubling the backslash. "\frac" and "\beta" are
# valid JSON for a form feed or a backspace and three or four letters, so no
# parse fails and the formula is lost. Models do not write those two control
# characters. A tab or line break is ordinary, so there only a closed list of
# commands counts. The first branch steps over an escaped backslash.
_LATEX_RE = re.compile(
    r"\\\\|\\(?=[bf][A-Za-z]|t(?:imes|heta|ext(?=\{)|frac)|r(?:ho|ight|angle)(?![a-z])"
    r"|n(?:eq|abla)(?![a-z]))"
)


def _keep_latex(text: str) -> str:
    """Double the backslash of a LaTeX command that JSON would read as an escape."""
    return _LATEX_RE.sub(r"\\\\", text)


def _sanitize_json_escapes(text: str) -> str:
    r"""Fix invalid escape sequences that LLMs emit inside JSON strings.

    Common invalid escapes:
      \\'  ->  '   (single quotes don't need escaping in JSON)
      \\0  ->  removed or \\u0000
      \\xNN -> \\u00NN (hex escapes are not valid in JSON)
      \\d, \\(  ->  the backslash itself is escaped (regexes, LaTeX)
      a real line break or tab  ->  its escape
    """
    # Fix \\' inside strings — JSON strings only need \" for quotes
    text = re.sub(r"(?<!\\)\\'", "'", text)
    # Fix \\0 (null byte escape — invalid in JSON)
    text = re.sub(r"(?<!\\)\\0", "", text)
    # Fix \\xNN hex escapes → \u00NN
    text = re.sub(r"(?<!\\)\\x([0-9a-fA-F]{2})", lambda m: f"\\u00{m.group(1).upper()}", text)
    # Any other backslash JSON does not know is a literal one
    text = _ESCAPE_RE.sub(lambda m: m.group(0) if m.group(1) else r"\\", text)
    # A raw control character is legal between tokens, not inside a string
    return _JSON_STRING_RE.sub(
        lambda m: _CONTROL_CHAR_RE.sub(lambda c: f"\\u{ord(c.group(0)):04x}", m.group(0)), text
    )


_TRAILING_COMMA_RE = re.compile(r',\s*([}\]])')
_JSON_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')
_ESCAPE_RE = re.compile(r'\\(["\\/bfnrt]|u[0-9a-fA-F]{4})?')
_CONTROL_CHAR_RE = re.compile(r"[\x01-\x1f]")  # not NUL, which PostgreSQL cannot store


def _strip_trailing_commas(text: str) -> str:
    """Remove trailing commas before closing braces/brackets — LLMs emit these often.

    Applied ONLY outside string literals. A comma inside a value — ``"items =
    [1, 2, ]"``, ``"pick A, B, or C, } closes it"`` — is the model's data, not
    JSON syntax, and rewriting it silently corrupted the answer.
    """
    out: list[str] = []
    pos = 0
    for m in _JSON_STRING_RE.finditer(text):
        out.append(_TRAILING_COMMA_RE.sub(r'\1', text[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_TRAILING_COMMA_RE.sub(r'\1', text[pos:]))
    return "".join(out)


def _extract_balanced_structure(text: str, start: int, open_char: str, close_char: str) -> str | None:
    """Extract a balanced structure (object or array) starting at index *start*."""
    depth, in_str, escape = 0, False, False
    for i, ch in enumerate(text[start:], start):
        if escape:
            escape = False
            continue
        if ch == "\\" and in_str:
            escape = True
            continue
        if ch == '"' and not escape:
            in_str = not in_str
            continue
        if not in_str:
            if ch == open_char:
                depth += 1
            elif ch == close_char:
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
    return None


_FALLBACK_SCAN_CHARS = 1_000_000


def _extract_json_dict_fallback(text: str) -> dict[str, Any] | None:
    """
    Tolerant fallback that extracts key-value pairs from malformed JSON
    objects (e.g., with unescaped quotes inside values).
    Returns a dict if anything was extracted, else None.
    """
    result: dict[str, Any] = {}
    # A value with no end is read to the end of the text, once for every key.
    # So one call reads a bounded number of characters, then returns what it
    # has (hunt 2026-12-31 #10). Replies of ordinary size never reach this.
    budget = max(4 * len(text), _FALLBACK_SCAN_CHARS)
    # Find all quoted keys followed by a colon
    for key_match in re.finditer(r'"([^"]+)"\s*:\s*', text):
        if budget < 0:
            logger.warning("Malformed JSON reply: stopped after %d fields", len(result))
            break
        key = key_match.group(1)
        start = key_match.end()
        if start >= len(text):
            continue

        if text[start] == '"':
            # String value — scan for closing quote that is followed by , or }
            val, end = _extract_json_string_value(text, start)
            budget -= (end if val is not None else len(text)) - start
            if val is not None:
                result[key] = val
        elif text[start] == '[':
            # Array value — balance brackets
            arr, end = _extract_json_array_value(text, start)
            budget -= end - start
            if arr is not None:
                result[key] = arr
        elif text[start] == '{':
            # Nested object — too complex for fallback, skip
            continue
        else:
            # Bare value (number, bool, null) — read until delimiter
            end = start
            while end < len(text) and text[end] not in ',}':
                end += 1
            budget -= end - start
            bare = text[start:end].strip()
            if bare == "true":
                result[key] = True
            elif bare == "false":
                result[key] = False
            elif bare == "null":
                result[key] = None
            else:
                try:
                    result[key] = int(bare)
                except ValueError:
                    try:
                        num = float(bare)
                    except ValueError:
                        result[key] = bare
                    else:
                        # float() accepts "NaN"/"Infinity"; JSON does not, and
                        # this fallback reconstructs dicts without json, so the
                        # parse_constant guard in safe_json_loads never sees it.
                        # Keep the raw token rather than a non-finite float.
                        result[key] = bare if not math.isfinite(num) else num
    return result if result else None


def _extract_json_string_value(text: str, start: int) -> tuple[str | None, int]:
    """
    Extract a JSON string value starting at *start* (which must be a quote).
    Tolerates unescaped quotes inside the value by only accepting a closing
    quote when it is followed by a structural delimiter (, } or ]).

    Returns (value, end_index) where end_index is the position AFTER the
    closing quote.  Returns (None, start) if no valid closing quote is found.
    """
    if start >= len(text) or text[start] != '"':
        return None, start
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_str:
            escape = True
            continue
        if ch == '"' and not escape:
            in_str = not in_str
            if not in_str:
                # Potential closing quote — check what follows
                j = i + 1
                while j < len(text) and text[j].isspace():
                    j += 1
                if j < len(text) and text[j] in ",}]":
                    return text[start + 1:i].replace('\\"', '"'), j
    return None, start


def _extract_json_array_value(text: str, start: int) -> tuple[list[Any] | None, int]:
    """
    Extract a JSON array starting at *start* (which must be '[').
    Tolerates unescaped quotes inside string items.

    Returns (items, end_index), or (None, len(text)) when the array never closes.
    """
    if start >= len(text) or text[start] != '[':
        return None, start
    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_str:
            escape = True
            continue
        if ch == '"' and not escape:
            in_str = not in_str
            continue
        if not in_str:
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    arr_text = text[start:i + 1]
                    return _parse_json_array_items(arr_text), i + 1
    return None, len(text)


def _parse_json_array_items(arr_text: str) -> list[Any]:
    """Parse items from a JSON array string (assumes well-formed brackets)."""
    items: list[str] = []
    i = 1  # skip [
    while i < len(arr_text) - 1:
        while i < len(arr_text) and arr_text[i].isspace():
            i += 1
        if i >= len(arr_text):
            break
        if arr_text[i] == '"':
            item, end = _extract_json_string_value(arr_text, i)
            if item is not None:
                items.append(item)
                i = end
            else:
                break
        else:
            # Skip non-string items
            i += 1
        while i < len(arr_text) and arr_text[i].isspace():
            i += 1
        if i < len(arr_text) and arr_text[i] == ",":
            i += 1
    return [it for it in items if it]


def _repair_truncated_json(text: str) -> str | None:
    """
    Close unclosed strings/arrays/objects caused by token-limit truncation.
    Returns repaired string, or None if structure is unrecoverable.
    """
    stack: list[str] = []
    in_str, escape = False, False

    for ch in text:
        if escape:
            escape = False
            continue
        if ch == "\\" and in_str:
            escape = True
            continue
        if ch == '"':
            if in_str:
                in_str = False
            else:
                in_str = True
            continue
        if not in_str:
            if ch in "{[":
                stack.append("}" if ch == "{" else "]")
            elif ch in "}]" and stack and stack[-1] == ch:
                stack.pop()

    if not stack and not in_str:
        return None  # already balanced — not a truncation issue

    suffix = ""
    if in_str:
        # AGGRESSIVE REPAIR: If truncated mid-string, truncate back to the last
        # structural boundary that lies OUTSIDE of a string. We scan backwards
        # while tracking string state so commas/brackets inside strings don't
        # trick us into cutting the string in half.
        last_boundary = _last_structural_boundary(text)
        if last_boundary != -1:
            # If the boundary was an opening bracket or brace, keep it so we
            # can close it as empty.
            if text[last_boundary] in "[{":
                text = text[:last_boundary + 1]
            else:
                text = text[:last_boundary]
            # Re-calculate stack for the modified text
            stack = []
            for ch in _JSON_STRING_RE.sub('""', text):
                if ch in "{[":
                    stack.append("}" if ch == "{" else "]")
                elif ch in "}]" and stack:
                    stack.pop()
        else:
            suffix += '"'  # fallback: just close it

    # Trim trailing incomplete items
    tail = text.rstrip()
    tail = re.sub(r',\s*$', "", tail)  # drop trailing comma
    # Drop incomplete key-value pairs (handles both after-comma and first-in-object cases)
    tail = re.sub(r'([,{])\s*"[^"]*"\s*:\s*$', r'\1', tail)

    closing = "".join(reversed(stack))
    suffix = suffix + closing
    return tail + suffix


def _last_structural_boundary(text: str) -> int:
    """
    Scan backwards through *text* and return the index of the last comma,
    opening brace, or opening bracket that is OUTSIDE of a JSON string.
    Returns -1 if no such boundary exists.
    """
    in_str, escape = False, False
    # We need to scan forwards to know string state at each position,
    # then look backwards for the last boundary outside a string.
    # Simpler: scan forwards, recording the last valid boundary position.
    last_boundary = -1
    for i, ch in enumerate(text):
        if escape:
            escape = False
            continue
        if ch == "\\" and in_str:
            escape = True
            continue
        if ch == '"' and not escape:
            in_str = not in_str
            continue
        if not in_str and ch in ",[{":
            last_boundary = i
    return last_boundary


def extract_solution_prose(text: str) -> str | None:
    """
    Extract [SOLUTION]...[/SOLUTION] prose block from synthesis response.
    
    Returns:
        - The stripped prose content if found and non-empty
        - None if marker is absent OR if content is empty/whitespace-only
          (old JSON format or malformed response)
    """
    _, opening, rest = text.partition("[SOLUTION]")
    prose, closing, _ = rest.partition("[/SOLUTION]")
    if not (opening and closing):
        return None

    # CRITICAL FIX: Return None for empty/whitespace-only content
    # This allows callers to distinguish between "no solution" and "empty solution"
    content = prose.strip()
    return content if content else None


def strip_json_fences(text: str, reply_keys: Collection[str]) -> str:
    """Remove the fenced JSON object that carries the reply's own data.

    A block is the reply's data when it is an object that names one of
    ``reply_keys``, well formed or not. Every other code block is part of the
    answer and stays: this used to delete all code, inline too, from a reply
    that came as plain text (hunt 2026-12-31 #5).
    """
    def _keep(m: re.Match[str]) -> str:
        body = m.group(1).strip()
        is_data = body.startswith("{") and any(f'"{key}"' in body for key in reply_keys)
        return "" if is_data else m.group(0)

    return re.sub(r"```(?:json)?\s*(.*?)```", _keep, text, flags=re.DOTALL).strip()


@overload
def safe_float(
    value: Any, default: None, min_val: float = ..., max_val: float = ...
) -> float | None: ...
@overload
def safe_float(
    value: Any, default: float = ..., min_val: float = ..., max_val: float = ...
) -> float: ...
def safe_float(
    value: Any, default: float | None = 0.0, min_val: float = 0.0, max_val: float = 10.0
) -> float | None:
    """Safely coerce a value to float within bounds.

    Non-finite input returns *default*, not a bound. Every comparison against
    NaN is False, so clamping it would return max_val -- a malformed score
    reading as a perfect one. Checked before the clamp, not after.
    """
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(min_val, min(max_val, num))


def safe_list(value: Any) -> list[str]:
    """
    Safely coerce to list of strings.
    
    Handles:
    - list: Convert each item to string
    - str: Wrap in single-item list
    - dict: Extract values and convert to strings (preserves data)
    - None/other: Return empty list
    
    Note: Does not handle circular references in dict values.
    """
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        # CRITICAL FIX: Extract dict values instead of silently returning empty list
        # This preserves data when LLM returns dict instead of list
        try:
            return [str(v) for v in value.values()]
        except (Exception, RecursionError):
            # Handle edge cases like circular references or unconvertible values
            return []
    return []


def _parse_critique_scores(raw_scores: list[dict]) -> list[CritiqueScore]:
    """Safely build CritiqueScore objects from raw LLM output.

    CritiqueScore has six required fields with no defaults.  LLMs occasionally
    omit one; passing the dict directly via **s raises TypeError and empties
    state.scores for the entire run.  Additionally, `perspective` arrives as a
    plain string and must be coerced to the PerspectiveType enum.
    """
    # Defensive normalisation: if the LLM returned a keyed dict instead of a list,
    # coerce to list of values.  If the input is not iterable at all, return empty
    # so callers don't crash with "string indices must be integers" etc.
    if isinstance(raw_scores, dict):
        raw_scores = list(raw_scores.values())
    if not isinstance(raw_scores, list):
        import logging
        logging.getLogger(__name__).warning(
            "CritiqueScore input is not a list (%s) — skipping",
            type(raw_scores).__name__,
        )
        return []
    out: list[CritiqueScore] = []
    for s in raw_scores:
        try:
            out.append(CritiqueScore(
                perspective=PerspectiveRegistry.coerce(s["perspective"]),
                logical_consistency=safe_float(s.get("logical_consistency")),
                evidence_support=safe_float(s.get("evidence_support")),
                failure_resilience=safe_float(s.get("failure_resilience")),
                feasibility=safe_float(s.get("feasibility")),
                bias_flags=s.get("bias_flags") or [],
                steel_man=s.get("steel_man") or "",
                confidence_vs_accuracy_penalty=safe_float(s.get("confidence_vs_accuracy_penalty")),
            ))
        except (KeyError, ValueError, TypeError) as exc:
            import logging
            logging.getLogger(__name__).warning("Skipping malformed CritiqueScore entry: %s", exc)
    return out


_VALID_SEVERITIES = {"HIGH", "MED", "LOW"}


def _parse_review_hypotheses(raw_hypotheses: Any) -> list[ReviewHypothesis]:
    """Safely build ReviewHypothesis objects from VS-critique LLM output.

    Defensive in the same spirit as `_parse_critique_scores`: coerce a keyed
    dict to a list, tolerate missing fields via `.get()`, clamp probability to
    [0, 1], normalise severity, and skip malformed entries rather than emptying
    the whole list. Hypotheses are returned sorted by descending probability so
    downstream consumers (display, Phase-4 seeding) can take the top-N directly.
    """
    if isinstance(raw_hypotheses, dict):
        raw_hypotheses = list(raw_hypotheses.values())
    if not isinstance(raw_hypotheses, list):
        if raw_hypotheses:
            logger.warning(
                "ReviewHypothesis input is not a list (%s) — skipping",
                type(raw_hypotheses).__name__,
            )
        return []
    out: list[ReviewHypothesis] = []
    for h in raw_hypotheses:
        if not isinstance(h, dict):
            continue
        try:
            prob = float(h.get("probability") or 0.0)
            prob = max(0.0, min(1.0, prob))
            severity = str(h.get("severity") or "LOW").strip().upper()
            if severity not in _VALID_SEVERITIES:
                severity = "LOW"
            claim = str(h.get("claim") or "").strip()
            if not claim:
                continue  # a hypothesis with no claim carries no signal
            out.append(ReviewHypothesis(
                claim=claim,
                probability=prob,
                severity=severity,
                evidence_for=str(h.get("evidence_for") or ""),
                evidence_against=str(h.get("evidence_against") or ""),
                verification=str(h.get("verification") or ""),
                cost_if_wrong=str(h.get("cost_if_wrong") or ""),
            ))
        except (ValueError, TypeError) as exc:
            logger.warning("Skipping malformed ReviewHypothesis entry: %s", exc)
    out.sort(key=lambda x: x.probability, reverse=True)
    return out


_VALID_PREMISE_ORIGINS = {"user_stated", "user_implied", "analyst"}
_USER_PREMISE_ORIGINS = {"user_stated", "user_implied"}


def _parse_premises(raw_assumptions: Any) -> list[Assumption]:
    """Safely build the typed premise-audit projection from Phase-1 ``assumptions``.

    Same defensive contract as ``_parse_review_hypotheses``: coerce a keyed dict
    to a list, tolerate missing fields via ``.get()``, skip malformed entries
    rather than emptying the list. The existing raw-dict consumers of
    ``state.decomposition["assumptions"]`` are untouched by this — this produces
    a typed projection alongside, not a replacement.

    Enforces docs/plans/sycophancy-mitigation.md W2's load-bearing rule in code,
    not just in the prompt: a user-origin premise cannot stay VERIFIED on the
    user's word alone. A model that ignores the prompt instruction still gets
    downgraded here, which is the point — trust the parser, not the prompt.
    """
    from reasoner.core.sycophancy_constants import PREMISE_MAX_CLAIMS
    from reasoner.domain.models import ClaimLabel

    if isinstance(raw_assumptions, dict):
        raw_assumptions = list(raw_assumptions.values())
    if not isinstance(raw_assumptions, list):
        return []

    out: list[Assumption] = []
    for a in raw_assumptions:
        if not isinstance(a, dict):
            continue
        text = str(a.get("text") or "").strip()
        if not text:
            continue  # a premise with no text carries no signal

        origin = str(a.get("origin") or "analyst").strip().lower()
        if origin not in _VALID_PREMISE_ORIGINS:
            origin = "analyst"

        try:
            label = ClaimLabel(str(a.get("label") or ClaimLabel.UNKNOWN.value).strip().upper())
        except ValueError:
            label = ClaimLabel.UNKNOWN

        source_hint = str(a.get("source_hint") or "").strip()
        if origin in _USER_PREMISE_ORIGINS and label == ClaimLabel.VERIFIED and not source_hint:
            # The user asserting it is not a source — the single most important
            # rule in W2 (docs/plans/sycophancy-mitigation.md §2a).
            label = ClaimLabel.HYPOTHESIS

        resolvable_by = str(a.get("resolvable_by") or "").strip().lower()
        if origin in _USER_PREMISE_ORIGINS and not resolvable_by:
            resolvable_by = "other_party"

        out.append(Assumption(
            text=text,
            label=label,
            rationale=str(a.get("rationale") or ""),
            source_hint=source_hint,
            origin=origin,
            load_bearing=coerce_bool(a.get("load_bearing")),
            falsifier=str(a.get("falsifier") or ""),
            resolvable_by=resolvable_by,
        ))

    out.sort(key=lambda p: not p.load_bearing)  # load-bearing first; stable sort
    return out[:PREMISE_MAX_CLAIMS]


def parse_evidence_bundle(data: dict[str, Any]) -> EvidenceBundle:
    """Tolerantly parse an EvidenceBundle from raw {label, checks_run, ...} dict.

    Returns an all-default bundle on any parse failure (``--resume`` safe).
    """
    from reasoner.domain.core_types import EvidenceBundle

    try:
        label = str(data.get("label", "UNKNOWN")).upper()
        facts = parse_missing_facts(data.get("missing_facts"))
        if facts and label == "VERIFIED":
            # A source can prove a rule, not that the user's unstated case meets it.
            label = "HYPOTHESIS"
        return EvidenceBundle(
            label=label,
            checks_run=list(data.get("checks_run") or []),
            evidence_refs=list(data.get("evidence_refs") or []),
            untested="; ".join([str(data.get("untested") or ""), *facts]).removeprefix("; "),
            residual_risk=str(data.get("residual_risk") or ""),
            # Only our own code may stamp "sensor"; a model claiming it proves nothing.
            source="search" if data.get("source") == "search" else "model",
        )
    except (ValueError, TypeError) as exc:
        logger.warning("Skipping malformed EvidenceBundle entry: %s", exc)
        return EvidenceBundle()


def parse_evidence_bundles(
    raw: list[dict[str, Any]] | dict[str, Any] | None,
) -> dict[str, EvidenceBundle]:
    """Parse a dict of {claim_text: bundle_dict} from synthesis LLM output.

    Accepts list[dict] (coerces to dict by index), dict, or None.
    Returns a dict keyed by claim text.
    """

    result: dict[str, EvidenceBundle] = {}

    if isinstance(raw, list):
        # List of {claim, label, checks_run, ...} — index by claim
        for item in raw:
            if not isinstance(item, dict):
                continue
            claim = str(item.get("claim") or "").strip()
            if not claim:
                continue
            result[claim] = parse_evidence_bundle(item)
    elif isinstance(raw, dict):
        # {claim_text: bundle_dict}
        for claim, bundle_data in raw.items():
            if not isinstance(bundle_data, dict):
                continue
            result[str(claim)] = parse_evidence_bundle(bundle_data)
    return result
