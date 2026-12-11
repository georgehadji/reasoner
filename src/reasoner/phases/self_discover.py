from __future__ import annotations

import json

from reasoner.core.constants import JSON_ONLY_FOOTER
from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._shared import (
    _wrap_external_content,
    _wrap_user_input,
    get_language_instruction,
)

# The 39 reasoning modules of Self-Discover (Zhou et al. 2024, Table 2), keyed
# by a short name the Select step must return. Names are ours; text is the paper's.
SD_REASONING_MODULES: dict[str, str] = {
    "experiment": "How could I devise an experiment to help solve that problem?",
    "idea_list": (
        "Make a list of ideas for solving this problem, and apply them one by one to the "
        "problem to see if any progress can be made."
    ),
    "measure_progress": "How could I measure progress on this problem?",
    "simplify": "How can I simplify the problem so that it is easier to solve?",
    "key_assumptions": "What are the key assumptions underlying this problem?",
    "risks_of_solutions": "What are the potential risks and drawbacks of each solution?",
    "alternative_perspectives": (
        "What are the alternative perspectives or viewpoints on this problem?"
    ),
    "long_term_implications": (
        "What are the long-term implications of this problem and its solutions?"
    ),
    "decompose": "How can I break down this problem into smaller, more manageable parts?",
    "critical_thinking": (
        "Critical Thinking: This style involves analyzing the problem from different "
        "perspectives, questioning assumptions, and evaluating the evidence or information "
        "available. It focuses on logical reasoning, evidence-based decision-making, and "
        "identifying potential biases or flaws in thinking."
    ),
    "creative_thinking": (
        "Try creative thinking, generate innovative and out-of-the-box ideas to solve the "
        "problem. Explore unconventional solutions, thinking beyond traditional boundaries, "
        "and encouraging imagination and originality."
    ),
    "collaboration": (
        "Seek input and collaboration from others to solve the problem. Emphasize teamwork, "
        "open communication, and leveraging the diverse perspectives and expertise of a group"
        " to come up with effective solutions."
    ),
    "systems_thinking": (
        "Use systems thinking: Consider the problem as part of a larger system and "
        "understanding the interconnectedness of various elements. Focuses on identifying the"
        " underlying causes, feedback loops, and interdependencies that influence the "
        "problem, and developing holistic solutions that address the system as a whole."
    ),
    "risk_analysis": (
        "Use Risk Analysis: Evaluate potential risks, uncertainties, and tradeoffs associated"
        " with different solutions or approaches to a problem. Emphasize assessing the "
        "potential consequences and likelihood of success or failure, and making informed "
        "decisions based on a balanced analysis of risks and benefits."
    ),
    "reflective_thinking": (
        "Use Reflective Thinking: Step back from the problem, take the time for introspection"
        " and self-reflection. Examine personal biases, assumptions, and mental models that "
        "may influence problem-solving, and being open to learning from past experiences to "
        "improve future approaches."
    ),
    "core_issue": "What is the core issue or problem that needs to be addressed?",
    "underlying_causes": "What are the underlying causes or factors contributing to the problem?",
    "past_attempts": (
        "Are there any potential solutions or strategies that have been tried before? If yes,"
        " what were the outcomes and lessons learned?"
    ),
    "obstacles": (
        "What are the potential obstacles or challenges that might arise in solving this "
        "problem?"
    ),
    "relevant_data": (
        "Are there any relevant data or information that can provide insights into the "
        "problem? If yes, what data sources are available, and how can they be analyzed?"
    ),
    "stakeholders": (
        "Are there any stakeholders or individuals who are directly affected by the problem? "
        "What are their perspectives and needs?"
    ),
    "resources": (
        "What resources (financial, human, technological, etc.) are needed to tackle the "
        "problem effectively?"
    ),
    "success_measures": (
        "How can progress or success in solving the problem be measured or evaluated?"
    ),
    "metrics": "What indicators or metrics can be used?",
    "technical_or_conceptual": (
        "Is the problem a technical or practical one that requires a specific expertise or "
        "skill set? Or is it more of a conceptual or theoretical problem?"
    ),
    "physical_constraint": (
        "Does the problem involve a physical constraint, such as limited resources, "
        "infrastructure, or space?"
    ),
    "human_behavior": (
        "Is the problem related to human behavior, such as a social, cultural, or "
        "psychological issue?"
    ),
    "decision_under_uncertainty": (
        "Does the problem involve decision-making or planning, where choices need to be made "
        "under uncertainty or with competing objectives?"
    ),
    "analytical": (
        "Is the problem an analytical one that requires data analysis, modeling, or "
        "optimization techniques?"
    ),
    "design_challenge": (
        "Is the problem a design challenge that requires creative solutions and innovation?"
    ),
    "systemic_issue": (
        "Does the problem require addressing systemic or structural issues rather than just "
        "individual instances?"
    ),
    "time_sensitive": (
        "Is the problem time-sensitive or urgent, requiring immediate attention and action?"
    ),
    "typical_solutions": (
        "What kinds of solution typically are produced for this kind of problem "
        "specification?"
    ),
    "guess_other_solutions": (
        "Given the problem specification and the current best solution, have a guess about "
        "other possible solutions."
    ),
    "assume_wrong": (
        "Let's imagine the current best solution is totally wrong, what other ways are there "
        "to think about the problem specification?"
    ),
    "modify_best": (
        "What is the best way to modify this current best solution, given what you know about"
        " these kinds of problem specification?"
    ),
    "new_solution": (
        "Ignoring the current best solution, create an entirely new solution to the problem."
    ),
    "step_by_step": "Let's think step by step.",
    "step_by_step_plan": (
        "Let's make a step by step plan and implement it with good notation and explanation."
    ),
}

# Used when Select fails or returns no known module, so Implement never runs bare.
SD_DEFAULT_MODULES = ("decompose", "critical_thinking", "key_assumptions", "step_by_step_plan")

SD_SELECT_SYSTEM = (
    "You are a meta-reasoning architect. Given a problem, select the reasoning modules "
    "that are most appropriate from the available inventory. " + JSON_ONLY_FOOTER
)

# The module inventory is fixed data from this file, not model or user text.
_SD_INVENTORY = "\n".join(f'- {name}: {text}' for name, text in SD_REASONING_MODULES.items())

def sd_select_prompt(state: PipelineState) -> str:
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Available reasoning modules:\n{_SD_INVENTORY}\n\n'
        f'Select 3-5 modules that are MOST relevant to this problem. Use each module name '
        f'exactly as written before the colon. '
        f'Explain why each is needed and in what order they should be applied.\n\n'
        f'Output JSON: {{"selected_modules": [{{'
        f'"module": "<module_name>", '
        f'"rationale": "<why needed>", '
        f'"order": 1'
        f'}}], '
        f'"composition_strategy": "<how modules interact>"}}'
    )

SD_ADAPT_SYSTEM = (
    "You are a prompt engineer. Adapt the selected reasoning modules into concrete prompts "
    "and instructions for the current problem. " + JSON_ONLY_FOOTER
)

def sd_adapt_prompt(state: PipelineState) -> str:
    modules = state.self_discover_state.get("selected_modules", [])
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Selected Modules: {_wrap_external_content(json.dumps(modules, indent=2))}\n\n'
        f'Adapt each selected module into a concrete instruction or prompt '
        f'specific to this problem. The adapted instructions should be actionable '
        f'and clearly define inputs/outputs for each module.\n\n'
        f'Output JSON: {{"adapted_modules": [{{'
        f'"module": "<module_name>", '
        f'"instruction": "<concrete instruction>", '
        f'"input": "<what this module receives>", '
        f'"output": "<what this module produces>"'
        f'}}]}}'
    )

SD_IMPLEMENT_SYSTEM = (
    "You are an execution engine. Execute the adapted reasoning modules in sequence "
    "and synthesize their outputs into a final answer. " + JSON_ONLY_FOOTER
)

def sd_implement_prompt(state: PipelineState) -> str:
    adapted = state.self_discover_state.get("adapted_modules", [])
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Adapted Module Instructions: {_wrap_external_content(json.dumps(adapted, indent=2))}\n\n'
        f'Execute each module in sequence, passing outputs from one to the next. '
        f'After all modules complete, synthesize their collective output into a '
        f'coherent final answer. Document the contribution of each module.\n\n'
        f'Output JSON: {{"module_outputs": [{{'
        f'"module": "<name>", '
        f'"output": "<result>"'
        f'}}], '
        f'"final_answer": "<synthesized answer>", '
        f'"module_attribution": {{"<module>": "<contribution summary>"}}, '
        f'"confidence": 0.85}}'
    )
