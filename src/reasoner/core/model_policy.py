"""Per-run restriction on which geopolitical model blocs may be called.

A Western-only run (a preset tagged ``western-only``, or a request with
``western_only=True``) sets ``ALLOWED_BLOCS`` to ``{"US", "EU"}`` for its
whole duration. ``infrastructure.llm.registry.build_provider`` checks it, and
every model a run touches is built there, so the restriction holds for preset
roles, fallbacks, cascades, search decomposition, OCR and direct answers alike.

A ``ContextVar`` rather than a parameter: asyncio copies the context into every
task created inside the run, so parallel generators inherit it without each
call site threading an argument through.

Never construct a provider around ``build_provider`` in a code path a run can
reach; that would bypass this check silently.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

WESTERN_BLOCS: frozenset[str] = frozenset({"US", "EU"})
WESTERN_TAG = "western-only"
WESTERN_MEMORY_SUFFIX = "-western"

ALLOWED_BLOCS: ContextVar[frozenset[str] | None] = ContextVar("allowed_blocs", default=None)

# ── Geopolitical training bloc ────────────────────────────────────────────
# Buyl et al. (npj AI 2026, "LLMs reflect the ideology of their creators") show
# the creator's geopolitical bloc is the dominant axis of an LLM's ideological
# bias. "Cross-lab diversity" at the *company* level (e.g. DeepSeek vs Qwen) does
# NOT buy ideological diversity when both labs sit in the same bloc. We therefore
# map every vendor to a bloc and enforce cross-*bloc* spread in the consequential
# pipeline roles (generation, synthesis, scoring) so no single bloc owns the
# result. The paper also identifies Russian and Arabic blocs; no frontier model
# from those blocs is currently routable via OpenRouter, so achievable diversity
# here spans US, CN, and EU.
#
# Keyed by OpenRouter vendor slug (the part of a model id before "/"). The one
# table serves both registry.bloc_of and direct.build_fallback_provider.
VENDOR_BLOC: dict[str, str] = {
    # United States / Western
    "anthropic": "US", "openai": "US", "google": "US", "x-ai": "US",
    "perplexity": "US", "meta-llama": "US", "meta": "US", "poolside": "US", "arcee-ai": "US",
    "nvidia": "US", "nousresearch": "US", "thinkingmachines": "US", "morph": "US",
    "krea": "US", "black-forest-labs": "US", "sourceful": "US", "recraft": "US", "microsoft": "US",
    # China
    "deepseek": "CN", "qwen": "CN", "moonshotai": "CN", "z-ai": "CN",
    "xiaomi": "CN", "tencent": "CN", "bytedance-seed": "CN", "inclusionai": "CN",
    "stepfun": "CN", "minimax": "CN", "baidu": "CN",
    # European Union
    "mistralai": "EU",
}

# Direct-adapter names (providers/direct.py) that differ from the vendor slug.
_DIRECT_NAME_TO_SLUG: dict[str, str] = {"xai": "x-ai", "mistral": "mistralai"}


def bloc_of_vendor(vendor: str) -> str:
    """Bloc of a vendor slug or direct-adapter name; ``"OTHER"`` when unknown.

    ``"OTHER"`` is in no allowed set, so an unmapped vendor fails closed in a
    restricted run.
    """
    return VENDOR_BLOC.get(_DIRECT_NAME_TO_SLUG.get(vendor, vendor), "OTHER")


class ModelNotAllowedError(ValueError):
    """A model outside the run's allowed blocs was requested."""


def allowed_blocs() -> frozenset[str] | None:
    """The blocs this run may call, or ``None`` when unrestricted."""
    return ALLOWED_BLOCS.get()


def is_allowed(bloc: str) -> bool:
    allowed = ALLOWED_BLOCS.get()
    return allowed is None or bloc in allowed


def run_blocs(preset_id: str | None) -> frozenset[str] | None:
    """Model blocs a run of this preset may call; None means unrestricted.

    Same id rule as domain.preset_core.is_western_preset (core may not import
    domain); tests/unit/test_model_policy.py checks they agree.
    """
    return WESTERN_BLOCS if preset_id and "-western-" in preset_id else None


def memory_agent_id(agent_id: str | None, owner: str | None = None) -> str | None:
    """The Neuro agent id a run reads and writes memory under.

    Western runs use their own store: it is embedded by a different model, and
    vectors from two embedding models cannot be compared. No id and no owner
    stays no id, so an anonymous run still gets no tenant. A signed-in run with
    no id would land in the owner's shared ``default`` tenant, which is embedded
    by the non-Western model, so it gets ``default-western`` (audit 7, finding 3).
    """
    if ALLOWED_BLOCS.get() is None:
        return agent_id
    if agent_id:
        return f"{agent_id}{WESTERN_MEMORY_SUFFIX}"
    return f"default{WESTERN_MEMORY_SUFFIX}" if owner else None


def is_western_memory(agent_id: str | None) -> bool:
    return bool(agent_id) and agent_id.endswith(WESTERN_MEMORY_SUFFIX)


@contextmanager
def restrict_blocs(blocs: frozenset[str] | None) -> Iterator[None]:
    """Restrict model blocs for the enclosed block (no-op when ``blocs`` is None)."""
    if blocs is None:
        yield
        return
    token = ALLOWED_BLOCS.set(blocs)
    try:
        yield
    finally:
        ALLOWED_BLOCS.reset(token)
