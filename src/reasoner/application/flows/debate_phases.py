"""Debate phase logic."""

from __future__ import annotations

import asyncio
import logging

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices, require_survivors
from reasoner.core.constants import TRUNCATION
from reasoner.core.exceptions import PhaseError
from reasoner.domain.pipeline_state import PipelineState
from reasoner.parsing import ParseError, _parse_critique_scores, extract_json

logger = logging.getLogger(__name__)

async def run_debate_opening_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("DEBATE", "Round 1: Opening Statements", state)

    stance_a = "In favor of the primary premise or proposing a proactive solution."
    stance_b = "Opposed to the primary premise or proposing a cautious/alternative approach."

    async def _get_opening(side: str, stance: str):
        raw, _ = await services.call_llm(
            role="constructive" if side=="A" else "destructive",
            system_prompt=phases.DEBATE_OPENING_SYSTEM,
            user_prompt=phases.debate_opening_prompt(state, side, stance),
            state=state
        )
        data = extract_json(raw)
        # extract_json("") is {}: without this an empty reply counted as a
        # surviving opening (audit 4, finding 7).
        if not str(data.get("content") or "").strip():
            raise PhaseError(
                f"Debate opening '{side}' returned no statement.",
                phase=2, phase_name="Opening Statements",
            )
        return data

    results = await asyncio.gather(_get_opening("A", stance_a), _get_opening("B", stance_b), return_exceptions=True)
    statements = []
    failures: list[str] = []
    causes: list[BaseException] = []
    for side, r in zip(["A", "B"], results, strict=True):
        if isinstance(r, Exception):
            causes.append(r)
            msg = f"Debate opening '{side}' failed: {r}"
            services.log("DEBATE", msg, state)
            state.errors.append(msg)
            failures.append(msg)
        else:
            statements.append(r)
    require_survivors(
        statements, failures, phase=2, phase_name="Opening Statements", causes=causes
    )
    state.debate_rounds.append({"round": 1, "type": "opening", "statements": statements})

async def run_debate_rebuttal_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("DEBATE", "Round 2: Rebuttals", state)
    opening_statements = state.debate_rounds[0].get('statements', []) if state.debate_rounds else []
    if len(opening_statements) < 2:
        msg = f"Debate rebuttal skipped: only {len(opening_statements)} opening statement(s) available"
        services.log("DEBATE", msg, state)
        state.errors.append(msg)
        return

    statement_a = opening_statements[0].get('content', '') if opening_statements[0] else ''
    statement_b = opening_statements[1].get('content', '') if len(opening_statements) > 1 and opening_statements[1] else ''

    if not statement_a or not statement_b:
        msg = "Debate rebuttal skipped: missing content in one or both opening statements."
        services.log("DEBATE", msg, state)
        state.errors.append(msg)
        return

    async def _get_rebuttal(side: str, opponent_statement: str):
        try:
            raw, _ = await services.call_llm(
                role="constructive" if side=="A" else "destructive",
                system_prompt=phases.DEBATE_REBUTTAL_SYSTEM,
                user_prompt=phases.debate_rebuttal_prompt(state, side, opponent_statement),
                state=state
            )
            data = extract_json(raw)
            if "rebuttal_content" not in data:
                services.log("DEBATE", f"Warning: 'rebuttal_content' missing in Side {side}'s response.", state)
            return data
        except Exception as e:
            services.log("DEBATE", f"Error during rebuttal extraction for Side {side}: {e}", state)
            return None

    results = await asyncio.gather(_get_rebuttal("A", statement_b), _get_rebuttal("B", statement_a), return_exceptions=True)
    rebuttals = []
    for side, r in zip(["A", "B"], results, strict=True):
        if isinstance(r, Exception):
            msg = f"Debate rebuttal '{side}' failed: {r}"
            services.log("DEBATE", msg, state)
            state.errors.append(msg)
        elif r is None:
            msg = f"Debate rebuttal '{side}' returned empty data."
            services.log("DEBATE", msg, state)
            state.errors.append(msg)
        else:
            r["side"] = side
            rebuttals.append(r)

    if rebuttals:
        state.debate_rounds.append({"round": 2, "type": "rebuttal", "rebuttals": rebuttals})
    else:
        services.log("DEBATE", "No valid rebuttals generated. Skipping appending round 2.", state)

async def run_debate_cross_examine_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("DEBATE", "Running cross-examination...", state)
    side_a_claims = []
    side_b_claims = []
    for rd in state.debate_rounds:
        if rd.get("type") == "rebuttal":
            for rebuttal_entry in rd.get("rebuttals", []):
                # A null or missing rebuttal is no claim, not a crash (audit 4, S11).
                text = str(rebuttal_entry.get("rebuttal_content") or "").strip()
                if not text:
                    continue
                if rebuttal_entry.get("side") == "A":
                    side_a_claims.append(text[:TRUNCATION.CONTENT])
                elif rebuttal_entry.get("side") == "B":
                    side_b_claims.append(text[:TRUNCATION.CONTENT])
    # A side whose opponent produced no rebuttal has nothing to examine: the
    # call would be paid for on an empty claim list.
    tasks = [
        services.call_llm(
            role="constructive" if side == "A" else "destructive",
            system_prompt=phases.DEBATE_CROSS_SYSTEM,
            user_prompt=phases.debate_cross_examine_prompt(state, side, claims),
            state=state
        )
        for side, claims in (("A", side_b_claims), ("B", side_a_claims))
        if claims
    ]
    if not tasks:
        services.log("DEBATE", "Cross-examination skipped: no rebuttal claims to examine.", state)
        return
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for r in results:
        if isinstance(r, Exception):
            services.log("DEBATE", f"Cross-examine error: {r}", state)
            state.errors.append(f"Debate cross-examine failed: {r}")
            continue
        raw, _ = r
        # Per side: one unparseable reply must not drop the other side's result.
        try:
            data = extract_json(raw)
        except ParseError as exc:
            services.log("DEBATE", f"Cross-examine parse error: {exc}", state)
            state.errors.append(f"Debate cross-examine: parse error: {exc}")
            continue
        state.debate_rounds.append({
            "round": 3,
            "type": "cross_examination",
            "challenges": data,
        })

async def run_debate_judge_phase(state: PipelineState, services: WorkflowServices) -> None:
    # A retried judge must not see, or duplicate, its own earlier verdict.
    state.debate_rounds = [r for r in state.debate_rounds if r.get("type") != "judgment"]
    if not state.debate_rounds:
        msg = "Debate judging skipped: no rounds in transcript"
        services.log("DEBATE", msg, state)
        state.errors.append(msg)
        return
    openings = [
        s for rd in state.debate_rounds if rd.get("type") == "opening"
        for s in rd.get("statements", [])
        if isinstance(s, dict) and str(s.get("content") or "").strip()
    ]
    if len(openings) < 2:
        msg = f"Debate judging skipped: {len(openings)} of 2 opening statements available"
        services.log("DEBATE", msg, state)
        state.errors.append(msg)
        return
    services.log("DEBATE", "Round 3: Judging", state)
    raw, _ = await services.call_llm(
        role="systemic",
        system_prompt=phases.DEBATE_JUDGE_SYSTEM,
        user_prompt=phases.debate_judge_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.scores = _parse_critique_scores(data.get("scores", []))
    # Kept in the transcript, which synthesis (phases/_context.py) and the UI
    # already read; only the scores used to survive.
    winner = str(data.get("winner") or "")
    rationale = str(data.get("verdict_rationale") or "")
    if winner or rationale:
        state.debate_rounds.append({
            "round": 4,
            "type": "judgment",
            "winner": winner,
            "verdict_rationale": rationale,
            "summary": f"Winner: {winner or 'undeclared'}. {rationale}".strip(),
        })
