from __future__ import annotations

import json

from reasoner.core.constants import JSON_ONLY_FOOTER
from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._shared import (
    _wrap_external_content,
    _wrap_user_input,
    get_language_instruction,
)

COVE_DRAFT_SYSTEM = (
    "You are a knowledgeable analyst. Draft a comprehensive initial answer to the problem. "
    "Break your answer into explicit, verifiable claims. " + JSON_ONLY_FOOTER
)

def cove_draft_prompt(state: PipelineState) -> str:
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Draft an initial answer. Break it into explicit claims that can be independently verified. '
        f'For each claim, assign a confidence score (0.0-1.0).\n\n'
        f'Output JSON: {{"draft_answer": "<full answer text>", '
        f'"claims": [{{"claim": "<claim text>", "confidence": 0.8}}]}}'
    )

COVE_VERIFY_SYSTEM = (
    "You are a skeptical fact-checker. Given a draft answer with claims, generate specific, "
    "independent verification questions for EACH claim. Do not trust the original answer. " + JSON_ONLY_FOOTER
)

def cove_verify_prompt(state: PipelineState) -> str:
    draft = state.cove_state.get("draft_answer", "")
    claims = state.cove_state.get("claims", [])
    claims_json = json.dumps(claims, indent=2) if claims else "[]"
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Original Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Draft Answer:\n{_wrap_external_content(draft)}\n\n'
        f'Claims to verify:\n{claims_json}\n\n'
        f'For EACH claim above, generate 1-2 specific verification questions that would '
        f'independently test whether the claim is true. The questions must be answerable '
        f'without referring to the draft answer.\n\n'
        f'Output JSON: {{"verification_questions": [{{'
        f'"question": "<verification question>", '
        f'"target_claim": "<claim being tested>", '
        f'"expected_evidence_type": "<fact|statistic|authority|logic>"'
        f'}}]}}'
    )

COVE_ANSWER_SYSTEM = (
    "You are an independent researcher. Answer the verification question from your own "
    "knowledge. You are not shown the answer being checked, so do not guess at it. " + JSON_ONLY_FOOTER
)

def cove_answer_prompt(state: PipelineState, question: str) -> str:
    """One verification question, without the draft or the claim it tests.

    Factored CoVE (Dhuliawala et al. 2023): an answer that can see the
    draft tends to repeat it, so the claim text stays out of this prompt.
    """
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Original Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Answer this verification question independently, using your own knowledge.\n\n'
        f'Question: {_wrap_external_content(question)}\n\n'
        f'Output JSON: {{"answer": "<your independent answer>", '
        f'"confidence": 0.8, '
        f'"reasoning": "<why>"}}'
    )

COVE_REVISE_SYSTEM = (
    "You are a careful editor. Given a draft answer and independent verification results, "
    "revise the entire answer to correct errors. Each result pairs a draft claim with an "
    "answer given without seeing the draft: where the answer contradicts the claim, you MUST "
    "correct the claim. Add caveats where evidence is uncertain. " + JSON_ONLY_FOOTER
)

def cove_revise_prompt(state: PipelineState) -> str:
    draft = state.cove_state.get("draft_answer", "")
    answers = state.cove_state.get("verification_answers", [])
    answers_json = json.dumps(answers, indent=2) if answers else "[]"
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Original Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Draft Answer:\n{_wrap_external_content(draft)}\n\n'
        f'Independent Verification Results:\n{_wrap_external_content(answers_json)}\n\n'
        f'Revise the draft answer based on the verification results. Cross-check each '
        f'result: compare its answer with its target_claim. Correct any contradicted claims, '
        f'add caveats for insufficient evidence, '
        f'and strengthen supported claims. Document what changed and why.\n\n'
        f'Output JSON: {{"revised_answer": "<revised full answer>", '
        f'"changes_made": ["<change description>"], '
        f'"remaining_uncertainties": ["<uncertainty>"], '
        f'"upgraded_claims": ["<claim that was strengthened>"], '
        f'"retracted_claims": ["<claim that was removed or corrected>"]}}'
    )
