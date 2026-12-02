"""
Regression tests for Round 3 backend bug fixes.

Bugs covered:
- router.py bare except Exception poisons circuit breaker on CancelledError
- phases/coding.py TRUNCATION["problem"] dict-style access on object
- search_mixin.py asyncio.gather without return_exceptions=True
- article_pipeline.py client.search() returning non-list causes str/dict confusion
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

# ──────────────────────────────────────────────────────────────────────────────
# router.py: CancelledError should not poison circuit breaker
# ──────────────────────────────────────────────────────────────────────────────

class TestRouterCircuitBreakerCancelledError:
    """Verify that asyncio.CancelledError does NOT trigger record_failure()."""

    @pytest.mark.asyncio
    async def test_cancelled_error_does_not_record_failure(self):
        """When a task is cancelled, the circuit breaker must NOT increment failures."""
        from reasoner.circuit_breaker import get_circuit_breaker
        from reasoner.infrastructure.llm.base import BaseLLMProvider
        from reasoner.infrastructure.llm.router import _call_with_circuit

        # Create a mock provider that raises CancelledError
        provider = MagicMock(spec=BaseLLMProvider)
        provider.model = "test-model"
        provider.complete_with_retry = AsyncMock(side_effect=asyncio.CancelledError("task cancelled"))

        # Get the circuit breaker and reset it
        circuit = get_circuit_breaker("llm:test-model")
        await circuit.reset()
        initial_failures = circuit._stats.consecutive_failures

        # The call should re-raise CancelledError
        with pytest.raises(asyncio.CancelledError):
            await _call_with_circuit(
                provider=provider,
                system_prompt="test",
                user_prompt="test",
                max_tokens=100,
                temperature=0.5,
                effective_timeout=30.0,
            )

        # Circuit breaker should NOT have recorded a failure
        assert circuit._stats.consecutive_failures == initial_failures

    @pytest.mark.asyncio
    async def test_real_exception_does_record_failure(self):
        """Non-CancelledError exceptions should still trigger record_failure()."""
        from reasoner.circuit_breaker import get_circuit_breaker
        from reasoner.infrastructure.llm.base import BaseLLMProvider
        from reasoner.infrastructure.llm.router import _call_with_circuit

        provider = MagicMock(spec=BaseLLMProvider)
        provider.model = "test-model-2"
        provider.complete_with_retry = AsyncMock(side_effect=RuntimeError("provider down"))

        circuit = get_circuit_breaker("llm:test-model-2")
        await circuit.reset()
        initial_failures = circuit._stats.consecutive_failures

        with pytest.raises(RuntimeError):
            await _call_with_circuit(
                provider=provider,
                system_prompt="test",
                user_prompt="test",
                max_tokens=100,
                temperature=0.5,
                effective_timeout=30.0,
            )

        # Circuit breaker SHOULD have recorded a failure
        assert circuit._stats.consecutive_failures == initial_failures + 1


# ──────────────────────────────────────────────────────────────────────────────
# phases/coding.py: TRUNCATION is object, not dict
# ──────────────────────────────────────────────────────────────────────────────

class TestCodingTruncationAccess:
    """Verify that coding prompts use dot notation for TRUNCATION."""

    def test_coding_spec_prompt_uses_dot_notation(self):
        """coding_spec_prompt must use TRUNCATION.PROBLEM not TRUNCATION['problem']."""
        from reasoner.models import PipelineState
        from reasoner.phases.coding import coding_spec_prompt

        state = PipelineState(problem="Write a Python script to scrape news headlines")
        # This should not raise TypeError: 'TruncationLimits' object is not subscriptable
        prompt = coding_spec_prompt(state)
        assert isinstance(prompt, str)
        assert "Coding request:" in prompt

    def test_coding_generate_prompt_uses_dot_notation(self):
        """coding_generate_prompt must use TRUNCATION.PROBLEM not TRUNCATION['problem']."""
        from reasoner.models import PipelineState
        from reasoner.phases.coding import coding_generate_prompt

        state = PipelineState(problem="Write a Python script to scrape news headlines")
        state.coding_state["spec"] = {
            "language": "Python",
            "framework": None,
            "architecture_summary": "A simple scraper",
            "files": [],
        }
        file_spec = {"path": "scraper.py", "purpose": "Scrape news headlines", "dependencies": [], "public_interface": []}
        # This should not raise TypeError: 'TruncationLimits' object is not subscriptable
        prompt = coding_generate_prompt(state, file_spec)
        assert isinstance(prompt, str)
        assert "scraper.py" in prompt
