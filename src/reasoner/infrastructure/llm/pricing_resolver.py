"""Alias-aware pricing lookup.

``domain/pricing.py`` is keyed by SERVED model id (``deepseek/deepseek-v4-flash``);
callers hold registry aliases (``deepseek-v4-flash``). Resolving between them
needs the registry's alias table, so this lives in infrastructure.

Why not the application layer behind ``ModelRegistryPort``: it was there, and it
returned the ``_default`` price for every alias in any process that had not run a
composition root. ``get_model_registry_port()`` raises when nothing injected it,
and the call site swallowed that into a bare ``except Exception: pass``, so an
uninjected port and a genuinely unknown model were indistinguishable — both
silently priced at $1/$5 per M. That backs ``spend_limit_service.estimate_run_cost``,
the per-run spend gate, which could therefore not tell a budget preset from a
premium one. A spend gate must not treat "wiring not ready" as "model unknown".

Pricing is a dict read, not provider construction, so it does not need the port's
allowlist enforcement and must not depend on request-time DI: it has to be
correct in the API, the CLI, MCP stdio, and tests alike.

Importers stay inside the dependency rule. ``scripts/check_no_registry_bypass.py``
forbids application/domain/core from importing ``infrastructure.llm.registry``
*directly*; its own docstring notes the registry "is legitimately reachable via
infrastructure.llm.router, which application already depends on", i.e. reaching
registry data through another infrastructure module is the sanctioned path, not a
loophole. This module is that path for pricing; the registry import below is
infrastructure -> infrastructure.
"""

from __future__ import annotations

import logging

from reasoner.domain.pricing import PRICING_DB, ModelPricing
from reasoner.domain.pricing import get_pricing as _domain_get_pricing
from reasoner.infrastructure.llm.registry import _REGISTRY

logger = logging.getLogger(__name__)

# Local models (Ollama) run on the user's own machine and have no per-token
# price. Keyed by alias and by served id, because call metadata carries the
# served id ("qwen2"), which is neither a catalogue key nor a registry alias
# and so used to fall through to the paid default.
_LOCAL_MODEL_IDS = frozenset(
    mid
    for alias, entry in _REGISTRY.items()
    if entry.get("is_local")
    for mid in (alias, entry.get("model"))
    if mid
)
_FREE = ModelPricing(0.0, 0.0)

# The direct-provider lanes (providers/direct.py) report the vendor's own model
# name ("claude-sonnet-5"), which is the catalogue id minus its "vendor/"
# prefix. Index that bare name, dropping any name two vendors share, so a
# direct call is priced at its real rate instead of the $1/$5 default.
_by_name: dict[str, str | None] = {}
for _mid in PRICING_DB:
    if "/" in _mid:
        _name = _mid.split("/", 1)[1]
        _by_name[_name] = None if _name in _by_name else _mid
_BARE_NAME_TO_ID = {name: mid for name, mid in _by_name.items() if mid}


def get_pricing(model_id: str) -> ModelPricing:
    """Pricing for *model_id*, resolving registry aliases.

    Accepts either a served model path (``anthropic/claude-sonnet-5``) or a
    registry alias (``claude-sonnet``). Falls back to the ``_default`` entry
    only when the id is genuinely unpriceable — and says so in the log, because
    a silent default here becomes a wrong spend estimate downstream.
    """
    pricing = _domain_get_pricing(model_id)
    if pricing is not PRICING_DB["_default"]:
        return pricing
    if model_id in _LOCAL_MODEL_IDS:
        return _FREE

    entry = _REGISTRY.get(model_id)
    served = entry.get("model") if entry else None
    # Looked up unstripped: the catalogue carries the auto-updating "~vendor/
    # model-latest" ids verbatim, so stripping the "~" (as resolved_model_of
    # does) turns a hit into a miss for exactly those entries.
    if served in PRICING_DB:
        return PRICING_DB[served]
    if model_id in _BARE_NAME_TO_ID:
        return PRICING_DB[_BARE_NAME_TO_ID[model_id]]

    logger.warning(
        "No pricing for model %r (registry served id: %r) — falling back to the "
        "default $%g/$%g per token. Spend estimates involving it are not meaningful.",
        model_id,
        served,
        pricing.input_per_token,
        pricing.output_per_token,
    )
    return pricing


# Provider prompt-cache rates relative to the input price, for calls that report
# no cost of their own. Reads: OpenAI 0.5, xAI/Gemini 0.25, Anthropic/DeepSeek
# 0.1; 0.5 is the highest, so an estimate never bills under the real charge.
# Writes: Anthropic charges 1.25x for its 5-minute cache, 2x for the 1-hour one.
CACHE_READ_PRICE_FACTOR: float = 0.5
CACHE_WRITE_PRICE_FACTOR_5M: float = 1.25
CACHE_WRITE_PRICE_FACTOR_1H: float = 2.0


def _cache_write_factor(model: str) -> float:
    """The rate of the TTL this model's breakpoints actually ask for."""
    from reasoner.infrastructure.llm.caching import breakpoint_marker

    if breakpoint_marker(model).get("ttl") == "1h":
        return CACHE_WRITE_PRICE_FACTOR_1H
    return CACHE_WRITE_PRICE_FACTOR_5M


def call_cost_usd(metadata: dict) -> float:
    """Cost of one LLM call from its metadata.

    Uses the reported ``cost_usd``. When that is missing, the cost is estimated
    from the token counts at the call's model price. Shared by the executor and
    the DIRECT answer path, so neither bills $0 for a call that had tokens
    (docs/plans/audit-remediation-2026-10-20.md BIL-2).
    """
    # Replies the router threw away (empty bodies) were billed too. Their cost and
    # tokens ride on the final call under discarded_*. When they reported a cost, the
    # call's own estimate must not price their tokens again; when they reported none,
    # their tokens stay in the estimate, at the final model's rate.
    discarded = metadata.get("discarded_cost_usd", 0.0) or 0.0
    cost = metadata.get("cost_usd", 0.0) or 0.0
    input_tokens = metadata.get("input_tokens", 0) or 0
    output_tokens = metadata.get("output_tokens", 0) or 0
    if discarded > 0:
        input_tokens -= metadata.get("discarded_input_tokens", 0) or 0
        output_tokens -= metadata.get("discarded_output_tokens", 0) or 0
    if cost > 0 or input_tokens <= 0:
        return cost + discarded
    # input_tokens counts cached tokens too (they are input); reprice them.
    read = min(metadata.get("cache_read_tokens", 0) or 0, input_tokens)
    write = min(metadata.get("cache_write_tokens", 0) or 0, input_tokens - read)
    effective_input = (
        input_tokens - read - write
        + read * CACHE_READ_PRICE_FACTOR + write * _cache_write_factor(metadata.get("model", ""))
    )
    own = get_pricing(metadata.get("model", "unknown")).calculate_cost(round(effective_input), output_tokens)
    return own + discarded


__all__ = ["call_cost_usd", "get_pricing"]
