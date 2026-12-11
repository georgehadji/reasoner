"""Iterative Critique (LLM Debate) — Adversarial Refinement Strategy.

Generator-critic loop with convergence detection.
Implements "Adapt the interface, not the model" — runtime harness
adaptation via prompt orchestration instead of model fine-tuning.

Author: DeepSeek TUI — June 2026
"""

from __future__ import annotations

import time

from reasoner.application.flows.base import (
    PhaseStep,
    WorkflowServices,
    WorkflowStrategy,
    next_round_fits,
)
from reasoner.application.flows.iterative_critique_phases import (
    MAX_ROUNDS,
    AdversarialRound,
    NextStep,
    apply_generator_output,
    check_convergence,
    next_step,
    run_critic_phase,
    run_generator_phase,
    run_synthesis_phase,
)
from reasoner.application.services.serializers import _ser_5, _ser_synthesis
from reasoner.core.constants import IC_MAX_CONSECUTIVE_DEGRADED
from reasoner.core.constants_limits import IC_TIME_BUDGET_FRACTION, get_phase_timeout
from reasoner.core.degrade import degraded
from reasoner.domain.pipeline_state import PipelineState

# Module-level so tests can drive a fake clock.
_clock = time.monotonic

_DEBATE_PHASE = "Adversarial Debate"


class IterativeCritiqueFlow(WorkflowStrategy):
    """Adversarial debate: generator ↔ critic loop until convergence."""

    def get_phases(self, state: PipelineState) -> list[PhaseStep]:
        return [
            # Non-critical so a timeout keeps the rounds already finished. A debate
            # with no finished round fails in Synthesis, which is critical (WS2-1).
            PhaseStep(3, _DEBATE_PHASE, self._run_debate_loop, _ser_5, critical=False),
            PhaseStep(4, "Synthesis", run_synthesis_phase, _ser_synthesis, critical=True),
        ]

    async def _run_debate_loop(self, state: PipelineState, services: WorkflowServices) -> None:
        """Execute the generator-critic loop with convergence detection."""
        if not hasattr(state, 'adversarial_rounds') or state.adversarial_rounds is None:
            state.adversarial_rounds: list[AdversarialRound] = []

        round_num = 0
        # The phase timeout cancels the whole phase, rounds already finished
        # included. Stop before a round that, as slow as the slowest so far,
        # would not finish inside it, and keep the best answer reached.
        started = _clock()
        budget = get_phase_timeout(_DEBATE_PHASE) * IC_TIME_BUDGET_FRACTION
        durations: list[float] = []

        while round_num < MAX_ROUNDS:
            if not next_round_fits(durations, _clock() - started, budget):
                state.adversarial_convergence_round = round_num
                state.adversarial_convergence_reason = "time_budget"
                state.adversarial_converged = False
                services.log(
                    "IC",
                    f"Debate stopped after round {round_num}: another round "
                    f"would not finish inside the "
                    f"{get_phase_timeout(_DEBATE_PHASE):.0f}s phase limit",
                    state,
                )
                break
            round_start = _clock()
            round_num += 1
            services.log("IC", f"--- Round {round_num}/{MAX_ROUNDS} ---", state)

            # Generator: produce or revise answer
            if round_num == 1:
                gen = await run_generator_phase(state, services, round_num=round_num)
            else:
                prev_round = state.adversarial_rounds[-1]
                if next_step(prev_round.verdict) is NextStep.REGENERATE:
                    gen = await run_generator_phase(
                        state, services, round_num=round_num, rejected=prev_round
                    )
                else:
                    gen = await run_generator_phase(
                        state, services,
                        previous_answer=prev_round.answer,
                        flaws=prev_round.flaws_identified,
                        round_num=round_num,
                    )

            # Critic: evaluate the answer
            critic_round = await run_critic_phase(state, services, gen.answer, round_num)
            apply_generator_output(critic_round, gen)
            state.adversarial_rounds.append(critic_round)
            durations.append(_clock() - round_start)

            # Check convergence
            converged, reason = check_convergence(state.adversarial_rounds)
            services.log("IC", f"Convergence: {converged} ({reason})", state)

            if converged:
                state.adversarial_convergence_round = round_num
                state.adversarial_convergence_reason = reason
                if reason == "critic_unavailable":
                    # The debate stopped; it did not converge. Say so in the
                    # state, the run's degradations and the event stream.
                    state.adversarial_converged = False
                    degraded(
                        "ic.critic",
                        None,
                        exc=RuntimeError("debate rounds returned unusable output"),
                        state=state,
                        detail=(
                            f"{IC_MAX_CONSECUTIVE_DEGRADED} consecutive rounds, "
                            f"stopped at round {round_num}"
                        ),
                    )
                    state.pending_events.append({
                        "type": "phase_warning",
                        "message": (
                            "The critic or generator repeatedly returned unusable output; "
                            "the debate ended early and the answer was not independently reviewed."
                        ),
                    })
                    services.log(
                        "IC", f"Debate stopped at round {round_num}: critic unavailable", state
                    )
                else:
                    # Max rounds, plateau and stalemate end the debate without agreement.
                    state.adversarial_converged = reason == "critic_accepted"
                    outcome = "converged" if state.adversarial_converged else f"stopped ({reason})"
                    services.log("IC", f"Debate {outcome} at round {round_num}", state)
                break
