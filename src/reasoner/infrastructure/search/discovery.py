"""
DiscoveryClient — multi-backend search client factory.

Extracted from core/search.py. Provides the `get_search_client` and
`get_search_client_for_method` factories used by research, article,
and search flow phases.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Protocol

logger = logging.getLogger(__name__)

from reasoner.core.constants import (
    DEFAULT_MAX_DECOMPOSED_QUERIES,
    DEFAULT_SEARCH_RESULTS,
    MODEL_GROK_43,
    MODEL_QWEN35_9B,
    MODEL_QWEN35_FLASH,
    TRUNCATION,
)
from reasoner.core.exceptions import ProviderUnavailableError
from reasoner.core.ports.search_port import SourceType
from reasoner.core.settings import settings
from reasoner.core.temperatures import NON_PHASE_TEMPERATURES

# ── Lazy build_provider accessor (avoids circular import at module load) ──
_build_provider = None


def _get_build_provider():
    global _build_provider
    if _build_provider is None:
        from reasoner.llm import build_provider
        _build_provider = build_provider
    return _build_provider


# Stop words + keyword regex for English keyword extraction from mixed-language text
_STOP_WORDS = frozenset([
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "must", "shall", "can", "need", "dare",
    "ought", "used", "to", "of", "in", "for", "on", "with", "at", "by",
    "from", "as", "into", "through", "during", "before", "after", "above",
    "below", "between", "under", "again", "further", "then", "once", "here",
    "there", "when", "where", "why", "how", "all", "each", "few", "more",
    "most", "other", "some", "such", "no", "nor", "not", "only", "own",
    "same", "so", "than", "too", "very", "just", "and", "but", "if", "or",
    "because", "until", "while", "what", "which", "who", "whom", "this",
    "that", "these", "those", "i", "me", "my", "myself", "we", "our",
    "you", "your", "he", "him", "his", "she", "her", "it", "its", "they",
    "them", "their", "s", "t", "don", "doesn", "didn", "wasn", "weren",
    "won", "wouldn", "couldn", "shouldn", "isn", "aren", "hasn", "haven",
    "hadn", "ain", "ma", "mightn", "mustn", "needn", "shan", "shouldn",
])

_KEYWORD_RE = re.compile(r"[a-zA-Z][a-zA-Z\-]{2,}", re.IGNORECASE)


# ─────────────────────────────────────────────
#  Perplexity Search Client (Strategy Pattern)
# ─────────────────────────────────────────────

class PerplexitySearchClient:
    """Search client using Perplexity Sonar via OpenRouter.

    Returns synthesized results with citations.
    Raises ProviderUnavailableError when the call fails (see SearchServicePort).
    """

    def __init__(self, model_id: str = "sonar") -> None:
        build_provider = _get_build_provider()
        self.provider = build_provider(model_id)
        self._used_urls: set[str] = set()

    async def search(
        self,
        query: str,
        num_results: int = DEFAULT_SEARCH_RESULTS,
        categories: list[str] | None = None,
        source_type: SourceType | None = None,
        domain: str | None = None,
    ) -> list[dict[str, Any]]:
        try:
            kwargs: dict[str, Any] = {
                "model": self.provider.model,
                "messages": [{"role": "user", "content": query}],
                "max_tokens": 2048,
            }
            if getattr(self.provider, "extra_body", None):
                kwargs["extra_body"] = self.provider.extra_body

            response = await self.provider.client.chat.completions.create(**kwargs)
            message = response.choices[0].message
            content = message.content or ""
            # Perplexity lists its links in `citations`, OpenRouter in the message's annotations.
            found = [(url, "") for url in getattr(response, "citations", None) or []]
            found += [
                (a.url_citation.url, a.url_citation.title)
                for a in getattr(message, "annotations", None) or []
            ]
            titles: dict[str, str] = {}
            for url, title in found:
                if isinstance(url, str) and re.fullmatch(r"https?://\S+", url, re.I):
                    titles[url] = titles.get(url) or title
            citations = list(titles)
            # The text's [n] markers count the links as sent, so number them before any is dropped.
            sent = getattr(response, "citations", None) or [url for url, _ in found]
            # shortcut: 10 links to save prompt space, raise it if answers use higher markers.
            markers = {
                f"[{n}]": u for n, u in enumerate(sent[:10], 1)
                if isinstance(u, str) and u in titles
            }

            # Flows drop a result whose address they have seen, and one page can lead two
            # searches, so take the first link this client has not used yet.
            url = next((u for u in citations if u not in self._used_urls), None)
            if url is None:
                # No new link: a synthetic URL keeps the result from being dropped downstream.
                url = f"perplexity://synthetic/{query[:40].replace(' ', '_')}"
            self._used_urls.add(url)
            # An answer built on several pages must not carry the title of one of them.
            page_title = titles.get(url) if len(citations) == 1 else ""
            return [{
                "title": page_title or f"Perplexity result for: {query[:50]}",
                "url": url,
                "content": content,
                "snippet": content[:TRUNCATION.SNIPPET],
                "source": "perplexity",
                "source_type": "synthetic",
                "citations": citations,
                **({"links_by_marker": markers} if len(citations) > 1 else {}),
                "freshness_score": 1.0,
            }]
        except Exception as e:
            logger.error("Perplexity search via OpenRouter failed: %s", e)
            raise ProviderUnavailableError("Search backend unavailable") from e

    async def close(self):
        pass


class SearchClient(Protocol):
    """Protocol for search clients (Strategy Pattern)."""

    async def search(
        self,
        query: str,
        num_results: int = DEFAULT_SEARCH_RESULTS,
        categories: list[str] | None = None,
        source_type: SourceType | None = None,
        domain: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def close(self): ...





# ─────────────────────────────────────────────
#  Query Decomposition
# ─────────────────────────────────────────────

_DECOMPOSITION_MODELS = [MODEL_QWEN35_9B, MODEL_QWEN35_FLASH, MODEL_GROK_43]

_DECOMPOSITION_CACHE: dict[str, tuple[list[str], float]] = {}
_DECOMPOSITION_TTL_SECONDS = 300.0
_MAX_DECOMPOSITION_CACHE_SIZE = 512


def _prune_decomposition_cache() -> None:
    excess = len(_DECOMPOSITION_CACHE) - _MAX_DECOMPOSITION_CACHE_SIZE
    if excess > 0:
        sorted_items = sorted(_DECOMPOSITION_CACHE.items(), key=lambda item: item[1][1])
        for key, _ in sorted_items[:excess]:
            del _DECOMPOSITION_CACHE[key]


def _extract_search_keywords(text: str, max_keywords: int = 8) -> str:
    """
    Extract English keywords from mixed-language prompts using regex.
    Returns a space-separated keyword string suitable for search.
    """
    words = _KEYWORD_RE.findall(text)
    cleaned = []
    for w in words:
        w = w.lower().strip("-")
        if len(w) > 2 and w not in _STOP_WORDS:
            cleaned.append(w)
    seen: set[str] = set()
    unique = [w for w in cleaned if not (w in seen or seen.add(w))]
    return " ".join(unique[:max_keywords])


async def _decompose_query(query: str, model_id: str | None = None) -> list[str]:
    """Use a lightweight LLM to break a query into 2-3 focused sub-queries."""
    from reasoner.core.parsing import extract_json_any

    now = time.monotonic()
    cached = _DECOMPOSITION_CACHE.get(query)
    if cached is not None:
        sub_queries, ts = cached
        if now - ts < _DECOMPOSITION_TTL_SECONDS:
            logger.debug("Decomposition cache hit for query: %r", query[:80])
            return sub_queries
        _DECOMPOSITION_CACHE.pop(query, None)

    system_prompt = (
        "You are a search assistant. Given a user query, break it into 2-3 focused, "
        "standalone search queries that together cover the user's intent. "
        "Output ONLY a JSON array of strings. Do not include markdown, explanations, "
        "or code blocks.\n"
        'Example: ["query 1", "query 2"]'
    )
    build_provider = _get_build_provider()
    provider = build_provider(model_id or _DECOMPOSITION_MODELS[0])
    raw = await provider.complete_with_retry(
        system_prompt=system_prompt,
        user_prompt=query,
        max_tokens=TRUNCATION.SNIPPET,
        temperature=NON_PHASE_TEMPERATURES["search_query_generation"],
    )
    arr = extract_json_any(raw)
    if arr is None:
        logger.warning("Decomposition JSON parse failed for query: %s", query)
        arr = []
    if not isinstance(arr, list):
        raise ValueError("LLM did not return a JSON array")
    result = [str(item).strip() for item in arr if str(item).strip()]
    result = result[:DEFAULT_MAX_DECOMPOSED_QUERIES]

    if result:  # a cached failure would answer for the next model in the chain
        _DECOMPOSITION_CACHE[query] = (result, now)
        _prune_decomposition_cache()
    return result


# ─────────────────────────────────────────────
#  Smart Search (with BM25 re-ranking)
# ─────────────────────────────────────────────

async def smart_search(
    query: str,
    source_type: SourceType | None = None,
    num_results: int = 10,
) -> list[dict[str, Any]]:
    """
    Decompose the query via a cheap LLM, run parallel searches,
    deduplicate by normalised URL, BM25-rank by relevance + freshness,
    and return the top N results.

    Falls back to a single keyword-extracted search on decomposition failure.
    """
    # These names were once referenced without any import at all -> NameError
    # once this function got past decomposition.
    from reasoner.core.rerank import rerank_documents
    from reasoner.core.search import _bm25_score, _normalize_url

    client, _ = await get_search_client(source_type=source_type)

    sub_queries: list[str] = []
    last_error: Exception | None = None
    for model_id in _DECOMPOSITION_MODELS:
        try:
            sub_queries = await _decompose_query(query, model_id=model_id)
            if sub_queries:
                break
        except Exception as exc:
            last_error = exc
            logger.warning(
                "Smart search decomposition with %s failed (%s). Trying fallback LLM. Raw query: %r",
                model_id, exc, query,
            )

    if not sub_queries:
        logger.warning(
            "Smart search decomposition failed for all LLMs (last error: %s). "
            "Raw query: %r. Falling back to keyword extraction + direct search.",
            last_error, query,
        )
        keyword_query = _extract_search_keywords(query)
        fallback_query = keyword_query if keyword_query else query
        results = await client.search(fallback_query, num_results=num_results, source_type=source_type)
        results.sort(key=lambda r: _bm25_score(query, r), reverse=True)
        return results

    per_query = max(3, num_results // len(sub_queries))

    async def _search_one(q: str) -> tuple[str, list[dict[str, Any]]]:
        results = await client.search(q, num_results=per_query, source_type=source_type)
        return q, results

    tasks = [_search_one(q) for q in sub_queries]
    gathered = await asyncio.gather(*tasks, return_exceptions=True)

    seen_norms: set[str] = set()
    grouped_results: list[dict[str, Any]] = []

    for item in gathered:
        if isinstance(item, Exception):
            logger.warning("Smart search sub-query failed: %s", item)
            continue
        q, results = item
        for r in results:
            norm = _normalize_url(r.get("url", ""))
            if not norm or norm in seen_norms:
                continue
            seen_norms.add(norm)
            grouped_results.append({**r, "group": q})

    if not grouped_results:
        keyword_query = _extract_search_keywords(query)
        fallback_query = keyword_query if keyword_query else query
        results = await client.search(fallback_query, num_results=num_results, source_type=source_type)
        results.sort(key=lambda r: _bm25_score(query, r), reverse=True)
        return results

    # Re-rank by composite BM25 relevance + freshness before returning
    def _composite_score(r: dict) -> float:
        bm25 = _bm25_score(query, r)
        freshness = r.get("freshness_score", 0.5)
        return bm25 * 0.8 + freshness * 0.2

    grouped_results.sort(key=_composite_score, reverse=True)
    top_candidates = grouped_results[:num_results * 2]

    # Optional: cross-encoder rerank for higher precision
    if settings.COHERE_RERANK_ENABLED and len(top_candidates) > 1:
        try:
            reranked = await rerank_documents(query, top_candidates, top_n=num_results)
            if len(reranked) >= num_results:
                return reranked[:num_results]
        except Exception as exc:
            logger.warning("Rerank step failed in smart_search: %s", exc)

    return top_candidates[:num_results]


# ─────────────────────────────────────────────
#  Utilities
# ─────────────────────────────────────────────




async def get_search_client_for_method(
    method: str = "multi_perspective",
    tier: str = "budget",
    source_type: SourceType | None = None,
) -> tuple[Any, SourceType | None]:
    """Return the best search client for a method+tier, trying backends in order.

    Tries the chain for the given method/tier (from SEARCH_METHOD_CHAINS) and
    returns the first working client. Falls back to existing Perplexity client
    if none of the new backends are configured.

    Args:
        method: Method name (multi_perspective, article, research, prism, direct).
        tier:  Price tier (budget, premium).
        source_type: Source type filter.

    Returns:
        (search_client, source_type) — same type as get_search_client().
    """
    from reasoner.core.constants_limits import SEARCH_METHOD_CHAINS
    from reasoner.core.settings import settings

    chain = SEARCH_METHOD_CHAINS.get(method, {}).get(tier, [])

    for backend in chain:
        if backend == "perplexity" or backend == "perplexity_deep":
            # This entry means Perplexity. Tavily and Brave have their own chain
            # entries and are reached on their own turn, so trying them here
            # inverted the declared order: every chain that lists "perplexity"
            # first (multi_perspective and research, both tiers) silently
            # preferred whichever fallback key happened to be set.
            #
            # NB "perplexity_deep" resolves to the same client as "perplexity" —
            # PerplexitySearchClient pins build_provider("sonar"), so the deep
            # tier is not currently any deeper. Fixing that belongs with the
            # client, not with this chain walk.
            if settings.OPENROUTER_API_KEY:
                return await get_search_client(source_type=source_type)

        elif backend == "brave" or backend == "brave_llm":
            if settings.BRAVE_SEARCH_API_KEY and settings.BRAVE_SEARCH_ENABLED:
                from reasoner.infrastructure.search.brave_adapter import BraveSearchAdapter
                return BraveSearchAdapter(), source_type

        elif backend == "tavily":
            if settings.TAVILY_API_KEY and settings.TAVILY_SEARCH_ENABLED:
                from reasoner.infrastructure.search.tavily_adapter import TavilyAdapter
                return TavilyAdapter(), source_type

        elif backend == "openrouter_web":
            # No adapter exists for this entry: OpenRouter's server-side
            # web_search injects results into the model's context rather than
            # returning them, so there is nothing for a SearchClient to hand
            # back. This previously returned ``(None, source_type)``, but all 14
            # call sites unpack ``client, _ = await ...`` and then call
            # ``client.search(...)`` — so any chain reaching it raised
            # AttributeError on None. Both "direct" chains *start* with this
            # entry, so it is the first thing tried, not a rare edge; it is
            # unreached today only because no flow passes method="direct".
            # Skip to the next declared backend.
            continue

    # Ultimate fallback: existing Perplexity/get_search_client
    return await get_search_client(source_type=source_type)


_REQUIRED_RESULT_KEYS = ("title", "url", "content", "snippet", "source", "full_content")


async def get_search_client(
    source_type: SourceType | None = None,
) -> tuple[SearchClient, SourceType | None]:
    """Factory: returns the best available search client.

    Tries Perplexity (via OpenRouter) first, then Tavily, then Brave.
    All backends gate on their API keys.
    """
    # Strategy 1: Perplexity via OpenRouter
    if settings.OPENROUTER_API_KEY:
        try:
            return PerplexitySearchClient(), source_type
        except ValueError:
            logger.warning("Perplexity client init failed — trying Tavily/Brave fallback")

    # Strategy 2: Tavily
    if settings.TAVILY_API_KEY and settings.TAVILY_SEARCH_ENABLED:
        from reasoner.infrastructure.search.tavily_adapter import TavilyAdapter
        return TavilyAdapter(), source_type

    # Strategy 3: Brave
    if settings.BRAVE_SEARCH_API_KEY and settings.BRAVE_SEARCH_ENABLED:
        from reasoner.infrastructure.search.brave_adapter import BraveSearchAdapter
        return BraveSearchAdapter(), source_type

    # Strategy 4: Return empty client — caller handles gracefully
    logger.warning("No search backend available — all API keys missing")
    return PerplexitySearchClient(), source_type
