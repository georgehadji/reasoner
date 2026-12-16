"""Shared augmentation pre-processing for article and writing flows.

When a question is detected as deep/abstract, runs debate + iterative critique
in parallel before the main pipeline phases, storing enriched context in
state.writing_state["pre_research_insights"].

The result cache below is L1 (in-process) only: per-worker, not shared across
uvicorn workers or restarts. That's an accepted limitation of an in-memory
cache, not an oversight.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._shared import _wrap_user_input

logger = logging.getLogger(__name__)

# ── Augmentation result cache (L1: in-memory LRU) ─────────────────────

_aug_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()


def _make_cache_key(problem: str, methods: list[str], owner: str = "") -> str:
    """Derive a stable cache key from the owner, problem text and methods run.

    Methods are in the key so a budget tier's (smaller) result is never
    replayed to a premium run; the owner, so one user's research is never
    served to another.
    """
    material = owner + "\0" + problem.strip().lower() + "\0" + ",".join(sorted(methods))
    return hashlib.sha256(material.encode()).hexdigest()


def _owner(state: PipelineState) -> str:
    """The tenant the LLM response cache keys on, for the same isolation."""
    return getattr(state, "billing_subject", "") or state.conversation_id or ""


def _marker_dir(owner: str) -> Path:
    """One empty file per entry, under the owner's folder in the run-cache volume.

    Memory is per worker, so an erase cannot reach the other workers' dicts; it
    deletes this folder instead, and a hit only counts while its marker exists
    (the run cache's rule, api/cache.py).
    """
    from reasoner.core.settings import settings
    root = Path(settings.RUN_CACHE_DIR or Path(__file__).parents[2] / "cache")
    return root / "augmentation" / hashlib.sha256(owner.encode()).hexdigest()[:16]


def _cacheable(owner: str) -> bool:
    """Anonymous callers share one owner, so only cache them when sharing is on."""
    from reasoner.core.settings import settings
    return settings.AUGMENTATION_CACHE_ENABLED and bool(owner or settings.CACHE_SHARE_ANONYMOUS)


def _forget(key: str) -> None:
    entry = _aug_cache.pop(key, None)
    if entry is not None:
        (_marker_dir(entry["_owner"]) / key).unlink(missing_ok=True)


def erase_owner_augmentations(owner: str) -> int:
    """Drop *owner*'s cached research (account erasure), in every worker."""
    keys = [k for k, e in _aug_cache.items() if e.get("_owner") == owner]
    for k in keys:
        del _aug_cache[k]
    shutil.rmtree(_marker_dir(owner), ignore_errors=True)
    return len(keys)


def _get_cached(problem: str, methods: list[str], owner: str = "") -> dict[str, Any] | None:
    """Check L1 cache for a prior augmentation result.

    Returns None on miss, or the cached insights dict on hit.
    """
    if not _cacheable(owner):
        return None
    from reasoner.core.settings import settings
    key = _make_cache_key(problem, methods, owner)
    entry = _aug_cache.get(key)
    if entry is None:
        return None
    age = time.time() - entry["_ts"]
    if age >= settings.AUGMENTATION_CACHE_TTL_SECONDS or not (_marker_dir(owner) / key).exists():
        _forget(key)
        logger.debug("Augmentation L1 cache expired or erased for %s…", key[:16])
        return None
    _aug_cache.move_to_end(key)  # LRU bump
    logger.debug("Augmentation L1 cache hit for %s… (age=%.0fs)", key[:16], age)
    return entry


def _set_cache(
    problem: str, methods: list[str], insights: dict[str, str], summary: str, owner: str = "",
) -> None:
    """Store augmentation results in the L1 cache.

    Busted on follow-up turns by the caller (turn_number > 1 skips cache entirely).
    """
    if not _cacheable(owner):
        return
    from reasoner.core.settings import settings
    key = _make_cache_key(problem, methods, owner)
    try:
        folder = _marker_dir(owner)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / key).touch()
    except OSError:
        logger.warning("Augmentation cache marker not written; not caching", exc_info=True)
        return
    _aug_cache[key] = {
        "insights": insights, "summary": summary, "_ts": time.time(), "_owner": owner,
    }
    while len(_aug_cache) > settings.AUGMENTATION_CACHE_MAX_ENTRIES:
        _forget(next(iter(_aug_cache)))
    logger.debug("Augmentation L1 cache stored for %s… (%d entries)", key[:16], len(_aug_cache))

# ── Depth detection: regex-based heuristic for deep/abstract questions ──
# Matches questions that are philosophical, abstract, definitional, or ethically
# complex. These benefit from pre-processing (debate, critique, multi-perspective)
# before drafting.

_DEEP_QUESTION_PATTERNS: list[re.Pattern[str]] = [
    # Greek patterns
    re.compile(r"\b(τι\s+(\S+\s+)?είναι|ποια\s+είναι\s+η\s+έννοια|ορίστε|ορισμός\s+του|φύση\s+(του|της)|υπόσταση\s+του)\b", re.I),
    re.compile(r"\b(φιλοσοφία|ηθική|αισθητική|οντολογία|επιστημολογία|μεταφυσική|υπαρξισμός)\b", re.I),
    re.compile(r"\b(νοήματος\s+της\s+ζωής|συνείδηση|ελεύθερη\s+βούληση|δικαιοσύνη|αλήθεια|ομορφιά)\b", re.I),
    # English patterns
    re.compile(r"\b(what\s+is\s+(the\s+)?(meaning|nature|essence|definition|purpose|concept)\s+of)\b", re.I),
    re.compile(r"\b(what\s+(exactly\s+)?is\s+(art|love|beauty|truth|justice|consciousness|reality|knowledge|time|god|freedom|morality|happiness|wisdom|existence))\b", re.I),
    re.compile(r"\b(philosophy|ethics|aesthetics|ontology|epistemology|metaphysics|existentialism)\b", re.I),
    re.compile(r"\b(meaning\s+of\s+life|consciousness|free\s+will|justice|truth|beauty)\b", re.I),
    re.compile(r"\b(is\s+there\s+(a|such\s+thing\s+as)|can\s+we\s+(ever|truly|really))\b", re.I),
    # Cross-language abstract markers
    re.compile(r"\b(ορίζεται|ορισμός|έννοια|υπόσταση|συνείδηση|ύπαρξη)\b", re.I),
]

# Default augmentation methods for deep questions
DEFAULT_AUGMENTATION_METHODS = ["debate", "iterative_critique"]

# ── Augmentation prompts ──────────────────────────────────────────────

_AUGMENTATION_DEBATE_SYSTEM = (
    "You are a debate analyst. Given a question, produce a structured pro/con analysis "
    "with 3-4 arguments on each side, then a brief synthesis that identifies the key "
    "tensions and insights. Output in Greek if the question is in Greek, otherwise English. "
    "Keep it under 800 words. Focus on depth, not breadth."
)

_AUGMENTATION_CRITIQUE_SYSTEM = (
    "You are an adversarial critic. Given a question, generate a preliminary answer, "
    "then critique it mercilessly — identify hidden assumptions, logical gaps, missing "
    "perspectives, and weak evidence. Then produce a refined version. "
    "Output in Greek if the question is in Greek, otherwise English. "
    "Keep it under 800 words. Be intellectually honest: the goal is better understanding."
)

_AUGMENTATION_MULTI_PERSPECTIVE_SYSTEM = (
    "You are a multi-perspective analyst. Given a question, produce 3-4 distinct "
    "viewpoints from different traditions or frameworks (e.g., philosophical, scientific, "
    "cultural, historical). Each viewpoint should be internally coherent, even if they "
    "contradict each other. Then identify what each perspective reveals that the others miss. "
    "Output in Greek if the question is in Greek, otherwise English. "
    "Keep it under 800 words."
)

_AUGMENTATION_JURY_SYSTEM = (
    "You are a jury of experts from different disciplines evaluating a question. "
    "Produce a weighted panel analysis: 3-4 expert voices (e.g., philosopher, scientist, "
    "artist, historian) each giving their best answer, with confidence scores and reasoning. "
    "Then provide a weighted synthesis. "
    "Output in Greek if the question is in Greek, otherwise English. "
    "Keep it under 800 words."
)

_AUGMENTATION_SOCRATIC_SYSTEM = (
    "You are a Socratic examiner. Given a question, produce a chain of 5-7 "
    "progressively deeper follow-up questions that expose the hidden assumptions, "
    "unexamined premises, and definitional ambiguities in the original question. "
    "Each question should force a re-examination of what was taken for granted. "
    "Do NOT answer any of the questions — your job is only to excavate assumptions "
    "by asking the right questions. End with a brief (2-3 sentence) summary of the "
    "key assumptions you uncovered. "
    "Output in Greek if the question is in Greek, otherwise English. "
    "Keep it under 800 words."
)

AUGMENTATION_PROMPTS: dict[str, str] = {
    "debate": _AUGMENTATION_DEBATE_SYSTEM,
    "iterative_critique": _AUGMENTATION_CRITIQUE_SYSTEM,
    "multi_perspective": _AUGMENTATION_MULTI_PERSPECTIVE_SYSTEM,
    "jury": _AUGMENTATION_JURY_SYSTEM,
    "socratic": _AUGMENTATION_SOCRATIC_SYSTEM,
}

AUGMENTATION_ROLES: dict[str, str] = {
    "debate": "primary",
    "iterative_critique": "primary",
    "multi_perspective": "primary",
    "jury": "primary",
    "socratic": "primary",
}


def is_deep_question(problem: str) -> bool:
    """Check if a problem is a deep/abstract question using regex heuristics."""
    return any(p.search(problem) for p in _DEEP_QUESTION_PATTERNS)


_DEPTH_CONFIRM_SYSTEM = (
    "You are a routing classifier. Your only job is to answer YES or NO: "
    "Is the user's question fundamentally philosophical, abstract, or definitional "
    "(requiring multi-perspective reasoning) rather than a simple factual or "
    "practical question? Answer with exactly one word: YES or NO."
)


async def confirm_depth(problem: str, call_llm, log, state: PipelineState) -> bool:
    """LLM-based depth confirmation — filters regex false positives.

    Only called when AUGMENTATION_LLM_CONFIRM=true and the regex heuristic
    flagged the question as deep. Makes one small LLM call to confirm.
    Returns True if the LLM confirms the question is deep.
    """
    try:
        raw, _meta = await call_llm(
            role="primary",
            system_prompt=_DEPTH_CONFIRM_SYSTEM,
            user_prompt=_wrap_user_input(problem),
            state=state,
            phase_key="augment_depth_confirm",
            max_tokens=8,
            temperature=0.0,
        )
        result = raw.strip().upper()
        is_confirmed = result.startswith("YES")
        log("AUGMENT", f"LLM depth confirmation: {'YES' if is_confirmed else 'NO'} (raw: {result[:50]})", state)
        return is_confirmed
    except Exception as exc:
        # Deliberate fail-open: this is a quality filter refining the regex
        # heuristic, not a safety gate — on failure, trust the regex verdict
        # rather than silently dropping augmentation for an unrelated error.
        logger.warning("LLM depth confirmation failed: %s. Falling back to regex result.", exc)
        return True


async def run_augmentation(
    state: PipelineState,
    call_llm,
    log,
) -> None:
    """Run pre-processing augmentation methods before the main pipeline phases.

    Uses regex-based heuristic to detect deep/abstract questions, then runs
    debate + iterative critique in parallel. Stores combined insights in
    state.writing_state["pre_research_insights"].

    Args:
        state: Current pipeline state.
        call_llm: Async callable with signature (role, system_prompt, user_prompt,
                  state, phase_key, **kwargs) -> tuple[str, dict].
        log: Callable with signature (phase, message, state) -> None.
    """
    if not is_deep_question(state.problem):
        return

    from reasoner.core.settings import settings
    if not settings.AUGMENTATION_ENABLED:
        log("AUGMENT", "Augmentation disabled via AUGMENTATION_ENABLED=false", state)
        return

    # ── Resolve methods before anything billable ──
    # None = no preference (tests, direct construction) → default pair.
    # []   = explicit "no augmentation" (budget tier) → must not fall back,
    #        that's the entire point of the tier — skip before spending a cent.
    configured = state.meta.augmentation_methods
    methods = DEFAULT_AUGMENTATION_METHODS if configured is None else configured
    if not methods:
        log("AUGMENT", "No augmentation methods configured for this tier — skipping", state)
        return

    # ── Cache check: skip LLM calls on repeated deep questions ──
    # Only cache first-turn questions; follow-up turns have different context.
    # Checked before the (billable) LLM depth confirmation below — a cached
    # entry was already depth-confirmed when it was stored.
    is_first_turn = getattr(state, "turn_number", 1) <= 1
    if is_first_turn and settings.AUGMENTATION_CACHE_ENABLED:
        if cached := _get_cached(state.problem, methods, _owner(state)):
            state.writing_state["pre_research_insights"] = cached["insights"]
            state.writing_state["pre_research_summary"] = cached["summary"]
            log("AUGMENT", "Cache hit — reused prior augmentation results", state)
            return

    # ── Optional LLM depth confirmation (premium-tier quality filter) ──
    if settings.AUGMENTATION_LLM_CONFIRM:
        if not await confirm_depth(state.problem, call_llm, log, state):
            log("AUGMENT", "LLM depth confirmation rejected — skipping augmentation", state)
            return

    log("AUGMENT", f"Running pre-processing: {', '.join(methods)}", state)

    async def _run_one(method: str) -> tuple[str, str]:
        system = AUGMENTATION_PROMPTS.get(method, _AUGMENTATION_DEBATE_SYSTEM)
        role = AUGMENTATION_ROLES.get(method, "primary")
        try:
            raw, _meta = await call_llm(
                role=role,
                system_prompt=system,
                user_prompt=_wrap_user_input(state.problem),
                state=state,
                phase_key=f"augment_{method}",
                max_tokens=2048,
                temperature=0.7,
            )
            return method, raw
        except Exception as exc:
            logger.warning("Augmentation method '%s' failed: %s", method, exc)
            # Exception type only: the message can carry provider internals.
            return method, f"[Failed: {type(exc).__name__}]"

    # Run augmentation methods in parallel
    tasks = [_run_one(m) for m in methods]
    results = await asyncio.gather(*tasks)

    # Store results
    insights: dict[str, str] = {}
    for method, content in results:
        insights[method] = content

    state.writing_state["pre_research_insights"] = insights

    # Build a combined summary for injection into pipeline phases
    summary_parts = []
    for method, content in insights.items():
        if content and not content.startswith("[Failed"):
            truncated = content[:600] + ("..." if len(content) > 600 else "")
            summary_parts.append(f"### {method.upper()} FINDINGS\n{truncated}")
    state.writing_state["pre_research_summary"] = "\n\n".join(summary_parts)

    # ── Cache the results for future identical questions ──
    # Only a full result: caching a failed method skipped it for this question
    # for a whole TTL after one provider blip.
    if is_first_turn and len(summary_parts) == len(methods):
        _set_cache(
            state.problem, methods, insights, state.writing_state["pre_research_summary"],
            _owner(state),
        )

    log(
        "AUGMENT",
        f"Pre-processing complete: {len(insights)} methods, "
        f"{sum(len(v) for v in insights.values())} total chars",
        state,
    )


def get_tier_augmentation_methods(tier: str) -> list[str]:
    """Return augmentation methods appropriate for a pricing tier.

    Budget  → no augmentation (cost-sensitive)
    Premium → debate + iterative critique + jury + socratic
    Default → debate only (single extra call)
    """
    if tier == "budget":
        return []
    if tier == "premium":
        return ["debate", "iterative_critique", "jury", "socratic"]
    return ["debate"]
