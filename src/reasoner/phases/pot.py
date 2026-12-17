from __future__ import annotations

from reasoner.core.constants import JSON_ONLY_FOOTER
from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._shared import (
    _wrap_external_content,
    _wrap_user_input,
    get_language_instruction,
)

POT_GENERATE_SYSTEM = (
    "You are an expert programmer. Generate Python code to solve the given quantitative problem. "
    "The code should be self-contained, use only standard library, and include comments. "
    + JSON_ONLY_FOOTER
)

def pot_generate_prompt(state: PipelineState) -> str:
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Write Python code to solve this problem computationally. '
        f'The code must be self-contained, use only Python standard library, '
        f'and handle edge cases. Include print statements for the final result. '
        f'Also provide a brief explanation of the approach.\n\n'
        f'Output JSON: {{"code": "<python code as string>", '
        f'"explanation": "<approach explanation>", '
        f'"expected_output_type": "<number|list|dict|boolean>"}}'
    )

def pot_repair_prompt(state: PipelineState, code: str, stderr: str) -> str:
    """The failed program and its error, for one repair attempt."""
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'This Python code failed when executed.\n\n'
        f'Code:\n{_wrap_external_content(code)}\n\n'
        f'Error output:\n{_wrap_external_content(stderr)}\n\n'
        f'Fix the code so it runs and solves the problem. The same rules apply: '
        f'self-contained, Python standard library only, print the final result.\n\n'
        f'Output JSON: {{"code": "<python code as string>", '
        f'"explanation": "<what was wrong and how it was fixed>", '
        f'"expected_output_type": "<number|list|dict|boolean>"}}'
    )

POT_INTERPRET_SYSTEM = (
    "You are an analytical interpreter. Given code execution results, explain what they mean "
    "in the context of the original problem. " + JSON_ONLY_FOOTER
)

POT_PROMPT_OUTPUT_CHARS = 8_000


def pot_interpret_prompt(state: PipelineState) -> str:
    code = state.pot_state.get("code", "")
    output = state.pot_state.get("execution_output", "")
    error = state.pot_state.get("execution_error", "")
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Original Problem: {_wrap_user_input(state.problem)}\n\n'
        # Model-written code and its output are untrusted, and the sandbox
        # returns up to 64 KB per stream: wrap all three, clip the output.
        f'Generated Code:\n{_wrap_external_content(code)}\n\n'
        f'Execution Output:\n{_wrap_external_content(output[:POT_PROMPT_OUTPUT_CHARS])}\n\n'
        f'Error (if any): {_wrap_external_content(error[:POT_PROMPT_OUTPUT_CHARS])}\n\n'
        f'Interpret the execution results in the context of the original problem. '
        f'Explain what the output means, whether it fully answers the problem, '
        f'and what limitations or caveats exist.\n\n'
        f'Output JSON: {{"interpretation": "<explanation>", '
        f'"answer": "<final answer to the problem>", '
        f'"caveats": ["<caveat>"], '
        f'"confidence": 0.9}}'
    )
