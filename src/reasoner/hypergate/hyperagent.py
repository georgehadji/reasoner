"""
HyperGateAgent — orchestrates 5 focused sub-agents in parallel (Phase 1) and
synthesises their results into a GateDecision without an extra LLM call.

When Phase-1 signals conflict or are all low-confidence, a TieBreakerSubAgent
runs as Phase 2 with the full HyperContext as input.

Drop-in replacement for GateAgent: same __init__ signature, same decide() output.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import Literal

from reasoner.core.constants import (
    HYPERGATE_AGENT_DEADLINE_SECONDS,
    HYPERGATE_AMBIGUOUS_FLOOR,
    HYPERGATE_DIRECT_THRESHOLD,
    HYPERGATE_METHOD_THRESHOLD,
    HYPERGATE_WEB_THRESHOLD,
    STAKES_MODEL_MIN_CONFIDENCE,
)
from reasoner.domain.stakes import StakesDomain, StakesProfile
from reasoner.hypergate import jev_router
from reasoner.hypergate.base_sub_agent import BaseSubAgent
from reasoner.hypergate.gate_agent import GateDecision
from reasoner.hypergate.models import HyperContext, SubAgentInput, SubAgentOutput
from reasoner.hypergate.stakes_patterns import match_stakes
from reasoner.hypergate.stakes_policy import apply_stakes_policy
from reasoner.hypergate.sub_agents import (
    ComplexityEstimatorSubAgent,
    DirectDetectorSubAgent,
    LanguageDetectorSubAgent,
    MethodClassifierSubAgent,
    StakesDetectorSubAgent,
    TieBreakerSubAgent,
    WebSearchDetectorSubAgent,
)
from reasoner.infrastructure.llm.router import ProviderRouter

# Fast-path patterns for pure creative-writing requests that should bypass the pipeline
# and go straight to direct answer (no search, no multi-phase reasoning).
# Deliberately excludes articles/essays/blog posts because those should route
# to the research-backed writing pipeline.
_CREATIVE_PATTERNS: list[re.Pattern[str]] = [
    # English — pure creative genres without topic indicators
    re.compile(r"\b(write|compose|draft|create|tell)\s+(me\s+)?(an?\s+)?(poem|story|narrative|letter|speech|script|joke|limerick|riddle)\b", re.I),
    re.compile(r"\b(tell\s+me\s+a\s+(story|joke)|make\s+up\s+a\s+(story|joke)|write\s+me\s+a\s+(poem|joke))\b", re.I),
    # Greek — pure creative genres
    re.compile(r"\b(γράψε|συνέθεσε|δημιούργησε|σχεδίασε|φτιάξε|πες)\s+(μου\s+)?(ένα\s+|μια\s+)?(ποίημα|ιστορία|λόγο|σενάριο|βιογραφικό|αφήγηση|ανέκδοτο|αινίγμα)\b", re.I),
    re.compile(r"\b(πες\s+μου|φτιάξε\s+μου|γράψε\s+μου)\s+(μια\s+)?(ιστορία|αφήγηση|ανέκδοτο)\b", re.I),
]

# Fast-path patterns for clearly real-time queries that require a live web search.
# Checked before factual and writing patterns so temporal queries are never mislabeled.
_REALTIME_PATTERNS: list[re.Pattern[str]] = [
    # Price / market data with explicit temporal marker
    re.compile(r"\b(price|rate)\b.{0,30}\b(now|today|right now|currently|live)\b", re.I),
    re.compile(r"\b(now|today|right now|currently|live)\b.{0,30}\b(price|rate)\b", re.I),
    # Not "value"/"cost": "current value of a bond" is finance maths (FLOW-5).
    re.compile(r"\b(current|live|real.?time)\s+(price|rate|exchange rate)\b", re.I),
    # News and recent events
    re.compile(r"\b(latest|breaking|today'?s?|current)\s+(news|headline|update|development)\b", re.I),
    re.compile(r"\bnews\b.{0,20}\b(today|right now|latest|breaking)\b", re.I),
    re.compile(r"\blatest\b.{0,50}\b(release|launch|update|announcement|version)\b", re.I),
    # Weather
    re.compile(r"\b(weather|temperature|forecast)\b.{0,25}\b(today|now|right now|this week|tomorrow)\b", re.I),
    re.compile(r"\b(today'?s?|current|live)\s+weather\b", re.I),
    # Sports live scores
    re.compile(r"\b(live|current)\s+(score|match|game|result|standings?)\b", re.I),
    re.compile(r"\b(score|result)\b.{0,20}\b(live|now|today)\b", re.I),
    # Greek
    re.compile(r"\b(τελευταία|πρόσφατη?|σημερινή)\s+(είδηση|νέα|τιμή|ανακοίνωση)\b", re.I),
    re.compile(r"\b(τρέχουσα|ζωντανή)\s+(τιμή|αποτέλεσμα)\b", re.I),
]

# Fast-path patterns for simple factual lookups that can be answered directly
# by a knowledge model (no web search or multi-phase reasoning needed).
_FACTUAL_PATTERNS: list[re.Pattern[str]] = [
    # Question words only at the start: "can you tell me what is wrong with
    # my plan" is not a lookup (FLOW-5). The noun phrases below can sit anywhere.
    re.compile(r"^\s*(what\s+is|who\s+is|where\s+is|when\s+is|how\s+many|define|explain)\s+(the\s+)?\w+", re.I),
    # Anchored too: "we need capital of 2M" and "we invented a battery" are not lookups.
    re.compile(
        r"^\s*((what|who|when|which|name)\b.*\b|(the\s+)?)(capital\s+of|president\s+of|invented)\s+\w+",
        re.I,
    ),
    re.compile(r"^\s*(τι\s+είναι|ποιο\s+είναι|ποιος\s+είναι|πού\s+είναι|πότε\s+είναι|πόσα|πόσες|πόσους|ορίζω|εξήγησε)\s+(το\s+|η\s+|ο\s+)?\w+", re.I),
    re.compile(
        r"^\s*(ποι\w+\b.*\b|(η\s+|ο\s+)?)(πρωτεύουσα\s+της|πρόεδρος\s+της|εφεύρε)\s+\w+", re.I
    ),
]

# A question about Reasoner itself. It holds nothing to reason about, so in the
# pipeline the perspectives analysed their own output-format rules instead.
# Anchored at both ends: "what can you do about my failing build" is a request.
_SELF_QUESTION = re.compile(
    r"^\s*(what\s+(can|could)\s+you\s+do|what\s+do\s+you\s+do|who\s+are\s+you|what\s+are\s+you"
    r"|how\s+(can|could)\s+you\s+help(\s+me)?"
    r"|τι\s+μπορείς\s+να\s+κάνεις|τι\s+κάνεις|ποιος\s+είσαι|τι\s+είσαι"
    r"|πώς\s+μπορείς\s+να\s+(με\s+)?βοηθήσεις)"
    r"(\s+(for\s+me|για\s+μένα))?\s*[?;.!]*\s*$",
    re.I,
)

# Advice and comparison words: "what is the best database" has no single
# fact to look up, so it never takes the factual fast path (FLOW-5).
_ADVICE_MARKER = re.compile(
    r"\b(best|better|worse|should|vs|versus|tradeoffs?|trade-offs?|compare|comparison"
    r"|recommend\w*|pros\s+and\s+cons|καλύτερ\w*|πρέπει|σύγκρι\w*)\b",
    re.I,
)

# A knowledge model's answer is frozen at its cutoff, so a factual question that
# names a time ("... right now", "currently", "latest") is never a safe direct
# answer. Such questions skip the factual fast path and are routed downstream.
_TEMPORAL_MARKER = re.compile(
    r"\b(now|today|tonight|yesterday|currently|current|latest|recent|recently|live"
    r"|this\s+(week|month|year)|τώρα|σήμερα|χθες|φέτος|τρέχ\w*|πρόσφατ\w*|τελευταί\w*)\b",
    re.I,
)
# "Who is the president of X?" names no time but asks who holds an office now,
# which the model can only answer as of its cutoff. Past tense ("who was the
# first president") is not matched and keeps the fast path.
_INCUMBENT_ROLE = re.compile(
    r"\b(who\s+is|who'?s)\s+(the\s+)?(president|prime\s+minister|premier|chancellor|ceo"
    r"|chair(man|woman|person)?|head|leader|king|queen|monarch|pope|governor|mayor"
    r"|coach|manager|owner|champion)\b"
    r"|\b(ποιος|ποια)\s+είναι\s+(ο\s+|η\s+)?(πρόεδρος|πρωθυπουργός|καγκελάριος"
    r"|διευθύνων|επικεφαλής|αρχηγός|ηγέτης|βασιλιάς|βασίλισσα|πάπας|δήμαρχος"
    r"|προπονητής|ιδιοκτήτης|πρωταθλητής)",
    re.I,
)

# Values that change by the day even when the question names no time ("what is
# the price of bitcoin?"). Never a direct answer; the sub-agents route them.
_LIVE_DATA = re.compile(
    r"\b(prices?|weather|forecast|stocks?|scores?|standings|followers|subscribers|news|market\s+cap"
    r"|(exchange|interest|inflation|mortgage|unemployment)\s+rates?"
    r"|btc|eth|bitcoin|ethereum|crypto\w*"
    r"|τιμ(ή|ές)|καιρ(ός|ό|ού)|ισοτιμί\w*|μετοχ\w*|νέα|κρυπτονομίσμα\w*)\b",
    re.I,
)

# The asker's own situation, or a request for analysis. One lookup phrase inside
# such a prompt ("our churn rate is now 5%") does not make it a lookup.
_NOT_A_LOOKUP = re.compile(
    r"\b(my|our|we|should|why|strateg(y|ies)|plan|improve|analy[sz]e|evaluate|assess"
    r"|μου|μας|γιατί|πρέπει|στρατηγικ\w*|ανάλυσ\w*|ανέλυσ\w*)\b",
    re.I,
)
# A longer prompt carries more than one live value to look up.
_REALTIME_MAX_CHARS = 100

# Abstract concept patterns that should NEVER be treated as simple factual lookups.
# When these concepts appear, the query needs multi-phase reasoning even if it looks
# like a simple "what is X?" question.
_DEEP_CONCEPT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b(art|beauty|truth|justice|consciousness|reality|knowledge|time|god|freedom|morality|happiness|wisdom|existence|love|ethics|meaning|purpose|soul|infinity|nothingness|being|becoming)\b", re.I),
    re.compile(r"\b(τέχνη|τέχνες|ομορφιά|αλήθεια|δικαιοσύνη|συνείδηση|πραγματικότητα|γνώση|ελευθερία|ηθική|ύπαρξη|αισθητική|οντολογία|νοήματος|θεός|ψυχή|άπειρο)\b", re.I),
]

# Research indicators — used to detect if a writing request is research-backed.
_RESEARCH_INDICATORS: list[re.Pattern[str]] = [
    re.compile(r"\b(research\s+(article|paper|essay)|informative\s+(article|essay)|academic\s+(article|essay))\b", re.I),
    re.compile(r"\b(with\s+(sources|citations|references)|based\s+on\s+(sources|research|data))\b", re.I),
    # No "about|on <word>" (or Greek "για την <word>"): nearly every question
    # has one, so the override kept any of them from a direct answer (FLOW-5).
    # Greek
    re.compile(r"\b(έρευνα|μελέτη|ενημερωτικό|με\s+πηγές|με\s+αναφορές)\b", re.I),
]

# Hard research indicators — if these appear with creative verbs, treat as research-backed
# (requires full pipeline with search, NOT creative fast-path).
_HARD_RESEARCH_INDICATORS: list[re.Pattern[str]] = [
    re.compile(r"\b(research\s+(article|paper|essay)|informative\s+(article|essay)|academic\s+(article|essay))\b", re.I),
    re.compile(r"\b(with\s+(sources|citations|references)|based\s+on\s+(sources|research|data))\b", re.I),
    # Greek
    re.compile(r"\b(έρευνα|μελέτη|ενημερωτικό|με\s+πηγές|με\s+αναφορές)\b", re.I),
]


# The document noun must end the clause or lead into its topic, so "write a
# report generator" and "create a paper trading bot" are not writing (FLOW-5).
# Up to three modifiers may precede it ("write a detailed 800-word article").
_WRITING_INTENT = re.compile(
    r"\b(write|draft|compose|create|prepare|produce)\s+(an?\s+|the\s+)?(?:[\w-]+\s+){0,3}?"
    r"(article|essay|blog\s+post|report|explainer|whitepaper|paper)s?"
    r"(?=\s+(about|on|for|regarding|covering|explaining)\b|\s*[.!?;:,]|\s*$)",
    re.I,
)

# Programming words: a writing request that names one is a coding task until
# the sub-agents say otherwise ("write a report on Q3 sales as a Python script").
_CODING_SIGNAL = re.compile(
    r"\b(code|script|function|class|program|cli|api|endpoint|bot|generator|parser"
    r"|template|regex|sql|html|css|python|javascript|typescript)\b",
    re.I,
)


# A method the user names outright ("use the iterative-critique method",
# "using the Bayesian approach") is the method that runs. The trailing noun is
# required, so everyday wording ("use research to back this", "should we
# debate this") never selects a pipeline.
_NAMED_METHODS: dict[str, str] = {
    "iterative_critique": r"iterative[\s-]+critique",
    "self_refine": r"self[\s-]+refine",
    "multi_perspective": r"multi[\s-]*perspective",
    "pre_mortem": r"pre[\s-]*mortem",
    "self_discover": r"self[\s-]+discover",
    "cove": r"cove|chain[\s-]+of[\s-]+verification",
    "sot": r"sot|skeleton[\s-]+of[\s-]+thoughts?",
    "tot": r"tot|tree[\s-]+of[\s-]+thoughts?",
    "pot": r"pot|program[\s-]+of[\s-]+thoughts?",
    "debate": r"debate",
    "scientific": r"scientific",
    "socratic": r"socratic",
    "research": r"research",
    "jury": r"jury",
    "bayesian": r"bayesian",
    "dialectical": r"dialectical",
    "analogical": r"analogical",
    "delphi": r"delphi",
    "brainstorming": r"brainstorming",
}
_NAMED_METHOD_RE = re.compile(
    r"\b(?:use|using|with|via|apply|applying|run|running|try|through)\s+"
    r"(?:the\s+|a\s+|an\s+)?(?P<name>"
    + "|".join(f"(?P<{key}>{alt})" for key, alt in _NAMED_METHODS.items())
    + r")\s+(?:method|approach|technique|framework|process|mode|reasoning)\b",
    re.I,
)


# Read against the clause before the verb: "don't use the debate method" refuses
# the method, "how do teachers use the Socratic method" and "why using the
# scientific method matters" ask about it. None of them selects a pipeline.
_REFUSED = re.compile(
    r"\b(don['’]?t|not|never|without|avoid|instead\s+of|rather\s+than)\b", re.I
)
_ASKED_ABOUT = re.compile(
    r"^\s*((explain|describe|tell\s+me)\s+)?(how|why|when|who|should|does|do|did)\b", re.I
)
_TOPIC_LEAD = re.compile(r"\b(why|about|of|explain|is)\s*$", re.I)


def named_method(problem: str) -> str | None:
    """The method key the user asked for by name, or None."""
    for match in _NAMED_METHOD_RE.finditer(problem):
        clause = re.split(r"[.,;:!?\n]", problem[: match.start()])[-1]
        finite_verb = match.group().split()[0].lower() in ("use", "apply", "run", "try")
        if (
            _REFUSED.search(clause)
            or _TOPIC_LEAD.search(clause)
            or (finite_verb and _ASKED_ABOUT.match(clause))
        ):
            continue
        return next(key for key in _NAMED_METHODS if match.group(key))
    return None


def _is_creative_writing(problem: str) -> bool:
    """Return True only for PURE creative tasks (no research needed).

    Research-backed requests like "write an article about climate change"
    return False because they don't match _CREATIVE_PATTERNS.
    Pure creative requests like "write a poem about cats" return True
    even with a topic, unless they explicitly ask for sources/research.
    """
    # Must match a creative pattern first
    if not any(p.search(problem) for p in _CREATIVE_PATTERNS):
        return False
    # If hard research indicators are present (sources, academic, etc.), it's NOT pure creative
    if any(p.search(problem) for p in _HARD_RESEARCH_INDICATORS):
        return False
    return True

logger = logging.getLogger(__name__)


def _is_live(problem: str) -> bool:
    """The answer depends on when the question is asked."""
    return any(p.search(problem) for p in (_TEMPORAL_MARKER, _INCUMBENT_ROLE, _LIVE_DATA))


def fast_path(problem: str) -> GateDecision | None:
    """The regex fast paths, in order; None when none fires.

    Free and deterministic, so tests/_data/hypergate_routing.jsonl can hold
    them to a labelled corpus without running a sub-agent (FLOW-5).
    """
    problem_hash = hashlib.sha256(problem.encode()).hexdigest()

    # A CJK character counts twice: a full question can fit in seven of them.
    length = sum(2 if ord(c) >= 0x2E80 else 1 for c in problem.strip())
    if length < 10 and not _is_live(problem):
        return GateDecision(
            action="direct", confidence=1.0, reasoning="Very short prompt, assumed direct",
            complexity="simple"
        )

    if _SELF_QUESTION.match(problem):
        return GateDecision(
            action="direct", confidence=1.0, reasoning="Question about Reasoner itself",
            complexity="simple",
        )

    # Fast-path: a method the user named. Before writing intent, so "use the
    # debate method to plan an article" runs debate.
    method = named_method(problem)
    if method:
        logger.info(
            "HyperGateAgent fast-path: named-method hash=%s action=pipeline method=%s",
            problem_hash[:16], method,
        )
        return GateDecision(
            action="pipeline",
            method=method,
            confidence=1.0,
            reasoning="The prompt names this method",
            complexity="complex",
        )

    # Fast-path: research-backed writing (articles/essays/blog posts/reports)
    # Checked first so "write an article about latest news" routes to writing, not web_search.
    if _WRITING_INTENT.search(problem) and not _CODING_SIGNAL.search(problem):
        decision = GateDecision(
            action="pipeline",
            method="writing",
            confidence=0.92,
            reasoning="Detected research-backed writing intent (article/essay/blog/report)",
            complexity="complex"
        )
        logger.info(
            "HyperGateAgent fast-path: writing-intent hash=%s action=pipeline method=writing",
            problem_hash[:16],
        )
        return decision

    # Fast-path: obvious real-time data queries (prices, live news, weather, scores)
    if (
        len(problem) <= _REALTIME_MAX_CHARS
        and not _NOT_A_LOOKUP.search(problem)
        and any(p.search(problem) for p in _REALTIME_PATTERNS)
    ):
        decision = GateDecision(
            action="web_search",
            method=None,
            confidence=0.92,
            reasoning="Detected real-time data query (prices/news/weather/scores)",
            complexity="simple",
        )
        logger.info(
            "HyperGateAgent fast-path: realtime hash=%s action=web_search",
            problem_hash[:16],
        )
        return decision

    # Fast-path: simple factual lookups (e.g., "What is X?")
    # Skip if the question contains deep/abstract concepts that need multi-phase
    # reasoning, or depends on when it is asked (_is_live).
    is_deep_concept = any(p.search(problem) for p in _DEEP_CONCEPT_PATTERNS)
    if (
        any(p.search(problem) for p in _FACTUAL_PATTERNS)
        and len(problem) < 60
        and not is_deep_concept
        and not _is_live(problem)
        and not _ADVICE_MARKER.search(problem)
        and not _NOT_A_LOOKUP.search(problem)
    ):
        decision = GateDecision(
            action="direct",
            method=None,
            confidence=0.95,
            reasoning="Detected simple factual lookup, assumed direct answer",
            complexity="simple",
        )
        logger.info(
            "HyperGateAgent fast-path: factual-lookup hash=%s action=direct",
            problem_hash[:16],
        )
        return decision

    return None



# ── Sentinel output used when asyncio.gather returns an exception ─────


def _failed_output(agent_name: str, exc: BaseException) -> SubAgentOutput:
    return SubAgentOutput(
        agent_name=agent_name,
        result={},
        confidence=0.0,
        reasoning="",
        tokens_in=0,
        tokens_out=0,
        model="unknown",
        duration_ms=0.0,
        error=str(exc),
    )


def _stakes_mode() -> str:
    """"shadow" or "active"; anything else, a typo included, is "off"."""
    from reasoner.core.settings import settings

    mode = settings.STAKES_POLICY_MODE
    return mode if mode in ("shadow", "active") else "off"


class HyperGateAgent:
    """
    Hyperagent that spawns 5 specialised sub-agents (one job each) in parallel,
    then synthesises their outputs into a final GateDecision.
    """

    # No cache lives here (W5). What was here was an L1 dict on an instance that
    # is rebuilt on every request -- so it never survived one -- sitting in front
    # of an L2 pair (_get_l2_cache / _set_l2_cache) whose bodies were `return
    # None` and `pass`, fed by a fire-and-forget task that called the no-op. The
    # real cache is application-layer, in gate_service.run_gate_cached, which is
    # where the SharedCachePort may be consumed without hypergate/ reaching
    # below itself for a backend. Both call sites of decide() go through it.

    def __init__(self, router: ProviderRouter) -> None:
        self.router = router
        self._lang = LanguageDetectorSubAgent()
        self._complexity = ComplexityEstimatorSubAgent()
        self._direct = DirectDetectorSubAgent()
        self._web = WebSearchDetectorSubAgent()
        self._method = MethodClassifierSubAgent()
        self._stakes = StakesDetectorSubAgent()
        self._tiebreaker = TieBreakerSubAgent()

    # ── Public API (same signature as GateAgent.decide) ──────────────

    async def decide(self, problem: str) -> GateDecision:
        """Return a routing decision. Never raises — falls back to pipeline on any error.

        Uncached by design; see the class comment. Callers that want the decision
        cached call gate_service.run_gate_cached instead of this directly.

        The single choke point for the stakes policy: every route below (fast
        paths, jev, sub-agents, tiebreaker) passes through it.
        """
        decision, model_domain = await self._decide(problem)
        return self._apply_stakes(problem, decision, model_domain)

    @staticmethod
    def _apply_stakes(
        problem: str,
        decision: GateDecision,
        model_domain: StakesDomain = StakesDomain.NONE,
    ) -> GateDecision:
        mode = _stakes_mode()
        if mode == "off" or named_method(problem):
            return decision  # off, or a method the user chose
        # The regex is the floor: a hit counts even when the detector failed or
        # said "none". The detector only adds what the regex missed.
        domain = match_stakes(problem)
        source = "regex"
        if domain is StakesDomain.NONE:
            domain, source = model_domain, "llm"
        if domain is StakesDomain.NONE:
            return decision
        profile = StakesProfile(
            domain=domain, confidence=1.0 if source == "regex" else STAKES_MODEL_MIN_CONFIDENCE,
            source=source,
        )
        rerouted = apply_stakes_policy(decision, profile)
        from reasoner.core.ports.metrics_port import count_stakes

        count_stakes("detected", domain.value, profile.source)
        if rerouted.action != decision.action and mode == "active":
            count_stakes("rerouted", decision.action)
        logger.info(
            "HyperGate stakes mode=%s domain=%s action=%s->%s method=%s->%s",
            mode, domain.value, decision.action, rerouted.action,
            decision.method, rerouted.method,
        )
        # shadow: log only, but still record the profile for observers.
        return rerouted if mode == "active" else decision.model_copy(
            update={"stakes": profile.to_dict()}
        )

    async def _decide(self, problem: str) -> tuple[GateDecision, StakesDomain]:
        """The decision, plus the domain the stakes detector named (NONE if it did not run)."""
        problem_hash = hashlib.sha256(problem.encode()).hexdigest()

        fast = fast_path(problem)
        if fast is not None:
            return fast, StakesDomain.NONE

        # JEV_MODE=active: one typed call to jev, after the free regex fast paths
        # above and before the four LLM calls below. An accepted verdict is the
        # decision; anything else -- off, failure, timeout, below the confidence
        # gate -- falls through to the LLM sub-agents unchanged. Never raises.
        attempt = await jev_router.route(problem)
        if attempt.decision is not None:
            jev_router.log_route(problem, attempt, attempt.decision)
            logger.info(
                "HyperGateAgent jev hash=%s action=%s method=%s confidence=%.2f",
                problem_hash[:16],
                attempt.decision.action,
                attempt.decision.method,
                attempt.decision.confidence,
            )
            return attempt.decision, StakesDomain.NONE

        ctx = await self._run_phase1(problem)
        model_domain = self._model_stakes(ctx)
        decision = self._synthesize(ctx)

        if decision is None:
            decision = await self._run_tiebreaker(ctx)

        stakes = ctx.stakes_output
        if stakes is not None and (stakes.error or not stakes.confidence):
            # The detector gave no verdict; the next request must ask it again.
            decision = decision.model_copy(update={"cacheable": False})

        jev_router.log_route(problem, attempt, decision)
        logger.info(
            "HyperGateAgent hash=%s action=%s method=%s confidence=%.2f",
            problem_hash[:16],
            decision.action,
            decision.method,
            decision.confidence,
        )

        return decision, model_domain

    @staticmethod
    def _model_stakes(ctx: HyperContext) -> StakesDomain:
        """The detector's domain, or NONE when it failed, is unsure, or named nothing."""
        out = ctx.stakes_output
        if not isinstance(out, SubAgentOutput) or out.error:
            return StakesDomain.NONE
        if out.confidence < STAKES_MODEL_MIN_CONFIDENCE:
            return StakesDomain.NONE
        try:
            return StakesDomain(out.result.get("domain", "none"))
        except ValueError:
            return StakesDomain.NONE

    # ── Phase 1: the sub-agents in parallel ──────────────────────────

    async def _run_phase1(self, problem: str) -> HyperContext:
        inp = SubAgentInput(problem=problem, agent_name="phase1")
        agents: list[BaseSubAgent] = [self._complexity, self._direct, self._web, self._method]
        if _stakes_mode() != "off":
            agents.append(self._stakes)  # paid for only when its verdict is read

        # Language is a hint for the TieBreaker, so nothing waits for it.
        lang = asyncio.ensure_future(self._lang.execute(inp, self.router))
        try:
            # One hung helper fails alone; the callers' own deadline would have
            # thrown away every answer.
            results: list[SubAgentOutput | BaseException] = await asyncio.gather(
                *(
                    asyncio.wait_for(
                        agent.execute(inp, self.router), HYPERGATE_AGENT_DEADLINE_SECONDS
                    )
                    for agent in agents
                ),
                return_exceptions=True,
            )
            language = (
                lang.result()  # execute() never raises
                if lang.done()
                else _failed_output("language_detector", TimeoutError("slower than the others"))
            )
        finally:
            lang.cancel()

        def _unwrap(res: SubAgentOutput | BaseException, name: str) -> SubAgentOutput:
            if isinstance(res, BaseException):
                logger.error("[phase1/%s] sub-agent failed: %s", name, res, exc_info=res)
                return _failed_output(name, res)
            return res

        outputs = [
            _unwrap(r, a.AGENT_NAME) for r, a in zip(results, agents, strict=True)
        ]
        return HyperContext(
            problem=problem,
            lang_output=language,
            complexity_output=outputs[0],
            direct_output=outputs[1],
            web_output=outputs[2],
            method_output=outputs[3],
            stakes_output=outputs[4] if len(outputs) > 4 else None,
        )

    # ── Synthesis (pure Python, no LLM) ─────────────────────────────

    def _synthesize(self, ctx: HyperContext) -> GateDecision | None:
        """
        Return a GateDecision when signals are clear; return None to trigger TieBreaker.
        """
        direct_conf = ctx.direct_output.confidence if not ctx.direct_output.error else 0.0
        web_conf = ctx.web_output.confidence if not ctx.web_output.error else 0.0
        method_conf = ctx.method_output.confidence if not ctx.method_output.error else 0.0
        complexity = ctx.complexity

        is_direct = ctx.direct_output.result.get("is_direct", False)
        needs_search = ctx.web_output.result.get("needs_search", False)
        category = ctx.method_output.result.get("category", "E")
        method_name = ctx.method_output.result.get("method", "multi_perspective")
        candidates = ctx.method_output.result.get("candidates", []) or []
        # Alternatives = candidates other than the top pick, already sorted by confidence.
        method_alternatives = [
            {"method": c["method"], "confidence": c["confidence"], "rationale": c["rationale"]}
            for c in candidates
            if c.get("method") != method_name
        ] or None

        # ── Depth detection moved to ArticleFlow (regex-based, no LLM overhead) ──
        augmentation_methods: list[str] | None = None

        # Conflict: DirectDetector says direct but method classifier is very confident
        # about a non-trivial method AND the problem is not actually simple.
        direct_method_conflict = (
            is_direct
            and method_conf > 0.75
            and complexity != "simple"
        )

        # Overlap: web search need + research pipeline method — defer to TieBreaker,
        # but only when WebDetector is not clearly confident. A high web_conf (≥ 0.85)
        # means the query is plainly real-time and wins over the research method label.
        web_research_overlap = needs_search and category == "G" and web_conf < 0.85

        # Research-heavy queries: force pipeline even when DirectDetector says direct.
        # Prevents misrouting of queries like 'room-temperature superconductivity
        # breakthroughs' that Claude classifies as simple known-fact questions.
        research_override = any(
            p.search(ctx.problem)
            for p in _RESEARCH_INDICATORS
        ) if ctx.problem else False

        # Step 1 — direct answer. Not when live data is needed: a model cannot
        # answer that from memory, however simple the question looks.
        if (
            is_direct
            and not (needs_search and web_conf >= HYPERGATE_WEB_THRESHOLD)
            and direct_conf >= HYPERGATE_DIRECT_THRESHOLD
            and complexity == "simple"
            and not direct_method_conflict
            and not research_override
        ):
            return GateDecision(
                action="direct",
                method=None,
                confidence=direct_conf,
                reasoning=ctx.direct_output.reasoning or "DirectDetector: simple direct query",
                complexity=complexity,
                augmentation_methods=None,
            )

        # Step 2 — web search
        if needs_search and web_conf >= HYPERGATE_WEB_THRESHOLD and not web_research_overlap:
            return GateDecision(
                action="web_search",
                method=None,
                confidence=web_conf,
                reasoning=ctx.web_output.reasoning or "WebDetector: real-time data required",
                complexity=complexity,
                augmentation_methods=None,
            )

        # Step 3 — pipeline with clear method
        if method_conf >= HYPERGATE_METHOD_THRESHOLD:
            return GateDecision(
                action="pipeline",
                method=method_name,
                confidence=method_conf,
                reasoning=ctx.method_output.reasoning or f"MethodClassifier: {category}",
                complexity=complexity,
                augmentation_methods=augmentation_methods,
                alternatives=method_alternatives,
            )

        # Step 4 — ambiguous but some signal: defer to TieBreaker
        if any(c >= HYPERGATE_AMBIGUOUS_FLOOR for c in (direct_conf, web_conf, method_conf)):
            return None

        # Step 5 — all failed / all below floor: hard fallback
        return GateDecision(
            action="pipeline",
            method="multi_perspective",
            confidence=0.0,
            reasoning="All sub-agents failed or returned very low confidence, fallback",
            complexity=complexity,
            augmentation_methods=None,
        )

    # ── Phase 2: TieBreaker ──────────────────────────────────────────

    async def _run_tiebreaker(self, ctx: HyperContext) -> GateDecision:
        logger.info("HyperGateAgent triggering TieBreaker (ambiguous Phase-1 signals)")
        tb_input = SubAgentInput(
            problem=ctx.problem,
            agent_name="tie_breaker",
            context=ctx.to_dict(),
        )
        out = await self._tiebreaker.execute(tb_input, self.router)
        if out.error:
            return GateDecision(
                action="pipeline",
                method="multi_perspective",
                confidence=0.0,
                reasoning="TieBreaker failed, fallback to pipeline",
                augmentation_methods=None,
            )
        action: Literal["direct", "pipeline", "web_search"] = out.result.get("action", "pipeline")  # type: ignore[assignment]
        chosen_method = out.result.get("method")
        candidates = ctx.method_output.result.get("candidates", []) or []
        tiebreak_alternatives = [
            {"method": c["method"], "confidence": c["confidence"], "rationale": c["rationale"]}
            for c in candidates
            if c.get("method") != chosen_method
        ] or None
        return GateDecision(
            action=action,
            method=chosen_method,
            confidence=out.confidence,
            reasoning=out.reasoning or "TieBreaker resolution",
            complexity=ctx.complexity,
            augmentation_methods=None,
            alternatives=tiebreak_alternatives if action == "pipeline" else None,
        )
