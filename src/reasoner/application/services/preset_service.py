"""Preset resolution, routing validation, and router construction."""

from __future__ import annotations

import logging
import os
from typing import Any

from reasoner.core import model_policy
from reasoner.core.ports.model_registry_port import get_model_registry_port
from reasoner.domain.preset_core import is_western_preset, western_variant
from reasoner.infrastructure.llm.router import ProviderRouter
from reasoner.presets import build_auto_preset, get_preset

logger = logging.getLogger(__name__)

# Routing roles a follow-up's agent_model is forced onto. "fusion" replaced the
# separate classification/decomposition roles; the legacy names are kept so a
# preset still declaring them is covered, but without fusion a configured agent
# model never reached that phase (application/pipeline.py calls
# call_llm(role="fusion", ...)).
_AGENT_MODEL_ROLES = ("synthesis", "fusion", "classification", "decomposition")


class PresetService:
    """Encapsulates all preset-related logic: resolution, filtering, router building."""

    def __init__(self) -> None:
        from reasoner.domain.preset_registry import invalidate_preset_cache
        invalidate_preset_cache()

    def resolve(self, raw_preset: str) -> tuple[str, bool, str]:
        is_auto = raw_preset.startswith("auto")
        auto_tier = raw_preset.rsplit("-", 1)[1] if is_auto and "-" in raw_preset else "budget"
        gate_preset_name = f"multi-perspective-{auto_tier}" if is_auto else raw_preset
        if is_auto and is_western_preset(raw_preset):
            gate_preset_name = western_variant(gate_preset_name)
        return gate_preset_name, is_auto, auto_tier

    def filter_routing(self, routing: dict[str, str], primary_id: str) -> dict[str, str]:
        registry = get_model_registry_port()
        filtered: dict[str, str] = {}
        downgraded: list[str] = []
        for role, model_id in routing.items():
            entry = registry.entry(model_id) or {}
            env = entry.get("env")
            if env and not os.environ.get(env):
                filtered[role] = primary_id
                downgraded.append(f"{role}: {model_id} -> {primary_id} (missing {env})")
            else:
                filtered[role] = model_id
        if downgraded:
            logger.warning(
                "Model downgrades due to missing API keys: %s",
                "; ".join(downgraded),
            )
        return filtered

    def build_router(
        self,
        preset_name: str,
        custom_routing: dict[str, str] | None = None,
        agent_model: str | None = None,
        telemetry: Any = None,
        run_id: str = "",
        preset_method: str = "",
    ) -> tuple[str, ProviderRouter]:
        """Build a ProviderRouter from a preset or custom routing."""
        registry = get_model_registry_port()
        if custom_routing:
            # Phase 1 of the alias deprecation (docs/ENSEMBLE_DIVERSITY.md):
            # observe, do not break. `routing` is a public request field, so a
            # caller may still name an alias whose own name misstates the model
            # it serves. Warn with the honest replacement and route it anyway;
            # deletion waits on evidence that nobody sends these.
            deprecated = registry.deprecated_aliases()
            for role, model_id in custom_routing.items():
                if not registry.contains(model_id):
                    raise ValueError(f"Unknown model ID: {model_id}")
                if model_id in deprecated:
                    replacement = deprecated[model_id]
                    advice = (
                        f"Use {replacement!r} instead."
                        if replacement
                        else "No drop-in replacement exists: the honestly-named "
                             "alias for this model differs in more than its name "
                             "(e.g. reasoning effort), so swapping would change "
                             "cost and latency, not just the label."
                    )
                    logger.warning(
                        "Deprecated model alias %r in custom routing for role %r: "
                        "it serves %s, not what its name says. %s",
                        model_id, role, registry.resolved_model_of(model_id), advice,
                    )
            filtered = self.filter_routing(custom_routing, "claude-sonnet")
            # Was presets.build_custom_router, moved here so presets.py stops
            # importing infrastructure (audit 8, WS1-3).
            if "primary" not in filtered:
                raise ValueError("Custom routing must include a 'primary' key.")
            router = ProviderRouter.from_model_ids(
                primary_id=filtered["primary"],
                routing={k: v for k, v in filtered.items() if k != "primary"},
            )
            return preset_name, router

        preset = get_preset(preset_name)
        if not registry.contains(preset.primary_id):
            raise ValueError(f"Preset primary model '{preset.primary_id}' not in registry.")
        for role, mid in preset.routing.items():
            if not registry.contains(mid):
                raise ValueError(f"Preset '{preset_name}' role '{role}' uses unknown model '{mid}'")
        for role, mid in preset.fallback_routing.items():
            if not registry.contains(mid):
                raise ValueError(f"Preset '{preset_name}' role '{role}' fallback uses unknown model '{mid}'")
        for role, model_ids in preset.cascading_routing.items():
            for mid in model_ids:
                if not registry.contains(mid):
                    raise ValueError(f"Preset '{preset_name}' role '{role}' cascade uses unknown model '{mid}'")

        filtered_routing = self.filter_routing(preset.routing, preset.primary_id)
        if agent_model:
            for role in _AGENT_MODEL_ROLES:
                filtered_routing[role] = agent_model

        base_name = preset_name.rsplit("-", 1)[0] if "-" in preset_name else preset_name
        method = preset_method or base_name.removesuffix("-western")

        router = ProviderRouter.from_model_ids(
            primary_id=preset.primary_id,
            routing=filtered_routing,
            fallback_routing=preset.fallback_routing or None,
            cascading_routing=preset.cascading_routing or None,
            telemetry=telemetry,
            run_id=run_id,
            preset_id=preset_name,
            method=method,
        )
        return preset_name, router

    def build_auto_router(
        self,
        method: str,
        tier: str,
        agent_model: str | None = None,
        telemetry: Any = None,
        run_id: str = "",
    ) -> tuple[str, ProviderRouter]:
        """Build a router for an auto-selected method."""
        # The run's bloc restriction is set before preflight (RunPipelineCommandHandler).
        effective_preset_name = build_auto_preset(
            method, tier, western=model_policy.allowed_blocs() is not None
        )
        preset = get_preset(effective_preset_name)
        filtered_routing = self.filter_routing(preset.routing, preset.primary_id)
        if agent_model:
            for role in _AGENT_MODEL_ROLES:
                filtered_routing[role] = agent_model

        router = ProviderRouter.from_model_ids(
            primary_id=preset.primary_id,
            routing=filtered_routing,
            # Auto-selected presets carry the same fallback and cascade tables as
            # an explicitly named one; omitting them here left every auto run
            # with no per-role fallback at all.
            fallback_routing=preset.fallback_routing or None,
            cascading_routing=preset.cascading_routing or None,
            telemetry=telemetry,
            run_id=run_id,
            preset_id=effective_preset_name,
            method=method,
        )
        logger.info("Auto-method: gate selected '%s' → preset '%s'", method, effective_preset_name)
        return effective_preset_name, router
