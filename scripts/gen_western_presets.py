#!/usr/bin/env python3
"""Generate the Western-only preset tier from the base presets.

Writes ``src/reasoner/domain/preset_registry_western.py``: one
``<method>-western-<tier>`` preset per base preset, with every CN or OTHER
model swapped for a US or EU one. The output is literal dicts so a reviewer
reads exactly what runs; ``tests/unit/test_preset_western.py`` fails when the
checked-in file drifts from what this script would write.

Swap rule, per slot: among Western chat models already trusted by some preset
(plus the Mistral 5 models), pick the closest in price to the model it
replaces, prefer EU and less-used vendors, and keep every rule in
``scripts/validate_presets.check_preset``. A depth-first search backtracks
when a group rule (bloc spread, lab diversity, synthesis vs scoring) fails.

Usage:
  python scripts/gen_western_presets.py          # write the file
  python scripts/gen_western_presets.py --check  # exit 1 if it would change
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from validate_presets import check_preset, target_temperature  # noqa: E402

from reasoner.core.model_policy import WESTERN_BLOCS, WESTERN_TAG  # noqa: E402
from reasoner.core.ports.model_registry_port import set_model_registry_port  # noqa: E402
from reasoner.domain.preset_core import PipelinePreset, western_variant  # noqa: E402
from reasoner.domain.preset_registry import _REGISTRY as PRESETS  # noqa: E402
from reasoner.domain.pricing import blended_usd_per_mtok, fallback_within_budget  # noqa: E402
from reasoner.infrastructure.llm.pricing_resolver import get_pricing  # noqa: E402
from reasoner.infrastructure.llm.registry import _REGISTRY as MODELS  # noqa: E402
from reasoner.infrastructure.llm.registry import (  # noqa: E402
    DEPRECATED_ALIASES,
    RegistryAdapter,
    _vendor_of,
    bloc_of,
    may_fill_tuned_role,
    resolved_model_of,
)

set_model_registry_port(RegistryAdapter())  # get_pricing reads the registry through the port

OUT = ROOT / "src" / "reasoner" / "domain" / "preset_registry_western.py"

# The model each role runs on, by tier, chosen on evidence
# (docs/model-capability-per-phase-2027-01.md). The price search below only fills
# roles these tables do not name.
TIER_MODELS: dict[str, dict[str, str]] = {
    "budget": {
        "synthesis": "muse-ember-1.1",
        "primary_id": "mistral-5-flash",
        "scoring": "mistral-5-nano",
        "systemic": "gpt-6-luna",
        "fusion": "nemotron-3.5-lightning",
        "meta_evaluator": "inkling-2-mini",
        "stress_testing": "grok-4.3",
        "verifier": "inkling-2-small",
        "writing_draft": "claude-sonnet-5.6",
        "writing_assemble": "inkling-2-small",
        "article_sot_skeleton": "gpt-6-luna",
        "article_critic": "mistral-5-flash",
        "article_revise": "grok-4.3",
        "article_humanize": "claude-haiku-5.5",
        "article_verifier": "mistral-5-nano",
        "primary": "inkling-2-mini",
        "constructive": "gemini-3.5-flash-lite",
        "destructive": "mistral-5-flash",
        "brainstorm_cluster": "claude-haiku-5.5",
        "brainstorm_develop": "gemini-3.5-flash-lite",
        "coding_assemble": "gpt-6-luna",
        "coding_review": "grok-4.3",
        "coding_spec": "claude-haiku-5.5",
        "coding_tests": "gemini-3.5-flash-lite",
        "cove_answer": "claude-haiku-5.5",
        "cove_revise": "gemini-3.5-flash-lite",
        "cove_verify": "gpt-6-luna",
        "expert_1": "gemini-3.5-flash-lite",
        "expert_2": "grok-4.3",
        "expert_3": "mistral-5-flash",
        "expert_4": "nemotron-3-ultra",
        "generator_1": "gemini-3.5-flash-lite",
        "generator_2": "mistral-5-flash",
        "generator_3": "gpt-6-luna",
        "critic_1": "grok-4.3",
        "critic_2": "gpt-oss-120b",
        "critic_3": "mistral-5-nano",
        "minimalist": "mistral-5-flash",
        "perspective_cot": "gpt-oss-20b",
        "perspective_analysis": "gpt-oss-120b",
        "sd_adapt": "claude-haiku-5.5",
        "sd_implement": "gemini-3.5-flash-lite",
        "sd_select": "gpt-6-luna",
        "tot_backtrack": "claude-haiku-5.5",
        "tot_decompose": "gemini-3.5-flash-lite",
        "tot_evaluate": "gpt-6-luna",
        "writing_outline": "claude-haiku-5.5",
    },
    "premium": {
        "synthesis": "gemini-helium",
        "primary_id": "claude-sonnet-5.6",
        "scoring": "mistral-5-nano",
        "systemic": "grok-4.6",
        "deep_read": "gemini-4-hydrogen",
        "fusion": "muse-ember-1.1",
        "meta_evaluator": "inkling-2-small",
        "stress_testing": "gemini-3.8-flash",
        "verifier": "grok-4.7",
        "writing_draft": "claude-sonnet-5.6",
        "writing_outline": "gpt-6.1-terra",
        "article_sot_skeleton": "muse-spark-1.3",
        "article_critic": "mistral-5-flash",
        "article_revise": "grok-4.7",
        "article_humanize": "gemini-4-hydrogen",
        "article_verifier": "mistral-5-nano",
        "writing_assemble": "gemini-3.8-flash",
        "primary": "muse-ember-1.1",
        "constructive": "gpt-6.2-sol",
        "destructive": "mistral-5-flash",
        "brainstorm_cluster": "gpt-6.2-sol",
        "brainstorm_develop": "mistral-5-flash",
        "coding_assemble": "gpt-6.1-terra",
        "coding_review": "gpt-6.2-sol",
        "coding_spec": "gemini-4-hydrogen",
        "coding_tests": "mistral-5-flash",
        "cove_answer": "gpt-6.2-sol",
        "cove_revise": "mistral-5-flash",
        "cove_verify": "muse-spark-1.3",
        "expert_1": "muse-spark-1.3",
        "expert_2": "gemini-3.5-flash-lite",
        "expert_3": "grok-4.3",
        "expert_4": "mistral-5-flash",
        "generator_1": "gpt-6.2-sol",
        "generator_2": "muse-spark-1.3",
        "generator_3": "mistral-5-flash",
        "critic_1": "gemini-3.8-flash",
        "critic_2": "gpt-6.1-terra",
        "critic_3": "mistral-5-nano",
        "minimalist": "mistral-5-flash",
        "perspective_cot": "gpt-6.1-terra",
        "perspective_analysis": "gemini-3.8-flash",
        "sd_adapt": "gpt-6.2-sol",
        "sd_implement": "mistral-5-flash",
        "sd_select": "muse-spark-1.3",
        "tot_backtrack": "gpt-6.2-sol",
        "tot_decompose": "mistral-5-flash",
        "tot_evaluate": "muse-spark-1.3",
    },
}

# Where a preset cannot use its tier's model: {western_id: {slot: alias}}.
# The two jury presets keep an older Mistral scorer: their two panels already use both
# Mistral 5 models, no model may fill two roles, and the jury flow never calls scoring.
OVERRIDES: dict[str, dict[str, str]] = {
    "analogical-western-budget": {
        "stress_testing": "gemini-3.5-flash-lite",
    },
    "analogical-western-premium": {
        "meta_evaluator": "muse-spark-1.3",
    },
    "article-western-budget": {
        "primary_id": "gemini-3.5-flash-lite",
    },
    "article-western-premium": {
        "primary_id": "gpt-6.2-sol",
        "fusion": "grok-4.6",
    },
    "bayesian-western-budget": {
        "primary_id": "claude-haiku-5.5",
    },
    "brainstorming-western-premium": {
        "meta_evaluator": "muse-spark-1.3",
    },
    "coding-western-budget": {
        "stress_testing": "gpt-oss-120b",
    },
    "coding-western-premium": {
        "deep_read": "gemini-3.8-flash",
        "meta_evaluator": "inkling-2-small",
        "stress_testing": "grok-4.6",
        "coding_assemble": "mistral-5-flash",
        "coding_tests": "muse-spark-1.3",
    },
    "debate-western-budget": {
        "primary_id": "claude-haiku-5.5",
    },
    "debate-western-premium": {
        "systemic": "muse-spark-1.3",
    },
    "delphi-western-budget": {
        "primary_id": "claude-haiku-5.5",
        "stress_testing": "gpt-oss-120b",
    },
    "dialectical-western-budget": {
        "primary_id": "claude-haiku-5.5",
    },
    "iterative-critique-western-budget": {
        "primary_id": "claude-haiku-5.5",
        "expert_2": "mistral-5-flash",
    },
    "iterative-critique-western-premium": {
        "expert_1": "gpt-6.2-sol",
        "expert_2": "mistral-5-flash",
        "meta_evaluator": "muse-spark-1.3",
    },
    "jury-western-budget": {
        "primary_id": "claude-haiku-5.5",
        "scoring": "mistral-small-2603",
        "stress_testing": "nemotron-3-ultra",
    },
    "jury-western-premium": {
        "scoring": "mistral-medium-3-5",
        "stress_testing": "grok-4.6",
    },
    "multi-perspective-ultra-western-budget": {
        "primary_id": "claude-haiku-5.5",
        "destructive": "grok-4.3",
        "stress_testing": "nemotron-3-ultra",
    },
    "multi-perspective-western-budget": {
        "primary_id": "claude-haiku-5.5",
        "destructive": "grok-4.3",
        "stress_testing": "nemotron-3-ultra",
    },
    "multi-perspective-western-premium": {
        "destructive": "muse-spark-1.3",
        "stress_testing": "nemotron-3-ultra",
    },
    "pot-western-budget": {
        "stress_testing": "gemini-3.5-flash-lite",
    },
    "pot-western-premium": {
        "meta_evaluator": "muse-spark-1.3",
    },
    "pre-mortem-western-budget": {
        "destructive": "gemini-3.5-flash-lite",
    },
    "pre-mortem-western-premium": {
        "destructive": "muse-spark-1.3",
    },
    "research-western-budget": {
        "stress_testing": "gemini-3.5-flash-lite",
    },
    "research-western-premium": {
        "meta_evaluator": "muse-spark-1.3",
    },
    "scientific-western-budget": {
        "stress_testing": "gemini-3.5-flash-lite",
    },
    "scientific-western-premium": {
        "meta_evaluator": "muse-spark-1.3",
    },
    "self-refine-western-budget": {
        "primary_id": "claude-haiku-5.5",
        "expert_1": "mistral-5-flash",
    },
    "self-refine-western-premium": {
        "expert_1": "mistral-5-flash",
    },
    "socratic-western-budget": {
        "primary_id": "claude-haiku-5.5",
    },
    "sot-western-budget": {
        "stress_testing": "gemini-3.5-flash-lite",
    },
    "sot-western-premium": {
        "meta_evaluator": "muse-spark-1.3",
    },
    "writing-western-budget": {
        "writing_assemble": "gemini-3.5-flash-lite",
        "primary": "gpt-6-luna",
    },
    "writing-western-premium": {
        "writing_assemble": "gpt-6.2-sol",
        "writing_outline": "gemini-4-hydrogen",
        "fusion": "mistral-5-flash",
    },
    "delphi-western-premium": {
        "synthesis": "muse-spark-1.3",
        "expert_1": "grok-4.3",
        "expert_2": "gemini-3.5-flash-lite",
        "expert_3": "nemotron-3-ultra",
        "expert_4": "mistral-5-flash",
        "meta_evaluator": "inkling-2-small",
    },
}

# Whole chains, where swapping link by link would lead with the wrong model.
CASCADES: dict[str, dict[str, list[str]]] = {
    "coding-western-budget": {
        "coding_generate": [
            "mistral-5-flash", "claude-haiku-5.5", "gemini-3.5-flash-lite", "gpt-6-luna",
        ],
        "coding_review": [
            "grok-4.3", "claude-haiku-5.5", "gemini-3.5-flash-lite", "mistral-5-nano",
        ],
    },
}

# Search-grounded models are kept where a base preset put them, never used as
# a stand-in for a plain chat model.
# inkling-2-small stays in the synthesis slots the base presets give it: it always
# reasons, and its low price would otherwise win slots it was never tried in.
_NO_SUBSTITUTE_PREFIXES = ("sonar", "inkling-2-small")
_MAX_LEAVES = 50_000


def _is_image(alias: str) -> bool:
    return bool(MODELS[alias].get("extra_body", {}).get("include_images"))


def _price(alias: str) -> float:
    e = MODELS[alias]
    return max(float(e.get("price_in", 0)) + float(e.get("price_out", 0)), 0.01)


def _western(alias: str | None) -> bool:
    return bool(alias) and bloc_of(alias) in WESTERN_BLOCS


def _base_presets() -> dict[str, dict]:
    return {pid: p for pid, p in PRESETS.items() if WESTERN_TAG not in p.get("tags", [])}


def _pool() -> list[str]:
    seen: set[str] = set()
    for p in _base_presets().values():
        seen.add(p["primary_id"])
        seen.update(p.get("routing", {}).values())
        seen.update(p.get("fallback_routing", {}).values())
        for chain in p.get("cascading_routing", {}).values():
            seen.update(chain)
    seen.update(a for a in MODELS if a.startswith("mistral-5-"))  # only the latest EU models
    return sorted(
        a for a in seen
        if a in MODELS and a not in DEPRECATED_ALIASES and _western(a)
        and not a.startswith(_NO_SUBSTITUTE_PREFIXES)
        and MODELS[a].get("env") in (None, "OPENROUTER_API_KEY")
        and not MODELS[a].get("is_local")
    )


POOL = _pool()


def _ranked(original: str, role: str, vendor_use: dict[str, int]) -> list[str]:
    """Western candidates for one slot, best first."""
    image = _is_image(original)
    target = target_temperature(role)
    need_temp = target is not None and target < 0.7
    base = _price(original)

    def key(a: str) -> tuple[float, str]:
        score = abs(math.log(_price(a) / base))
        score -= 0.5 if bloc_of(a) == "EU" else 0.0
        score += 0.4 * vendor_use.get(_vendor_of(a), 0)
        return (score, a)

    cands = [
        a for a in POOL
        if _is_image(a) == image and (not need_temp or may_fill_tuned_role(a))
    ]
    return sorted(cands, key=key)


def _build(pid: str, base: dict) -> dict:
    wid = western_variant(pid)
    preset = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
              for k, v in base.items()}
    preset["tags"] = [*base.get("tags", []), WESTERN_TAG]

    tier = TIER_MODELS["premium" if wid.endswith("premium") else "budget"]
    slots_here = {"primary_id", *preset["routing"]}
    chosen = {**tier, **OVERRIDES.get(wid, {})}
    for slot, alias in chosen.items():
        if slot not in slots_here:
            continue
        if slot == "primary_id":
            preset["primary_id"] = alias
        else:
            preset["routing"][slot] = alias

    # Slots that need a Western model; "primary_id" counts as a slot.
    slots = [("primary_id", preset["primary_id"])] + list(preset.get("routing", {}).items())
    todo = [(s, m) for s, m in slots if not _western(m)]
    fixed = [m for s, m in slots if _western(m)]

    vendor_use: dict[str, int] = {}
    for m in fixed:
        vendor_use[_vendor_of(m)] = vendor_use.get(_vendor_of(m), 0) + 1
    used = {resolved_model_of(m) for m in fixed}

    def assign(slot: str, alias: str) -> None:
        if slot == "primary_id":
            preset["primary_id"] = alias
        else:
            preset["routing"][slot] = alias

    leaves = 0

    def dfs(i: int) -> bool:
        nonlocal leaves
        if i == len(todo):
            leaves += 1
            if leaves > _MAX_LEAVES:
                raise RuntimeError(f"{wid}: search exhausted {_MAX_LEAVES} leaves")
            return not check_preset(PipelinePreset(**preset, id=wid))
        slot, original = todo[i]
        for cand in _ranked(original, slot, vendor_use)[:8]:
            served = resolved_model_of(cand)
            if served in used:
                continue
            used.add(served)
            v = _vendor_of(cand)
            vendor_use[v] = vendor_use.get(v, 0) + 1
            assign(slot, cand)
            if dfs(i + 1):
                return True
            used.discard(served)
            vendor_use[v] -= 1
        return False

    if not dfs(0):
        raise RuntimeError(f"{wid}: no Western assignment satisfies check_preset")

    def within(model: str, fallback: str) -> bool:
        return fallback_within_budget(
            blended_usd_per_mtok(get_pricing(model)), blended_usd_per_mtok(get_pricing(fallback))
        )

    # Fallbacks: Western, within the router's price limit, and never the model the
    # role already runs on. A
    # self-refine grader also falls back off its own lab and off synthesis's,
    # so the final voice never comes from the lab that scored the answer.
    # Not every role: a Perplexity search role must fall back to Perplexity.
    def ok(role: str, alias: str) -> bool:
        runs_on = preset["routing"].get(role, preset["primary_id"])
        if resolved_model_of(alias) == resolved_model_of(runs_on) or not within(runs_on, alias):
            return False
        if preset["method"] != "self-refine" or role == "synthesis":
            return True
        return _vendor_of(alias) not in {_vendor_of(runs_on),
                                         _vendor_of(preset["routing"]["synthesis"])}

    fallbacks = dict(preset.get("fallback_routing", {}))
    for role, model in list(fallbacks.items()):
        if _western(model) and ok(role, model):
            continue
        fallbacks[role] = next(a for a in _ranked(model, role, {}) if ok(role, a))

    # A role with no fallback retries on the primary; when that costs more than
    # the router allows (tests/test_preset_fallback_budget.py), name one.
    for role, model in preset["routing"].items():
        if model == preset["primary_id"] or role in fallbacks:
            continue
        if within(model, preset["primary_id"]):
            continue
        fallbacks[role] = next(
            a for a in _ranked(model, role, {})
            if resolved_model_of(a) != resolved_model_of(model) and within(model, a)
        )
    if fallbacks:
        preset["fallback_routing"] = fallbacks

    # Cascades: swap non-Western links, drop duplicates, keep order.
    for role, chain in preset.get("cascading_routing", {}).items():
        if role in CASCADES.get(wid, {}):
            preset["cascading_routing"][role] = list(CASCADES[wid][role])
            continue
        out: list[str] = []
        for model in chain:
            pick = model if _western(model) else next(
                a for a in _ranked(model, role, {}) if a not in out
            )
            if pick not in out:
                out.append(pick)
        preset["cascading_routing"][role] = out

    return preset


def _literal(value: object, level: int = 0) -> str:
    """Python literal with flat 4-space nesting, so lines stay under 100 chars."""
    pad, end = "    " * (level + 1), "    " * level
    if isinstance(value, dict) and value:
        items = "".join(f"{pad}{k!r}: {_literal(v, level + 1)},\n" for k, v in value.items())
        return "{\n" + items + end + "}"
    if isinstance(value, list) and len(repr(value)) > 60:
        return "[\n" + "".join(f"{pad}{_literal(v, level + 1)},\n" for v in value) + end + "]"
    return repr(value)


def render() -> str:
    western = {western_variant(pid): _build(pid, p) for pid, p in sorted(_base_presets().items())}
    body = _literal(western)
    return (
        '"""Western-only presets (US/EU models only). GENERATED, do not edit.\n\n'
        "Regenerate with ``python scripts/gen_western_presets.py``; hand fixes go in\n"
        "that script's OVERRIDES. tests/unit/test_preset_western.py checks drift.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        f"WESTERN_PRESETS: dict[str, dict] = {body}\n"
    )


def main() -> int:
    text = render()
    if "--check" in sys.argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != text:
            print(f"{OUT.relative_to(ROOT)} is stale: run scripts/gen_western_presets.py")
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
