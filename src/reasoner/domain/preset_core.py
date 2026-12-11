"""Core preset domain logic: dataclass, validation, and helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from reasoner.core.constants_models import MODEL_GROK_43, MODEL_KIMI_K2_6, MODEL_MISTRAL_SMALL

# Removed ProviderRouter and _REGISTRY imports to restore domain purity.
# Validation logic will be moved to an application service.
from reasoner.domain.saas import SubscriptionTier

if TYPE_CHECKING:
    pass


# Single source of truth for valid routing role keys.
# When adding a new perspective, add its routing_key here.
_KNOWN_ROUTING_ROLES: frozenset[str] = frozenset({
    # Phase roles
    "primary",
    "fusion",
    "classification",
    "decomposition",
    "scoring",
    "verifier",
    "meta_evaluator",
    "stress_testing",
    "synthesis",
    "context_vetting",
    "deep_read",
    "perspective_analysis",
    "perspective_cot",
    # Default perspective roles (must match PerspectiveDefinition.routing_key values)
    "constructive",
    "destructive",
    "systemic",
    "minimalist",
    "perspective",
    # Delphi expert roles (Sprint 3 — B5)
    "expert_1",
    "expert_2",
    "expert_3",
    "expert_4",
    # Jury roles (flows/jury_phases.JURY_*_ROLES). Unlisted, no preset could
    # route them, so all seven ran on the primary model (FLOW-2).
    "generator_1",
    "generator_2",
    "generator_3",
    "critic_1",
    "critic_2",
    "critic_3",
    # Egress rewrite (flows/egress_rewrite_phase.py)
    "egress_rewrite",
    # Prompt enhancement (opt-in pre-phase)
    "prompt_enhancement",
    # CoVe roles
    "cove_draft",
    "cove_verify",
    "cove_answer",
    "cove_revise",
    # SoT roles
    "sot_skeleton",
    "sot_solve",
    "sot_assemble",
    # ToT roles
    "tot_decompose",
    "tot_generate",
    "tot_evaluate",
    "tot_backtrack",
    # PoT roles
    "pot_generate",
    "pot_execute",
    "pot_interpret",
    # Self-Discover roles
    "sd_select",
    "sd_adapt",
    "sd_implement",
    # PhaseSubAgent roles (v2.2 — per-subagent routing with fallbacks)
    "subagent_synthesis_analysis",
    "subagent_synthesis_writer",
    "subagent_enhancement",
    # Article Pipeline roles (research-backed article generation)
    "article_decompose",
    "article_claim_extract",
    "article_cove_verify",
    "article_cove_answer",
    "article_cove_revise",
    "article_verifier",
    "article_sot_skeleton",
    "article_sot_solve",
    "article_synthesize",
    "article_pre_mortem",
    "article_critic",
    "article_assemble",
    "article_revise",
    "article_humanize",
    # Coding Pipeline roles (production code generation)
    "coding_spec",
    "coding_generate",
    "coding_review",
    "coding_tests",
    "coding_assemble",
    # Brainstorming / Verbalized Sampling roles
    "brainstorm_generate",
    "brainstorm_cluster",
    "brainstorm_develop",
    # Prism integration
    "prism_classify",
    # ArticleFlow roles (4-phase source-grounded article: retrieve, draft, verify, refine)
    "writing_draft",
    "writing_outline",
    "writing_factcheck",
    "writing_assemble",
    # Post-synthesis verification (all presets, v3.5)
    "post_synthesis_verify",
    # HyperGate sub-agent roles (W4). One per sub-agent, so the five that run
    # concurrently in Phase 1 can be spread across models and vendors instead
    # of serialising against one endpoint. These are populated by
    # application/services/gate_service.build_hypergate_router, not by presets;
    # they are listed here so a preset MAY override one, and because
    # __post_init__ rejects any routing key absent from this set -- until now
    # "hypergate_subagent" itself was missing, so a preset naming it raised.
    "hypergate_subagent",
    "hypergate_language",
    "hypergate_complexity",
    "hypergate_direct",
    "hypergate_web",
    "hypergate_method",
    "hypergate_stakes",
    "hypergate_tiebreak",
})


def get_preset_price_tier(preset_id: str) -> Literal["budget", "premium", "unknown"]:
    """Infer pricing tier from preset ID suffix."""
    if preset_id.endswith("-budget"):
        return "budget"
    if preset_id.endswith("-premium"):
        return "premium"
    return "unknown"


def get_preset_tier(preset_id: str) -> SubscriptionTier:
    """Return the minimum subscription tier required for a preset."""
    from reasoner.domain.preset_registry import PRESETS
    preset = PRESETS.get(preset_id)
    if preset is None:
        # Not a registered preset -- notably the "auto-premium" alias, which is
        # resolved to a concrete preset only after the request is admitted. Derive
        # from the tier suffix, same as a registered preset, so the alias is not a
        # way around the premium gate.
        return SubscriptionTier.PRO if preset_id.endswith("-premium") else SubscriptionTier.FREE
    # PRESETS values are raw config dicts. Honour an explicit required_tier if
    # present, else derive from the tier suffix (premium -> PRO, else FREE).
    if isinstance(preset, dict):
        explicit = preset.get("required_tier")
        if explicit is not None:
            return explicit
        return SubscriptionTier.PRO if preset_id.endswith("-premium") else SubscriptionTier.FREE
    return getattr(preset, "required_tier", SubscriptionTier.FREE)


_METHOD_TO_SLUG: dict[str, str] = {
    "debate": "debate",
    "scientific": "scientific",
    "socratic": "socratic",
    "multi_perspective": "multi-perspective",
    "iterative_critique": "iterative-critique",  # v3.1: new LLM debate method
    "self_refine": "self-refine",
    "research": "research",
    "jury": "jury",
    "pre_mortem": "pre-mortem",
    "bayesian": "bayesian",
    "dialectical": "dialectical",
    "analogical": "analogical",
    "delphi": "delphi",
    "cove": "cove",
    "sot": "sot",
    "tot": "tot",
    "pot": "pot",
    "self_discover": "self-discover",
    "writing": "writing",
    "brainstorming": "brainstorming",
    "article": "article",
    # HyperGate's method classifier emits "coding" (taxonomy letter S) and the
    # tie-breaker accepts it; without this entry every coding classification fell
    # through to multi-perspective and the coding-* presets were unreachable.
    "coding": "coding",
}


def western_variant(preset_id: str) -> str:
    """The Western-only twin of a preset id: ``debate-budget`` -> ``debate-western-budget``.

    ``auto`` and ``auto-<tier>`` map to ``auto-western-<tier>``.
    """
    if is_western_preset(preset_id):
        return preset_id
    if preset_id == "auto":
        return "auto-western-budget"
    head, _, tier = preset_id.rpartition("-")
    return f"{head}-western-{tier}"


def is_western_preset(preset_id: str) -> bool:
    """True for a Western-only preset id (generated ones and ``auto-western-*``).

    core.model_policy.run_blocs applies the same id rule; domain may not import it.
    """
    return "-western-" in preset_id


def build_auto_preset(method: str, tier: str = "budget", western: bool = False) -> str:
    """Build a preset name from method classifier output."""
    safe_tier = tier if tier in ("budget", "premium") else "budget"
    slug = _METHOD_TO_SLUG.get(method, "multi-perspective")
    candidate = f"{slug}-{safe_tier}"
    if western:
        candidate = western_variant(candidate)
    # Belt-and-suspenders: confirm it actually exists in the registry.
    # We avoid a circular import by doing a late import of is_valid_preset_name.
    from reasoner.domain.preset_registry import PRESETS
    if candidate in PRESETS:
        return candidate
    return f"multi-perspective-western-{safe_tier}" if western else f"multi-perspective-{safe_tier}"


# Methods removed on 2026-12-11 (docs/plans/method-product-decisions-2026-12-11.md),
# with the reason a new request naming one is refused. Each ran as
# multi-perspective, so a saved run that names one is shown and resumed as
# multi-perspective (retired_to_multi_perspective).
RETIRED_METHODS: dict[str, str] = {
    "cross_language": (
        "it was removed; every method now accepts a question that is not in "
        "English. Use a multi-perspective preset"
    ),
    "subagent": "it was removed; it ran plain multi-perspective. Use a multi-perspective preset",
    "image_gen": (
        "it is not a reasoning preset. Generate images with POST /api/generate-image "
        "(preset image-gen-budget or image-gen-premium)"
    ),
}


def retired_method(name: str) -> str | None:
    """The retired method a preset id or method name refers to, else None."""
    norm = name.replace("-", "_")
    return next((m for m in RETIRED_METHODS if norm == m or norm.startswith(f"{m}_")), None)


def retired_message(name: str) -> str | None:
    """Why a request naming a retired method or preset is refused, else None."""
    method = retired_method(name)
    return f"{name!r}: {RETIRED_METHODS[method]}." if method else None


def retired_to_multi_perspective(preset_id: str) -> str:
    """The preset a saved run on a retired preset resumes on; other ids unchanged."""
    if retired_method(preset_id) is None:
        return preset_id
    tier = "premium" if preset_id.endswith("-premium") else "budget"
    western = "western-" if is_western_preset(preset_id) else ""
    return f"multi-perspective-{western}{tier}"


# Agent model used for follow-up synthesis / classification / decomposition.
# This ensures a consistent conversational persona across all methods.
FOLLOWUP_AGENT_MODELS: dict[str, str] = {
    "budget": MODEL_KIMI_K2_6,
    "premium": MODEL_GROK_43,
}

# Western-only runs: the budget default (Kimi) is a Chinese model.
FOLLOWUP_AGENT_MODELS_WESTERN: dict[str, str] = {
    "budget": MODEL_MISTRAL_SMALL,
    "premium": MODEL_GROK_43,
}


@dataclass
class PipelinePreset:
    """A named routing configuration with metadata."""
    id: str
    method: str
    primary_id: str
    name: str = ""
    description: str = ""
    routing: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    required_env_vars: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    # Per-role fallback model IDs. If a role's provider fails, this model is tried next.
    # Roles absent here fall back to primary automatically (if they use a non-primary model).
    fallback_routing: dict[str, str] = field(default_factory=dict)
    required_tier: SubscriptionTier = SubscriptionTier.FREE # New field: minimum tier required to use this preset
    # Method-specific runtime config injected into state before phase execution.
    # Currently used by the brainstorming method (VS rounds, k, threshold, etc.).
    brainstorming_config: dict = field(default_factory=dict)
    # New fields for dynamic pipeline behavior based on preset
    top_k: int = field(default=2)
    parallel_perspectives: bool = field(default=True)
    enhance_prompt: bool = field(default=False)
    skip_stress_test: bool = field(default=False)
    skip_deep_read: bool = field(default=False)
    cascading_routing: dict[str, list[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate routing keys at construction time."""
        if not self.name:
            self.name = self.id.replace('-', ' ').title()
        if not self.description:
            self.description = f"{self.method.title()} method preset"

        unknown_roles = set(self.routing.keys()) - _KNOWN_ROUTING_ROLES
        if unknown_roles:
            raise ValueError(
                f"Preset '{self.name}' has unknown routing keys: {sorted(unknown_roles)}. "
                f"Valid roles: {sorted(_KNOWN_ROUTING_ROLES)}"
            )

        unknown_fb_roles = set(self.fallback_routing.keys()) - _KNOWN_ROUTING_ROLES
        if unknown_fb_roles:
            raise ValueError(
                f"Preset '{self.name}' has unknown fallback routing keys: {sorted(unknown_fb_roles)}. "
                f"Valid roles: {sorted(_KNOWN_ROUTING_ROLES)}"
            )

    # required_env_vars holds only the keys a preset declares (keys no model
    # implies). The keys its models imply come from presets.required_env_vars(),
    # which reads the registry port at call time; domain may not reach the port
    # (audit 8, WS1-1).
