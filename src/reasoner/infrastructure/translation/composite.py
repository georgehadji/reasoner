"""CompositeTranslator: DeepL → LLM → identity fallback chain."""

from __future__ import annotations

import logging
from typing import Any

from reasoner.core.ports.translation_port import TranslationResult

logger = logging.getLogger(__name__)

# Only the DeepL client is process-wide. The LLM fallback is built per call from
# the run's router: a cached one kept the first run's router, so every later run
# translated with that run's models and western policy (audit 8, WS3-4).
_UNSET = object()
_deepl: Any = _UNSET


class CompositeTranslator:
    """Try DeepL first; fall back to LLM; fall back to identity with a warning."""

    def __init__(self, deepl: Any, llm: Any) -> None:
        self._deepl = deepl
        self._llm = llm

    async def translate(
        self,
        text: str,
        target_lang: str,
        source_lang: str | None = None,
    ) -> TranslationResult:
        reasons: list[str] = []

        if self._deepl is not None:
            try:
                raw = await self._deepl.translate(text, target_lang=target_lang, source_lang=source_lang)
                return TranslationResult(
                    text=raw.get("text", text),
                    detected_source_language=raw.get("detected_source_language", source_lang or "unknown"),
                )
            except Exception as exc:
                logger.warning("DeepL translation failed, trying LLM fallback: %s", exc)
                reasons.append(f"deepl: {exc}")
        else:
            reasons.append("deepl: not configured")

        if self._llm is not None:
            try:
                return await self._llm.translate(text, target_lang=target_lang, source_lang=source_lang)
            except Exception as exc:
                logger.warning("LLM translation failed, using identity fallback: %s", exc)
                reasons.append(f"llm: {exc}")
        else:
            reasons.append("llm: not configured")

        logger.warning("All translators failed; returning original text (pivot degraded to identity)")
        return TranslationResult(
            text=text,
            detected_source_language=source_lang or "unknown",
            degraded=True,
            degraded_reason="; ".join(reasons),
        )


def get_composite_translator(router: Any | None = None) -> CompositeTranslator:
    """A translator for one run: the shared DeepL client, then *router*'s LLM."""
    global _deepl
    if _deepl is _UNSET:
        from reasoner.infrastructure.translation.deepl_client import DeepLClient

        try:
            client = DeepLClient()
            _deepl = client if client.api_key else None
        except Exception as exc:
            logger.warning("DeepL client unavailable, LLM fallback only: %s", exc)
            _deepl = None

    from reasoner.infrastructure.translation.llm_translator import LLMTranslator

    return CompositeTranslator(
        deepl=_deepl, llm=LLMTranslator(router) if router is not None else None
    )


def reset_composite_translator() -> None:
    """Forget the DeepL client, so the next call reads its key again (tests)."""
    global _deepl
    _deepl = _UNSET
