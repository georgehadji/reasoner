from __future__ import annotations

import json

from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._shared import (
    _wrap_external_content,
    _wrap_user_input,
    get_language_instruction,
)

SOCRATIC_QUESTION_SYSTEM = "You are an analytical assistant. Ask probing questions to expose contradictions. Do not answer. Output ONLY valid JSON."

def socratic_question_prompt(state: PipelineState) -> str:
    return f'{get_language_instruction(state)}\n\nProblem: {_wrap_user_input(state.problem)}\n\nGenerate 3-4 questions to challenge its assumptions.\n\nOutput JSON: {{"questions": [{{"id": "Q1", "text": "...", "target_assumption": "..."}}]}}'

def _dialogue_block(state: PipelineState) -> str:
    ss = state.socratic_state
    dialogue = {"questions": ss.get("questions", []), "answers": ss.get("answers", [])}
    return f'Dialogue so far:\n{_wrap_external_content(json.dumps(dialogue, indent=2))}\n\n'

def socratic_followup_prompt(state: PipelineState) -> str:
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'{_dialogue_block(state)}'
        f'Examine the answers, not the original problem. Ask 1-3 follow-up questions that '
        f'probe an assumption an answer relies on, or a contradiction between answers or '
        f'within one. If the answers leave no contradiction or unexamined assumption, '
        f'set aporia_remaining to false and return no questions.\n\n'
        f'Output JSON: {{"aporia_remaining": true, "questions": [{{"id": "Q1", "text": "...", '
        f'"target_assumption": "<the answer and assumption it probes>"}}]}}'
    )

SOCRATIC_ANSWER_SYSTEM = "You are an analytical assistant. Answer honestly and identify where your logic breaks. Output ONLY valid JSON."

def socratic_answer_prompt(state: PipelineState, questions: list | None = None) -> str:
    """Answers to *questions*, or to the first round's when None.

    A follow-up round passes its own questions and sees the dialogue so far,
    since they probe the earlier answers.
    """
    context = ""
    if questions is None:
        questions = state.socratic_state.get("questions", [])
    else:
        context = _dialogue_block(state)
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'{context}'
        f'Socratic Questions:\n{_wrap_external_content(json.dumps(questions, indent=2))}\n\n'
        f'Attempt to answer, noting any contradictions (\'aporia\').\n\n'
        f'Output JSON: {{"answers": [{{"question_id": "Q1", "answer": "...", '
        f'"contradiction_found": "..."}}]}}'
    )
