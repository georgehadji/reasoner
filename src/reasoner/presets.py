"""
Reasoner Pipeline — Routing Presets
Backward-compatible shim.  Core logic moved to reasoner.domain.preset_core;
preset data moved to reasoner.domain.preset_registry.
"""

import os

from reasoner.core.ports.model_registry_port import get_model_registry_port
from reasoner.domain.preset_core import (
    _KNOWN_ROUTING_ROLES,
    FOLLOWUP_AGENT_MODELS,
    FOLLOWUP_AGENT_MODELS_WESTERN,
    PipelinePreset,
    build_auto_preset,
    get_preset_price_tier,
    get_preset_tier,
)
from reasoner.domain.preset_registry import (
    get_preset as get_preset_from_registry,
)
from reasoner.domain.preset_registry import (
    list_presets as list_presets_from_registry,
)

# Re-export PRESETS as a dict for backward compatibility with main.py
_all_presets = list_presets_from_registry()
PRESETS = {p.id: p for p in _all_presets}


def get_preset(name: str) -> PipelinePreset:
    """Get a preset by name. Raises ValueError if not found."""
    return get_preset_from_registry(name)


def is_valid_preset_name(name: str) -> bool:
    """Return True if name is a known preset key."""
    return name in PRESETS


def resolve_preset_name(name: str) -> str:
    """Return name unchanged if valid, else raise ValueError."""
    if name not in PRESETS:
        available = ", ".join(sorted(PRESETS.keys()))
        raise ValueError(f"Unknown preset: {name!r}. Available: {available}")
    return name


def get_method_from_preset(preset: str) -> str:
    """Extract method name from preset string.

    Name-based pattern matching wins; the registry's declared ``method`` field
    is only consulted when the patterns fall through to the default.

    That precedence is deliberate. The registry declares methods in display
    form ("cross-language"), while flows, serializers and _METHOD_TO_SLUG use
    the canonical form ("cross_language"). Preferring the declared field meant
    cross-language presets resolved to a method name nothing was registered
    under. The patterns produce canonical names, so they lead; the declared
    field still covers presets whose method cannot be read off the name
    (image-gen, for one).
    """
    derived = _derive_method_from_preset_name(preset)
    if derived != _DEFAULT_METHOD:
        return derived

    if preset in PRESETS:
        explicit = getattr(PRESETS[preset], "method", None)
        if explicit:
            return explicit
    return derived


_DEFAULT_METHOD = "multi-perspective"


def _derive_method_from_preset_name(preset: str) -> str:
    if "debate" in preset:
        return "debate"
    if "iterative" in preset:
        return "iterative_critique"
    if "self-refine" in preset:
        return "self_refine"
    if "jury" in preset or "orchestrated" in preset:
        return "jury"
    if "research" in preset:
        return "research"
    if "scientific" in preset:
        return "scientific"
    if "socratic" in preset:
        return "socratic"
    if "pre-mortem" in preset or "premortem" in preset:
        return "pre_mortem"
    if "bayesian" in preset:
        return "bayesian"
    if "dialectical" in preset:
        return "dialectical"
    if "analogical" in preset:
        return "analogical"
    if "delphi" in preset:
        return "delphi"
    if "self-discover" in preset:
        return "self_discover"
    if "cove" in preset:
        return "cove"
    if "brainstorming" in preset:
        return "brainstorming"
    if "writing" in preset:
        return "writing"
    if "coding" in preset:
        return "coding"
    if "article" in preset:
        return "article"
    if "sot" in preset:
        return "sot"
    if "tot" in preset:
        return "tot"
    if "pot" in preset:
        return "pot"
    if "cross-language" in preset or "cross_language" in preset:
        return "cross_language"
    return _DEFAULT_METHOD

def required_env_vars(preset: PipelinePreset) -> list[str]:
    """Env vars a preset needs: the declared ones plus each routed model's key.

    Read through ModelRegistryPort at call time (audit 8, WS1-1). This used to
    run in PipelinePreset.__post_init__, which made domain depend on core, and
    PRESETS is built at import, before any entry point injects the port: the
    lookup found no adapter, so 98 of 102 presets printed "All set" with no
    keys present.
    """
    registry = get_model_registry_port()
    found = list(preset.required_env_vars)
    for model_id in (preset.primary_id, *preset.routing.values(), *preset.fallback_routing.values()):
        env_var = (registry.entry(model_id) or {}).get("env")
        if env_var and env_var not in found:
            found.append(env_var)
    return found


def missing_keys(preset: PipelinePreset) -> list[str]:
    return [k for k in required_env_vars(preset) if not os.environ.get(k)]


def print_presets_summary() -> None:
    """Print a formatted summary of all available presets."""
    import io
    import sys

    from rich import box
    from rich.console import Console
    from rich.table import Table
    safe_out = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    console = Console(file=safe_out)
    table = Table(title="Reasoner v2.0 - Available Pipeline Presets", box=box.ROUNDED)
    table.add_column("Preset ID", style="cyan", width=22)
    table.add_column("Name", width=30)
    table.add_column("Primary Model", width=18)
    table.add_column("API Keys Needed", width=40)

    try:
        for preset in _all_presets:
            missing = missing_keys(preset)
            key_status = (
                "[green]✓ All set[/green]" if not missing
                else f"[red]Missing: {', '.join(missing)}[/red]"
            )
            table.add_row(preset.id, preset.name, preset.primary_id, key_status)

        console.print(table)
    finally:
        # Detach, or collecting the wrapper closes sys.stdout's buffer with it.
        safe_out.flush()
        safe_out.detach()


__all__ = [
    "_KNOWN_ROUTING_ROLES",
    "PRESETS",
    "PipelinePreset",
    "get_method_from_preset",
    "get_preset_tier",
    "get_preset_price_tier",
    "build_auto_preset",
    "FOLLOWUP_AGENT_MODELS",
    "FOLLOWUP_AGENT_MODELS_WESTERN",
    "get_preset",
    "is_valid_preset_name",
    "resolve_preset_name",
    "required_env_vars",
    "missing_keys",
    "print_presets_summary",
]
