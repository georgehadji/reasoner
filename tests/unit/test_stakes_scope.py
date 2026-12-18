"""Jurisdiction resolver chain, as-of date, and the scope prompt block (plan §3).

Behaviour under test: application/services/stakes_service. No existing test
file covers it; test_high_stakes_policy.py covers the evidence policy only.
"""

from datetime import date

import pytest

from reasoner.application.services.stakes_service import (
    resolve_jurisdiction,
    scope_for,
    scope_prompt_block,
)
from reasoner.domain.core_types import FinalSolution
from reasoner.domain.stakes import StakesDomain


def test_explicit_beats_text():
    assert resolve_jurisdiction("Is this legal in Greece?", explicit="us") == "US"


def test_text_used_when_no_explicit():
    assert resolve_jurisdiction("Ποιος είναι ο φόρος στην Ελλάδα;") == "GR"
    assert resolve_jurisdiction("Is it legal in Germany?") == "DE"


def test_ambiguous_text_is_unresolved():
    assert resolve_jurisdiction("Compare Greek and German tax") is None


def test_invalid_explicit_falls_through():
    assert resolve_jurisdiction("Is it legal in Greece?", explicit="ZZ") == "GR"
    assert resolve_jurisdiction("Is it legal?", explicit="ZZ") is None


def test_scope_uses_run_date_utc():
    s = scope_for("Is it legal in Greece?", today=date(2026, 11, 14))
    assert s == {"jurisdiction": "GR", "as_of": "2026-11-14"}


def test_prompt_block_names_date_and_unresolved_country():
    block = scope_prompt_block(StakesDomain.LEGAL, {"jurisdiction": None, "as_of": "2026-11-14"})
    assert "2026-11-14" in block and "not stated" in block and "do not assume" in block


def test_old_final_solution_without_scope_still_builds():
    fs = FinalSolution(
        core_solution="x", critical_insights=[], action_blueprint=[],
        open_questions=[], claim_labels={}, meta_audit=None,
    )
    assert fs.scope == {}


def test_run_request_jurisdiction_beats_country_in_text():
    from reasoner.api.schemas import RunRequest

    r = RunRequest(problem="Is it legal to sue my landlord in Greece?", jurisdiction="us")
    assert r.problem.endswith("\n\nJurisdiction: US")
    assert resolve_jurisdiction(r.problem) == "US"
    assert r.jurisdiction is None


def test_run_request_rejects_unknown_jurisdiction():
    import pytest

    from reasoner.api.schemas import RunRequest

    with pytest.raises(ValueError):
        RunRequest(problem="Is it legal?", jurisdiction="ZZ")


def test_sources_ranked_by_authority_only_when_active(monkeypatch):
    from datetime import date
    from types import SimpleNamespace

    import reasoner.domain.authority_sources as auth
    from reasoner.application.flows.synthesis_phase import _rank_sources_by_authority
    from reasoner.core.settings import settings

    reviewed = (
        auth.AuthorityEntry(
            "who.int", StakesDomain.HEALTH, ("*",), auth.AuthorityTier.PRIMARY, date(2026, 11, 14)
        ),
    )
    monkeypatch.setattr(auth, "REGISTRY", reviewed)
    monkeypatch.setattr(auth.rank_by_authority, "__defaults__", (reviewed,))
    results = [{"url": "https://blog.example/a"}, {"url": "https://who.int/a"}]

    def run(mode):
        monkeypatch.setattr(settings, "STAKES_POLICY_MODE", mode)
        st = SimpleNamespace(
            problem="What is the max dosage of ibuprofen?",
            vetted_context=list(results),
            web_discovery_results=[],
        )
        _rank_sources_by_authority(st)
        return [r["url"] for r in st.vetted_context]

    assert run("active")[0] == "https://who.int/a"
    assert run("shadow")[0] == "https://blog.example/a"


@pytest.mark.parametrize(("text", "expected"), [
    ("Is this legal under U.S. tax law?", "US"),
    ("Can I do this in the U.S.?", "US"),
    ("Does the U.S. require this for a German firm?", None),  # two countries
    ("What is the status quo here?", None),
])
def test_the_us_abbreviation_is_a_country(text, expected):
    """Application audit F5: "u.s." ends in a dot, so the closing \\b never matched
    and a question naming the U.S. and Germany resolved to Germany."""
    assert resolve_jurisdiction(text) == expected
