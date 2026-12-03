"""Parse image-model responses into a data URL.

Moved out of ``image_generation.py`` (audit 8 WS12-14): finds base64 data,
data URLs and remote image URLs in the many response shapes image models
return, and downloads a remote image when that is all the model gave.
"""

from __future__ import annotations

import base64
import logging
import re
from typing import Any

import httpx

from reasoner.core.constants import (
    IMAGE_GEN_MAX_DOWNLOAD_BYTES,
    IMAGE_GEN_REMOTE_TIMEOUT_SECONDS,
)

logger = logging.getLogger(__name__)


def _looks_like_base64_image(value: str) -> bool:
    """Heuristic check for raw image base64 payloads."""
    cleaned = value.strip().strip('"').strip("'").strip("`").strip()
    if len(cleaned) < 500:
        return False
    if not re.fullmatch(r"[A-Za-z0-9+/=\s]+", cleaned):
        return False
    compact = re.sub(r"\s+", "", cleaned)
    try:
        decoded = base64.b64decode(compact, validate=True)
    except ValueError:
        # binascii.Error subclasses ValueError. Here the exception IS the
        # answer -- this function exists to decide whether the text is base64
        # -- so nothing is being hidden. Narrowed only so a real bug in the
        # lines above cannot arrive as "not an image".
        return False
    # Common image signatures: PNG, JPEG, GIF, WEBP
    return decoded.startswith(
        (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"RIFF")
    )


def _guess_image_mime(decoded: bytes) -> str:
    """Infer the MIME type from image bytes."""
    if decoded.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if decoded.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if decoded.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if decoded.startswith(b"RIFF") and decoded[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _normalize_image_data(value: str) -> str | None:
    """Normalize data URLs or raw base64 into a displayable data URL."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.startswith("data:image/"):
        return cleaned
    if _looks_like_base64_image(cleaned):
        compact = re.sub(r"\s+", "", cleaned)
        decoded = base64.b64decode(compact, validate=True)
        return f"data:{_guess_image_mime(decoded)};base64,{compact}"
    return None


def _normalize_explicit_base64_image(value: str) -> str | None:
    """Normalize base64 image payloads from explicit image fields such as b64_json."""
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"\s+", "", value.strip())
    if not cleaned:
        return None
    try:
        decoded = base64.b64decode(cleaned, validate=True)
    except ValueError:
        # As above: deciding whether this is base64 is the whole job.
        return None
    if not decoded.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"RIFF")):
        return None
    return f"data:{_guess_image_mime(decoded)};base64,{cleaned}"


def _extract_remote_urls_from_text(text: str) -> list[str]:
    """Extract remote URLs from freeform text, including markdown links."""
    if not text:
        return []
    matches = re.findall(r"https?://[^\s)>\]\"']+", text)
    return list(dict.fromkeys(match.rstrip(".,;") for match in matches))


def _looks_like_remote_image_url(value: str, *, allow_unhinted: bool = False) -> bool:
    """Best-effort check for a remote image URL."""
    if not isinstance(value, str):
        return False
    lowered = value.strip().lower()
    if not lowered.startswith(("http://", "https://")):
        return False
    if allow_unhinted:
        return True
    return any(
        token in lowered
        for token in (".png", ".jpg", ".jpeg", ".gif", ".webp", "/image", "image=", "format=png", "format=jpeg", "format=jpg", "format=webp")
    )


def _image_bytes_to_data_url(content: bytes, content_type: str | None = None) -> str:
    """Convert image bytes into a data URL."""
    mime_type = content_type or _guess_image_mime(content)
    encoded = base64.b64encode(content).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


async def _download_image_url(url: str, *, allow_unhinted: bool = False) -> str | None:
    """Fetch a remote image URL and convert it to a data URL."""
    if not _looks_like_remote_image_url(url, allow_unhinted=allow_unhinted):
        return None

    from reasoner.infrastructure.safe_fetch import safe_get

    try:
        # safe_get follows redirects itself, re-checking each hop.
        async with httpx.AsyncClient(timeout=IMAGE_GEN_REMOTE_TIMEOUT_SECONDS) as client:
            response, content = await safe_get(
                client, url, max_bytes=IMAGE_GEN_MAX_DOWNLOAD_BYTES
            )
    except Exception as exc:
        logger.warning("Failed to download generated image URL %s: %s", url, exc)
        return None

    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if not content:
        return None
    if content_type and not content_type.startswith("image/") and not content.startswith(
        (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"RIFF")
    ):
        return None

    normalized_type = content_type if content_type.startswith("image/") else None
    return _image_bytes_to_data_url(content, normalized_type)


def _extract_base64_from_text(text: str) -> str | None:
    """Extract base64 image data from text, handling markdown and code blocks."""
    if not text:
        return None

    # Try to find data:image URL first (most reliable)
    m = re.search(r"data:image/[^;]+;base64,[A-Za-z0-9+/=]{100,}", text)
    if m:
        return m.group(0)

    # Preprocess text to remove common delimiters
    # Remove markdown code blocks: ```language\ncontent\n```
    text = re.sub(r"```[a-z]*\n", "\n", text)
    text = re.sub(r"\n```", "\n", text)
    # Remove inline code backticks, keep content
    text = re.sub(r"`([^`]+)`", r"\1", text)
    # Remove other common wrappers: [], (), {}, <>
    text = re.sub(r"[\[\](){}<>]", " ", text)
    # Remove quotes
    text = re.sub(r"['\"]", "", text)

    # Find all potential base64 sequences
    # Base64 alphabet: A-Z, a-z, 0-9, +, /, =, and whitespace
    pattern = r"[A-Za-z0-9+/=\s]{500,}"
    matches = re.findall(pattern, text)
    if matches:
        # Return the longest match (most likely to be image data)
        longest = max(matches, key=len)
        # Normalize it
        normalized = _normalize_image_data(longest)
        if normalized:
            return normalized

    # Last resort: look for any base64 string > 100 chars (might be incomplete)
    pattern2 = r"[A-Za-z0-9+/=\s]{100,}"
    matches = re.findall(pattern2, text)
    if matches:
        longest = max(matches, key=len)
        normalized = _normalize_image_data(longest)
        if normalized and _looks_like_base64_image(longest):
            return normalized

    return None


def _extract_text_from_content_parts(content: Any) -> str:
    """Best-effort extraction of text from string or structured content parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(text, dict):
                    nested = text.get("value")
                    if isinstance(nested, str):
                        parts.append(nested)
            else:
                text = getattr(item, "text", None)
                if isinstance(text, str):
                    parts.append(text)
                elif text is not None:
                    nested = getattr(text, "value", None)
                    if isinstance(nested, str):
                        parts.append(nested)
        return "\n".join(part for part in parts if part)
    return ""


def _collect_image_candidates(node: Any) -> tuple[list[str], list[str]]:
    """Recursively search a response/message payload for inline image data or remote URLs."""
    inline_candidates: list[str] = []
    remote_candidates: list[str] = []
    seen: set[int] = set()

    def visit(value: Any) -> None:
        obj_id = id(value)
        if obj_id in seen:
            return
        seen.add(obj_id)

        if value is None:
            return
        if isinstance(value, str):
            normalized = _normalize_image_data(value)
            if normalized:
                inline_candidates.append(normalized)
                return
            match = re.search(r"data:image/[^;]+;base64,[A-Za-z0-9+/=]{100,}", value)
            if match:
                inline_candidates.append(match.group(0))
                return
            if _looks_like_remote_image_url(value):
                remote_candidates.append(value.strip())
            for url in _extract_remote_urls_from_text(value):
                remote_candidates.append(url)
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"b64_json", "base64"} and isinstance(item, str):
                    normalized = _normalize_explicit_base64_image(item)
                    if normalized:
                        inline_candidates.append(normalized)
                        continue
                if key in {"url", "image_url", "source"} and isinstance(item, str) and _looks_like_remote_image_url(item, allow_unhinted=True):
                    remote_candidates.append(item.strip())
                    continue
                visit(item)
            return
        if isinstance(value, (list, tuple, set)):
            for item in value:
                visit(item)
            return
        object_dict = getattr(value, "__dict__", None)
        if isinstance(object_dict, dict):
            for attr in ("url", "image_url", "data", "b64_json", "base64", "content", "image", "source", "images"):
                if attr in object_dict:
                    visit(object_dict[attr])

    visit(node)
    # Preserve order while deduplicating.
    return list(dict.fromkeys(inline_candidates)), list(dict.fromkeys(remote_candidates))


async def _resolve_first_image_candidate(node: Any) -> str | None:
    """Return the first usable image candidate from a response payload."""
    inline_candidates, remote_candidates = _collect_image_candidates(node)
    if inline_candidates:
        return inline_candidates[0]

    for candidate in remote_candidates:
        downloaded = await _download_image_url(candidate, allow_unhinted=True)
        if downloaded:
            return downloaded

    return None
