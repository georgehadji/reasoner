"""Dialectical, Scientific, Socratic, Pre-Mortem, Bayesian, and Analogical phase logic."""

from __future__ import annotations

import logging
import time

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices, next_round_fits
from reasoner.core.constants_limits import get_phase_timeout
from reasoner.core.degrade import degraded
from reasoner.core.exceptions import EmptyReplyError, is_run_fatal
from reasoner.domain.pipeline_state import PipelineState
from reasoner.infrastructure.search.discovery import get_search_client_for_method
from reasoner.parsing import (
    ParseError,
    coerce_list,
    coerce_records,
    coerce_text,
    extract_json,
    safe_float,
)

logger = logging.getLogger(__name__)

# Socratic elenchus: follow-up question/answer rounds after the first answers.
SOCRATIC_MAX_FOLLOWUP_ROUNDS = 2
# Share of the "Dialectic Answers" timeout the follow-up rounds may use, as
# IC_TIME_BUDGET_FRACTION and SR_TIME_BUDGET_FRACTION do for their loops.
SOCRATIC_TIME_BUDGET_FRACTION = 0.9
_clock = time.monotonic

def _require_output(value: object, phase_name: str, what: str) -> None:
    """Fail a critical first phase whose reply held nothing usable (audit 4, finding 7).

    ``extract_json("")`` is ``{}``, so an empty reply parsed cleanly and the run went
    on to pay for every later phase with no input. The error is retryable, so the
    runner tries once more before the critical step ends the run.
    """
    if not value:
        raise EmptyReplyError(
            f"{phase_name}: the reply held no {what}.", phase=2, phase_name=phase_name
        )


# --- Scientific ---

async def run_scientific_literature_search_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Search for relevant literature to ground hypothesis generation."""
    services.log("SCIENTIFIC", "Searching for relevant literature...", state)
    try:
        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("research", tier, source_type="academic")

        # Generate targeted search queries from the problem
        raw_plan, _ = await services.call_llm(
            role="primary",
            system_prompt=phases.ARTICLE_RETRIEVAL_PLAN_SYSTEM,
            user_prompt=phases.article_retrieval_plan_prompt(state),
            state=state
        )

        plan = extract_json(raw_plan)
        queries = coerce_list(plan.get("queries"))[:3]

        import asyncio as _asyncio
        async def _search(q):
            try: return await client.search(q, num_results=5)
            except Exception as exc:
                return degraded("scientific.literature_search", [], exc=exc, state=state)

        results = await _asyncio.gather(*[_search(q) for q in queries], return_exceptions=True)
        flattened = []
        seen = set()
        for r_list in results:
            if isinstance(r_list, list):
                for r in r_list:
                    url = r.get("url", "")
                    if url not in seen:
                        seen.add(url)
                        flattened.append(r)

        state.web_discovery_results = flattened[:10]
        if flattened:
            services.log("SCIENTIFIC", f"Found {len(flattened)} relevant sources.", state)
        else:
            services.log("SCIENTIFIC", "No sources found — proceeding with LLM knowledge.", state)
    except Exception as e:
        services.log("SCIENTIFIC", f"Literature search failed: {e}", state)
        degraded(
            "scientific.literature_phase", None, exc=e, state=state,
            detail="no web sources found",
        )

async def run_scientific_hypothesize_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("SCIENTIFIC", "Generating hypotheses...", state)
    raw, _ = await services.call_llm(
        role="primary",
        system_prompt=phases.SCIENTIFIC_HYPOTHESIS_SYSTEM,
        user_prompt=phases.scientific_hypothesis_prompt(state),
        state=state
    )
    data = extract_json(raw)
    hypotheses = coerce_list(data.get("hypotheses"))
    state.scientific_state["hypotheses"] = hypotheses
    _require_output(hypotheses, "Hypothesize", "hypotheses")

async def run_scientific_test_phase(state: PipelineState, services: WorkflowServices) -> None:
    if not state.scientific_state.get("hypotheses"):
        services.log("SCIENTIFIC", "No hypotheses to test; skipping falsification.", state)
        return
    services.log("SCIENTIFIC", "Running falsification tests...", state)
    raw, _ = await services.call_llm(
        role="scoring",
        system_prompt=phases.SCIENTIFIC_TEST_SYSTEM,
        user_prompt=phases.scientific_test_prompt(state),
        state=state
    )

    try:
        data = extract_json(raw)
    except ParseError:
        services.log("SCIENTIFIC", "Scientific test phase failed JSON extraction, retrying...", state)
        raw, _ = await services.call_llm(
            role="scoring",
            system_prompt="You are an analytical assistant. You MUST produce a valid JSON object ONLY. Do not include introductory text or markdown. Output JSON ONLY.",
            user_prompt=f"Previous attempt failed JSON parsing. Please re-generate the JSON for: {phases.scientific_test_prompt(state)}",
            state=state
        )
        data = extract_json(raw)

    state.scientific_state["test_results"] = coerce_list(data.get("test_results"))

    # Share of predicted test results that support each hypothesis. Not a
    # posterior: no prior or likelihood goes in, so it is not called one.
    hypotheses = state.scientific_state.get("hypotheses", [])
    test_results = state.scientific_state.get("test_results", [])
    weights = {"SUPPORTED": 1.0, "WEAKENED": 0.5}
    for hyp in hypotheses:
        if not isinstance(hyp, dict):
            continue
        hyp_id = hyp.get("id", "")
        tests = [t for t in test_results if isinstance(t, dict) and t.get("hypothesis_id") == hyp_id]
        support = sum(weights.get(str(t.get("result", "")).strip().upper(), 0.0) for t in tests)
        # No test is no evidence, not evidence against (FLOW-4).
        hyp["support_score"] = round(support / len(tests), 2) if tests else None
    state.scientific_state["hypotheses"] = hypotheses

# --- Socratic ---

async def run_socratic_question_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("SOCRATIC", "Generating Socratic questions...", state)
    raw, _ = await services.call_llm(
        role="destructive",
        system_prompt=phases.SOCRATIC_QUESTION_SYSTEM,
        user_prompt=phases.socratic_question_prompt(state),
        state=state
    )
    data = extract_json(raw)
    questions = coerce_list(data.get("questions"))
    state.socratic_state["questions"] = questions
    _require_output(questions, "Questioning", "questions")

async def run_socratic_answer_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Answer the questions, then cross-examine the answers (elenchus).

    Up to SOCRATIC_MAX_FOLLOWUP_ROUNDS more rounds: the questioner probes the
    answers' own assumptions and contradictions and the answerer replies, until
    the questioner reports no aporia left. Follow-up questions and answers are
    appended to ``questions`` and ``answers``, tagged with ``round`` and ids
    ``R<n>-Q<i>``, so older readers of those two keys see every round.
    """
    ss = state.socratic_state
    # A rerun (retry, resume) starts again from the phase-2 questions.
    questions = [
        q for q in coerce_list(ss.get("questions"))
        if not (isinstance(q, dict) and q.get("round", 1) != 1)
    ]
    if not questions:
        services.log("SOCRATIC", "No questions to answer; skipping.", state)
        return
    ss["questions"] = questions
    services.log("SOCRATIC", "Attempting Dialectic answers...", state)
    started = _clock()
    raw, _ = await services.call_llm(
        role="constructive",
        system_prompt=phases.SOCRATIC_ANSWER_SYSTEM,
        user_prompt=phases.socratic_answer_prompt(state),
        state=state
    )
    data = extract_json(raw)
    ss["answers"] = coerce_list(data.get("answers"))
    ss["rounds_completed"] = 1
    # Stays "interrupted" if the phase timeout cancels a round; the loop's else
    # sets "max_rounds" only when every round ran.
    ss["elenchus_stop_reason"] = "interrupted"
    # The phase timeout cancels the whole phase and leaves the stop reason
    # wrong, so stop before a round that would not fit. A follow-up round is
    # two calls: until one has run, it is estimated at twice the opening call.
    budget = get_phase_timeout("Dialectic Answers") * SOCRATIC_TIME_BUDGET_FRACTION
    estimate = 2 * (_clock() - started)
    durations: list[float] = []
    try:
        for rnd in range(2, 2 + SOCRATIC_MAX_FOLLOWUP_ROUNDS):
            if not next_round_fits(durations or [estimate], _clock() - started, budget):
                ss["elenchus_stop_reason"] = "time_budget"
                services.log(
                    "SOCRATIC", f"Stopped before round {rnd}: it would not fit the phase limit",
                    state,
                )
                break
            round_started = _clock()
            services.log("SOCRATIC", f"Cross-examining the answers (round {rnd})...", state)
            raw, _ = await services.call_llm(
                role="destructive",
                system_prompt=phases.SOCRATIC_QUESTION_SYSTEM,
                user_prompt=phases.socratic_followup_prompt(state),
                state=state
            )
            data = extract_json(raw)
            follow_ups = [q for q in coerce_list(data.get("questions")) if isinstance(q, dict)]
            aporia = str(data.get("aporia_remaining", True)).strip().lower()
            if not follow_ups or aporia in ("false", "no", "0", "none"):
                ss["elenchus_stop_reason"] = "no_further_aporia"
                break
            for i, q in enumerate(follow_ups, 1):
                q["id"], q["round"] = f"R{rnd}-Q{i}", rnd
            raw, _ = await services.call_llm(
                role="constructive",
                system_prompt=phases.SOCRATIC_ANSWER_SYSTEM,
                user_prompt=phases.socratic_answer_prompt(state, follow_ups),
                state=state
            )
            answers = coerce_list(extract_json(raw).get("answers"))
            replies = [a for a in answers if isinstance(a, dict)]
            for a in replies:
                a["round"] = rnd
            ss["questions"] = ss["questions"] + follow_ups
            ss["answers"] = ss["answers"] + replies
            ss["rounds_completed"] = rnd
            durations.append(_clock() - round_started)
        else:
            ss["elenchus_stop_reason"] = "max_rounds"
    except Exception as exc:
        # The first round's answers stand; a failed follow-up only shortens the
        # elenchus. A run-fatal error (credits, auth) fails every later call too.
        if is_run_fatal(exc):
            raise
        ss["elenchus_stop_reason"] = "error"
        degraded("socratic.elenchus_round", None, exc=exc, state=state)

# --- Pre-Mortem ---

async def run_pre_mortem_case_study_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Search for real-world case studies of similar failures."""
    services.log("PRE-MORTEM", "Searching for real-world failure case studies...", state)
    try:
        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("research", tier, source_type="general")

        raw_plan, _ = await services.call_llm(
            role="primary",
            system_prompt=phases.ARTICLE_RETRIEVAL_PLAN_SYSTEM,
            user_prompt=phases.article_retrieval_plan_prompt(state),
            state=state
        )
        plan = extract_json(raw_plan)
        queries = coerce_list(plan.get("queries"))[:3]

        import asyncio as _asyncio
        async def _search(q):
            try:
                # Add "failure case study" or "postmortem" to find real incidents
                failure_q = f"{q} failure case study OR postmortem OR lessons learned"
                return await client.search(failure_q, num_results=5)
            except Exception as exc:
                # Each dropped query narrows the case studies to whatever the
                # other queries happened to find. Silently returning [] made a
                # thin search indistinguishable from a well-searched one.
                return degraded("pre_mortem.case_study_search", [], exc=exc, state=state)

        results = await _asyncio.gather(*[_search(q) for q in queries], return_exceptions=True)
        flattened = []
        seen = set()
        for r_list in results:
            if isinstance(r_list, list):
                for r in r_list:
                    url = r.get("url", "")
                    if url not in seen:
                        seen.add(url)
                        flattened.append(r)

        state.web_discovery_results = flattened[:10]
        if flattened:
            services.log("PRE-MORTEM", f"Found {len(flattened)} relevant case studies.", state)
    except Exception as e:
        services.log("PRE-MORTEM", f"Case study search failed: {e}", state)
        degraded(
            "pre_mortem.case_study_phase", None, exc=e, state=state,
            detail="no web sources found",
        )


async def run_pre_mortem_failure_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("PRE-MORTEM", "Constructing failure narrative...", state)
    raw, _ = await services.call_llm(
        role="destructive",
        system_prompt=phases.PRE_MORTEM_FAILURE_SYSTEM,
        user_prompt=phases.pre_mortem_failure_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.pre_mortem_state["failure_narrative"] = data
    narrative = str(data.get("what_happened") or "").strip()
    _require_output(narrative, "Failure Narrative", "failure narrative")

async def run_pre_mortem_backtrack_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("PRE-MORTEM", "Identifying root cause pivot point...", state)
    raw, _ = await services.call_llm(
        role="scoring",
        system_prompt=phases.PRE_MORTEM_BACKTRACK_SYSTEM,
        user_prompt=phases.pre_mortem_backtrack_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.pre_mortem_state["root_cause"] = data

async def run_pre_mortem_signals_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("PRE-MORTEM", "Identifying early warning signals...", state)
    raw, _ = await services.call_llm(
        role="scoring",
        system_prompt=phases.PRE_MORTEM_SIGNALS_SYSTEM,
        user_prompt=phases.pre_mortem_signals_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.pre_mortem_state["early_signals"] = coerce_records(data.get("early_signals"), "signal")
    state.pre_mortem_state["monitoring_cadence"] = coerce_text(data.get("monitoring_cadence"))

async def run_pre_mortem_redesign_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("PRE-MORTEM", "Generating hardened redesign...", state)
    raw, _ = await services.call_llm(
        role="synthesis",
        system_prompt=phases.PRE_MORTEM_REDESIGN_SYSTEM,
        user_prompt=phases.pre_mortem_redesign_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.pre_mortem_state["hardened_solution"] = coerce_text(data.get("hardened_solution"))
    state.pre_mortem_state["safeguards"] = coerce_list(data.get("safeguards"))
    state.pre_mortem_state["checkpoints"] = coerce_list(data.get("checkpoints"))
    state.pre_mortem_state["rollback_plan"] = coerce_text(data.get("rollback_plan"))

# --- Bayesian ---

async def run_bayesian_prior_search_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Search for real-world base rates and prior probabilities."""
    services.log("BAYESIAN", "Searching for real-world base rates and data...", state)
    try:
        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("research", tier, source_type="general")
        raw_plan, _ = await services.call_llm(
            role="primary",
            system_prompt=phases.ARTICLE_RETRIEVAL_PLAN_SYSTEM,
            user_prompt=phases.article_retrieval_plan_prompt(state),
            state=state
        )
        plan = extract_json(raw_plan)
        queries = coerce_list(plan.get("queries"))[:3]
        import asyncio as _asyncio
        async def _search(q):
            try: return await client.search(q, num_results=5)
            except Exception as exc:
                return degraded("bayesian.prior_search", [], exc=exc, state=state)
        results = await _asyncio.gather(*[_search(q) for q in queries], return_exceptions=True)
        flattened = []
        seen = set()
        for r_list in results:
            if isinstance(r_list, list):
                for r in r_list:
                    url = r.get("url", "")
                    if url not in seen:
                        seen.add(url)
                        flattened.append(r)
        state.web_discovery_results = flattened[:10]
        if flattened:
            services.log("BAYESIAN", f"Found {len(flattened)} data sources.", state)
    except Exception as e:
        services.log("BAYESIAN", f"Prior search failed: {e}", state)
        degraded(
            "bayesian.prior_phase", None, exc=e, state=state,
            detail="no web sources found",
        )


async def run_bayesian_priors_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("BAYESIAN", "Eliciting prior distributions...", state)
    raw, _ = await services.call_llm(
        role="constructive",
        system_prompt=phases.BAYESIAN_PRIOR_SYSTEM,
        user_prompt=phases.bayesian_prior_prompt(state),
        state=state
    )
    data = extract_json(raw)
    priors = coerce_list(data.get("hypotheses"))
    state.bayesian_state["hypotheses_with_priors"] = priors
    _require_output(priors, "Priors", "priors")

async def run_bayesian_likelihood_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("BAYESIAN", "Assessing likelihoods...", state)
    raw, _ = await services.call_llm(
        role="destructive",
        system_prompt=phases.BAYESIAN_LIKELIHOOD_SYSTEM,
        user_prompt=phases.bayesian_likelihood_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.bayesian_state["evidence_likelihoods"] = coerce_list(data.get("likelihoods"))
    state.bayesian_state["observations"] = coerce_list(data.get("observations"))

def _probability(value: object) -> float | None:
    """A model-written probability as a float in [0, 1], or None when it is not one.

    Out of range is None, not clamped: a percentage such as 40 clamped to 1.0
    would pin every update at certainty.
    """
    num = safe_float(value, -1.0, float("-inf"), float("inf"))
    return num if 0.0 <= num <= 1.0 else None


def _hid(value: object) -> str:
    return str(value if value is not None else "").strip()


def _bayes_posteriors(hypotheses: object, likelihoods: object) -> list[dict]:
    """P(H|E) for each hypothesis, from the model's priors and likelihoods.

    Each observation updates P(H) by Bayes rule with its P(E|H) and P(E|not-H),
    so observations are treated as independent given H. The priors prompt asks
    for competing hypotheses whose priors sum to 1, so the results are
    normalised -- only when every hypothesis could be computed, since a figure
    the model supplies instead is normalised with them later. ``posterior`` is
    None, with a ``note``, when the prior or every likelihood row is unusable.
    """
    rows = [r for r in coerce_list(likelihoods) if isinstance(r, dict)]
    out: list[dict] = []
    for h in coerce_list(hypotheses):
        if not isinstance(h, dict):
            continue
        hid = _hid(h.get("id"))
        p = _probability(h.get("prior_probability"))
        entry: dict = {"hypothesis_id": hid, "prior": p, "posterior": None, "note": ""}
        out.append(entry)
        if p is None:
            entry["note"] = "prior missing or not a number"
            continue
        mine = [r for r in rows if _hid(r.get("hypothesis_id")) == hid]
        used = 0
        for r in mine:
            e_h = _probability(r.get("p_e_given_h"))
            e_not_h = _probability(r.get("p_e_given_not_h"))
            if e_h is None or e_not_h is None or e_h * p + e_not_h * (1 - p) <= 0:
                continue
            p = e_h * p / (e_h * p + e_not_h * (1 - p))
            used += 1
        if not used:
            entry["note"] = "no usable likelihoods"
            continue
        entry["posterior"] = p
        if used < len(mine):
            entry["note"] = f"{len(mine) - used} of {len(mine)} likelihood rows unusable"
    total = sum(e["posterior"] for e in out if e["posterior"] is not None)
    # One hypothesis has nothing to be normalised against: dividing it by
    # itself would report certainty whatever the evidence said.
    if len(out) >= 2 and total > 0 and all(e["posterior"] is not None for e in out):
        for e in out:
            e["posterior"] = round(e["posterior"] / total, 4)
    return out


async def run_bayesian_posterior_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("BAYESIAN", "Computing posteriors...", state)
    b = state.bayesian_state
    computed = _bayes_posteriors(b.get("hypotheses_with_priors"), b.get("evidence_likelihoods"))
    b["computed_posteriors"] = computed
    raw, _ = await services.call_llm(
        role="scoring",
        system_prompt=phases.BAYESIAN_POSTERIOR_SYSTEM,
        user_prompt=phases.bayesian_posterior_prompt(state),
        state=state
    )
    try:
        data = extract_json(raw)
    except ParseError as exc:
        # The posteriors above are computed, not parsed: an unreadable
        # explanation reply must not discard them.
        data = degraded("bayesian.posterior_explanation", {}, exc=exc, state=state)
    model_rows = {
        _hid(p.get("hypothesis_id")): p
        for p in coerce_list(data.get("posteriors")) if isinstance(p, dict)
    }
    posteriors = []
    # The computed figure wins; the model's own stays beside it, and stands
    # in where none was computed.
    for c in computed:
        row = dict(model_rows.pop(c["hypothesis_id"], {}), hypothesis_id=c["hypothesis_id"])
        row["model_posterior_probability"] = _probability(row.get("posterior_probability"))
        if c["posterior"] is not None:
            row["posterior_probability"] = c["posterior"]
            row["posterior_source"] = "computed"
        else:
            row["posterior_probability"] = row["model_posterior_probability"]
            row["posterior_source"] = "model"
            row["posterior_note"] = c["note"]
        posteriors.append(row)
    for hid, row in model_rows.items():
        p = _probability(row.get("posterior_probability"))
        posteriors.append(dict(
            row, hypothesis_id=hid, posterior_probability=p, model_posterior_probability=p,
            posterior_source="model", posterior_note="not among the priors",
        ))
    fallbacks = [p["hypothesis_id"] for p in posteriors if p["posterior_source"] == "model"]
    if fallbacks:
        services.log("BAYESIAN", f"Posterior not computable for {', '.join(fallbacks)}; "
                                 "using the model's figure.", state)
    numeric = [p for p in posteriors if p["posterior_probability"] is not None]
    total = sum(p["posterior_probability"] for p in numeric)
    if len(numeric) >= 2 and total > 0 and abs(total - 1.0) > 0.01:
        for p in numeric:
            p["posterior_probability"] = round(p["posterior_probability"] / total, 4)
    b["posteriors"] = posteriors
    b["most_probable"] = (
        max(numeric, key=lambda p: p["posterior_probability"])["hypothesis_id"] if numeric
        else data.get("most_probable", "")
    )

async def run_bayesian_sensitivity_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("BAYESIAN", "Running sensitivity analysis...", state)
    raw, _ = await services.call_llm(
        role="synthesis",
        system_prompt=phases.BAYESIAN_SENSITIVITY_SYSTEM,
        user_prompt=phases.bayesian_sensitivity_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.bayesian_state["sensitivity_results"] = coerce_list(data.get("sensitivity_analysis"))
    state.bayesian_state["most_sensitive_assumption"] = coerce_text(
        data.get("most_sensitive_assumption")
    )

# --- Dialectical ---

async def run_dialectical_thesis_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("DIALECTICAL", "Formulating thesis...", state)
    raw, _ = await services.call_llm(
        role="constructive",
        system_prompt=phases.DIALECTICAL_THESIS_SYSTEM,
        user_prompt=phases.dialectical_thesis_prompt(state),
        state=state
    )
    data = extract_json(raw)
    thesis = str(data.get("thesis") or "")
    state.dialectical_state["thesis"] = thesis
    _require_output(thesis.strip(), "Thesis", "thesis")
    state.dialectical_state["key_commitments"] = coerce_list(data.get("key_commitments"))
    state.dialectical_state["thesis_assumptions"] = coerce_list(data.get("assumptions"))

async def run_dialectical_antithesis_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("DIALECTICAL", "Formulating antithesis...", state)
    raw, _ = await services.call_llm(
        role="destructive",
        system_prompt=phases.DIALECTICAL_ANTITHESIS_SYSTEM,
        user_prompt=phases.dialectical_antithesis_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.dialectical_state["antithesis"] = coerce_text(data.get("antithesis"))
    state.dialectical_state["contradictions_exposed"] = coerce_list(
        data.get("contradictions_exposed")
    )
    state.dialectical_state["negated_commitments"] = coerce_list(data.get("negated_commitments"))

def _no_antithesis(state: PipelineState, phase_label: str) -> bool:
    """True, with the reason recorded, when there is no antithesis to work on.

    Both later phases are paid calls on the thesis and the antithesis; with the
    antithesis blank they would analyse an empty opponent (method audit 4, finding 20).
    """
    if str(state.dialectical_state.get("antithesis") or "").strip():
        return False
    state.errors.append(f"Dialectical: {phase_label} skipped, no antithesis was produced.")
    return True

async def run_dialectical_contradictions_phase(state: PipelineState, services: WorkflowServices) -> None:
    if _no_antithesis(state, "contradiction analysis"):
        return
    services.log("DIALECTICAL", "Analyzing contradictions...", state)
    raw, _ = await services.call_llm(
        role="scoring",
        system_prompt=phases.DIALECTICAL_CONTRADICTIONS_SYSTEM,
        user_prompt=phases.dialectical_contradictions_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.dialectical_state["irreconcilable"] = coerce_list(data.get("irreconcilable"))
    state.dialectical_state["compatible"] = coerce_list(data.get("compatible"))
    state.dialectical_state["synthesis_candidates"] = coerce_list(data.get("synthesis_candidates"))

async def run_dialectical_aufhebung_phase(state: PipelineState, services: WorkflowServices) -> None:
    if _no_antithesis(state, "Aufhebung"):
        return
    services.log("DIALECTICAL", "Formulating Aufhebung...", state)
    raw, _ = await services.call_llm(
        role="synthesis",
        system_prompt=phases.DIALECTICAL_AUFHEBUNG_SYSTEM,
        user_prompt=phases.dialectical_aufhebung_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.dialectical_state["aufhebung"] = coerce_text(data.get("aufhebung"))
    state.dialectical_state["preserved_from_thesis"] = coerce_list(
        data.get("preserved_from_thesis")
    )
    state.dialectical_state["preserved_from_antithesis"] = coerce_list(
        data.get("preserved_from_antithesis")
    )
    state.dialectical_state["transcended"] = coerce_text(data.get("transcended"))
    state.dialectical_state["new_insights"] = coerce_list(data.get("new_insights"))

# --- Analogical ---

async def run_analogical_web_search_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Search the web for real cross-domain analogs to ground domain search."""
    services.log("ANALOGICAL", "Searching web for real cross-domain analogs...", state)
    try:
        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("research", tier, source_type="general")
        raw_plan, _ = await services.call_llm(
            role="primary",
            system_prompt=phases.ARTICLE_RETRIEVAL_PLAN_SYSTEM,
            user_prompt=phases.article_retrieval_plan_prompt(state),
            state=state
        )
        plan = extract_json(raw_plan)
        queries = coerce_list(plan.get("queries"))[:3]
        import asyncio as _asyncio
        async def _search(q):
            try: return await client.search(q, num_results=5)
            except Exception as exc:
                return degraded("analogical.web_search", [], exc=exc, state=state)
        results = await _asyncio.gather(*[_search(q) for q in queries], return_exceptions=True)
        flattened = []
        seen = set()
        for r_list in results:
            if isinstance(r_list, list):
                for r in r_list:
                    url = r.get("url", "")
                    if url not in seen:
                        seen.add(url)
                        flattened.append(r)
        state.web_discovery_results = flattened[:10]
        if flattened:
            services.log("ANALOGICAL", f"Found {len(flattened)} potential source domains.", state)
    except Exception as e:
        services.log("ANALOGICAL", f"Web domain search failed: {e}", state)
        degraded(
            "analogical.web_phase", None, exc=e, state=state,
            detail="no web sources found",
        )


async def run_analogical_abstraction_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("ANALOGICAL", "Extracting abstract problem structure...", state)
    raw, _ = await services.call_llm(
        role="systemic",
        system_prompt=phases.ANALOGICAL_ABSTRACTION_SYSTEM,
        user_prompt=phases.analogical_abstraction_prompt(state),
        state=state
    )
    try:
        data = extract_json(raw)
    except ParseError:
        import re as _re
        # Graceful degradation: pull the abstract_structure string directly from raw text
        m = _re.search(r'"abstract_structure"\s*:\s*"((?:[^"\\]|\\.)*)"', raw, _re.DOTALL)
        data = {"abstract_structure": m.group(1) if m else raw[:500]}
    abstraction = str(data.get("abstract_structure") or "")
    state.analogical_state["abstract_structure"] = abstraction
    _require_output(abstraction.strip(), "Abstraction", "abstraction")
    state.analogical_state["constraints"] = coerce_list(data.get("constraints"))
    state.analogical_state["objectives"] = coerce_list(data.get("objectives"))
    state.analogical_state["actors"] = coerce_list(data.get("actors"))
    state.analogical_state["core_dynamics"] = coerce_list(data.get("core_dynamics"))
    state.analogical_state["structural_type"] = coerce_text(data.get("structural_type"))

async def run_analogical_domain_search_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("ANALOGICAL", "Searching for isomorphic source domains...", state)
    raw, _ = await services.call_llm(
        role="systemic",
        system_prompt=phases.ANALOGICAL_DOMAIN_SEARCH_SYSTEM,
        user_prompt=phases.analogical_domain_search_prompt(state),
        state=state
    )
    try:
        data = extract_json(raw)
    except ParseError as exc:
        data = degraded("analogical.domain_search", {}, exc=exc, state=state)
    _raw_domains = data.get("source_domains", [])
    state.analogical_state["source_domains"] = _raw_domains if isinstance(_raw_domains, list) else []

async def run_analogical_mapping_phase(state: PipelineState, services: WorkflowServices) -> None:
    if not state.analogical_state.get("source_domains"):
        services.log("ANALOGICAL", "No source domain found — skipping mapping.", state)
        degraded(
            "analogical.no_source_domain", None, exc=ValueError("no source domain found"),
            state=state, detail="no analogy was mapped or transferred",
        )
        return
    services.log("ANALOGICAL", "Mapping source domain elements to target problem...", state)
    raw, _ = await services.call_llm(
        role="systemic",
        system_prompt=phases.ANALOGICAL_MAPPING_SYSTEM,
        user_prompt=phases.analogical_mapping_prompt(state),
        state=state
    )
    try:
        data = extract_json(raw)
    except ParseError as exc:
        data = degraded("analogical.mapping", {}, exc=exc, state=state)
    _raw_mappings = data.get("analogy_mappings", [])
    state.analogical_state["analogy_mappings"] = _raw_mappings if isinstance(_raw_mappings, list) else []
    state.analogical_state["unmapped_elements"] = coerce_list(data.get("unmapped_elements"))
    state.analogical_state["mapping_quality"] = coerce_text(data.get("mapping_quality"))

async def run_analogical_transfer_phase(state: PipelineState, services: WorkflowServices) -> None:
    if not state.analogical_state.get("source_domains"):
        services.log("ANALOGICAL", "No source domain found — skipping transfer.", state)
        return
    services.log("ANALOGICAL", "Transferring and adapting solution from source domain...", state)
    raw, _ = await services.call_llm(
        role="synthesis",
        system_prompt=phases.ANALOGICAL_TRANSFER_SYSTEM,
        user_prompt=phases.analogical_transfer_prompt(state),
        state=state
    )
    try:
        data = extract_json(raw)
    except ParseError as exc:
        data = degraded("analogical.transfer", {}, exc=exc, state=state)

    state.analogical_state["transferred_solution"] = coerce_text(data.get("transferred_solution"))
    state.analogical_state["transfer_steps"] = coerce_list(data.get("transfer_steps"))
    state.analogical_state["adaptations_required"] = coerce_list(data.get("adaptations_required"))
    state.analogical_state["broken_analogies"] = coerce_list(data.get("broken_analogies"))
    state.analogical_state["transfer_confidence"] = coerce_text(data.get("confidence"))
    state.analogical_state["caveats"] = coerce_list(data.get("caveats"))
