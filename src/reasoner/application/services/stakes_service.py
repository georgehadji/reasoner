"""Stakes lookups for application flows: one place that maps a problem to a policy."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

from reasoner.domain.stakes import KNOWN_COUNTRIES, StakesDomain, StakesProfile
from reasoner.hypergate.stakes_patterns import fold_text, match_stakes


def detect_stakes(problem: str) -> StakesProfile:
    domain = match_stakes(problem or "")
    if domain is StakesDomain.NONE:
        return StakesProfile()
    return StakesProfile(domain=domain, confidence=1.0, source="regex")


def active_profile(problem: str) -> StakesProfile | None:
    """The profile when the run is high-stakes and the policy is active, else None."""
    profile = detect_stakes(problem)
    return profile if profile.is_high and stakes_mode() == "active" else None


def stakes_mode() -> str:
    from reasoner.core.settings import settings

    mode = settings.STAKES_POLICY_MODE
    return mode if mode in ("shadow", "active") else "off"


_COUNTRY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (cc, re.compile(fold_text(p)))
    for cc, p in (
        ("GR", r"\b(greece|greek|ελλαδα\w*|ελλαδ\w*|ελληνικ\w*)"),
        # "u.s." ends in a dot, so a closing \b needs a letter after it: "U.S. tax"
        # never matched and a question naming the U.S. and one other country
        # resolved to the other one.
        ("US", r"\b(united states|usa|american)\b|(?<!\w)u\.s\.(?:a\.?)?(?!\w)"),
        ("GB", r"\b(united kingdom|england|british|uk)\b"),
        ("DE", r"\b(germany|german|γερμανι\w*)"),
        ("FR", r"\b(france|french|γαλλι\w*)"),
        ("CY", r"\b(cyprus|κυπρο\w*)"),
    )
)


def _from_text(problem: str) -> str | None:
    """Country named in the question itself, only when exactly one is named."""
    folded = fold_text(problem)
    hits = [cc for cc, pat in _COUNTRY_PATTERNS if pat.search(folded)]
    return hits[0] if len(hits) == 1 else None


def _explicit(explicit: str | None) -> str | None:
    code = (explicit or "").strip().upper()
    return code if code in KNOWN_COUNTRIES else None


_MARKER = re.compile(r"(?m)^Jurisdiction: ([A-Z]{2})$")


def _marker(problem: str) -> str | None:
    """The `Jurisdiction: XX` line RunRequest.jurisdiction appends to the problem."""
    found = _MARKER.findall(problem)
    return found[-1] if found and found[-1] in KNOWN_COUNTRIES else None


# First hit wins. A value the caller gave beats the question's own text; no
# account default exists (decided 2026-11-14).
def resolve_jurisdiction(problem: str, explicit: str | None = None) -> str | None:
    problem = problem or ""
    return _explicit(explicit) or _marker(problem) or _from_text(problem)


def scope_for(problem: str, explicit: str | None = None, today: date | None = None) -> dict:
    """The jurisdiction and date a high-stakes answer is scoped to."""
    return {
        "jurisdiction": resolve_jurisdiction(problem, explicit),
        "as_of": (today or datetime.now(UTC).date()).isoformat(),
    }


def scope_prompt_block(domain: StakesDomain, scope: dict) -> str:
    """Instruction text for the synthesis prompt. Built only from fixed values."""
    where = scope.get("jurisdiction") or "not stated"
    return (
        f"\nHIGH-STAKES SCOPE ({domain.value}): jurisdiction {where}; as of {scope['as_of']}. "
        "State which rules apply as of this date and name the source of each rule. "
        "If the jurisdiction is not stated, say that the answer may differ by country "
        "and do not assume one. Label a claim VERIFIED only when a primary source backs it. "
        'End with a short section "Who to ask and what to ask them": the kind of '
        "professional or authority to consult, and the specific questions to put to them.\n"
    )


MAX_MISSING_FACTS = 3
_AGE = re.compile(
    r"\b(\d{1,3}\s?(years?|yrs?|y/?o|ετων|ετη|χρονων)"
    r"|age|aged|ηλικια|infant|baby|child|toddler|παιδι\w*|μωρο)\b"
)
_WEIGHT = re.compile(r"\b\d+(\.\d+)?\s?(kg|kilos?|lbs?|pounds?|κιλα|κιλ[οό]\w*)\b|\bweigh\w*|βαρος")
# No \b before "mg": "500mg" has none between the digit and the m.
_DOSE = re.compile(r"\b(dose|doses|dosage|δοση|δοσολογια)|(?<![a-z])mg\b")
_YEAR = re.compile(r"\b20\d{2}\b")
_TAX = re.compile(r"\b(tax|taxes|φορος|φορολογ\w*)")


def missing_facts(problem: str, domain: StakesDomain, country: str | None) -> tuple[str, ...]:
    """Decisive facts the question lacks, in a fixed order, at most MAX_MISSING_FACTS.

    Deterministic and conservative: a fact is "missing" only when the question
    gives no sign of it. Each entry is a short question for the user.
    """
    if domain is StakesDomain.NONE:
        return ()
    text = fold_text(problem or "")
    out: list[str] = []
    if country is None:
        out.append("Which country does this apply to?")
    if domain is StakesDomain.HEALTH:
        if not _AGE.search(text):
            out.append("What is the person's age?")
        if _DOSE.search(text) and not _WEIGHT.search(text):
            out.append("What is the person's weight?")
    elif domain is StakesDomain.FINANCIAL and _TAX.search(text) and not _YEAR.search(text):
        out.append("Which tax year?")
    return tuple(out[:MAX_MISSING_FACTS])


def stakes_summary(problem: str, explicit_country: str | None = None) -> dict | None:
    """The gate preview's stakes block for a client; None if not high-stakes."""
    profile = detect_stakes(problem)
    if not profile.is_high:
        return None
    country = resolve_jurisdiction(problem, explicit_country)
    facts = missing_facts(problem, profile.domain, country)
    return {
        "domain": profile.domain.value,
        "jurisdiction": country,
        "jurisdiction_needed": country is None,
        "missing_facts": list(facts),
    }


def keep_out_of_memory(problem: str) -> bool:
    """Health questions are special-category data (GDPR Art. 9): never persisted to Neuro.

    Unconditional, not gated by STAKES_POLICY_MODE: privacy does not wait for a rollout.
    """
    return detect_stakes(problem).domain is StakesDomain.HEALTH
