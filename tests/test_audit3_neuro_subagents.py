"""Third defect audit (2026-12-16): neuro cache, subagents, event replay.

N-1  An embedder fallback wrote vectors of another size into a tenant's index;
     the mixed matrix raised on every later load and the memory went dark.
E-1  An empty embedding counted as success: stored, never searchable, no fallback.
B-1  A subagent reply that failed to parse lost its already-billed cost.
P-1  An unreadable stored event was dropped, so replay rebuilt a shorter history.
(H-1 is in tests/test_synthesis_hyperagent.py; L-1, the removed L3 scan,
in tests/test_neuro_cache_wiring.py.)
"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import AsyncMock, patch

import pytest

from reasoner.core.events.domain_events import PipelineEventType, make_event
from reasoner.infrastructure.llm.ports import DegradedLLMResponse
from reasoner.infrastructure.persistence.event_store import EventStore
from reasoner.infrastructure.persistence.postgres_store import PostgreSQLEventStore
from reasoner.models import PipelineState
from reasoner.neuro.cache import L1Cache, L2Index
from reasoner.neuro.config import CacheConfig, ProviderConfig, ResilientProviderConfig
from reasoner.neuro.providers import ResilientEmbedding
from reasoner.subagents.base import PhaseSubAgent
from reasoner.subagents.enhancement.ambiguity_detector import AmbiguityDetectorSubAgent
from reasoner.subagents.enhancement.context_enricher import ContextEnricherSubAgent
from reasoner.subagents.enhancement.scope_narrower import ScopeNarrowerSubAgent
from reasoner.subagents.synthesis.consensus_mapper import ConsensusMapperSubAgent
from reasoner.subagents.synthesis.contradiction_resolver import ContradictionResolverSubAgent
from reasoner.subagents.synthesis.evidence_weighter import EvidenceWeighterSubAgent
from reasoner.subagents.synthesis.synthesis_writer import SynthesisWriterSubAgent

pytestmark = pytest.mark.unit

PRIMARY = [1.0, 0.0, 0.0, 0.0]
FALLBACK = [1.0, 0.0]


@pytest.mark.parametrize("tier", [L1Cache, L2Index])
async def test_a_fallback_embedding_of_another_size_keeps_the_tenant_loadable(tmp_path, tier):
    index = tier(tmp_path, CacheConfig())
    await index.add("primary", "s", PRIMARY, {"schema_version": 1})
    await index.add("fallback", "s", FALLBACK, {"schema_version": 1})

    reloaded = tier(tmp_path, CacheConfig())  # raised ValueError on the ragged matrix

    assert [h.content for h in reloaded.search(PRIMARY)] == ["primary"]
    assert [h.content for h in reloaded.search(FALLBACK)] == ["fallback"]
    assert reloaded.search([1.0, 0.0, 0.0]) == [], "no stored vector of that size"


async def test_an_empty_embedding_falls_back_instead_of_counting_as_success():
    resilient = ResilientEmbedding(ResilientProviderConfig(
        primary=ProviderConfig(provider="openai", model="text-embedding-3-small", api_key="x"),
        fallbacks=[ProviderConfig(provider="ollama", model="nomic-embed-text",
                                  api_base="http://localhost:11434")],
    ))
    resilient.primary.embed = AsyncMock(return_value=[])
    resilient.fallbacks[0].embed = AsyncMock(return_value=[0.1, 0.2])

    assert await resilient.embed("text") == [0.1, 0.2]
    assert resilient.failed_over is True



async def test_a_blank_text_is_not_sent_and_does_not_trip_the_breaker():
    resilient = ResilientEmbedding(ResilientProviderConfig(
        primary=ProviderConfig(provider="openai", model="text-embedding-3-small", api_key="x"),
        circuit_breaker_threshold=1,
    ))
    resilient.primary.embed = AsyncMock(return_value=[])

    assert await resilient.embed("   ") == []
    resilient.primary.embed.assert_not_called()
    assert resilient.breaker.is_open is False

class _JsonAgent(PhaseSubAgent):
    AGENT_NAME = "audit3"
    ROLE = "synthesis"
    MAX_TOKENS = 64

    def _build_prompt(self, state):
        return ("system", "user")

    def _parse_result(self, raw):
        return json.loads(raw)


def _router(raw: str) -> AsyncMock:
    router = AsyncMock()
    router.call.return_value = (
        raw, {"input_tokens": 10, "output_tokens": 20, "cost_usd": 0.003, "model": "m"},
    )
    return router


async def test_a_word_for_confidence_keeps_the_result_and_books_the_cost():
    state = PipelineState(problem="p")
    out = await _JsonAgent().execute(state, _router('{"answer": "ok", "confidence": "high"}'))

    assert out.error is None
    assert out.result["answer"] == "ok"
    assert out.confidence == 0.0
    assert state.total_cost_usd == pytest.approx(0.003)


@pytest.mark.parametrize("label", ['"high"', "null"])
@pytest.mark.parametrize("agent_class", [
    AmbiguityDetectorSubAgent, ContextEnricherSubAgent, ScopeNarrowerSubAgent,
    ConsensusMapperSubAgent, ContradictionResolverSubAgent, EvidenceWeighterSubAgent,
    SynthesisWriterSubAgent,
])
async def test_every_subagent_keeps_its_reply_when_confidence_is_no_number(agent_class, label):
    out = await agent_class().execute(
        PipelineState(problem="p"),
        _router('{"rationale": "why", "confidence": %s}' % label),
    )
    assert out.error is None
    assert out.result["rationale"] == "why"
    assert out.confidence == 0.0


async def test_an_unparseable_reply_still_books_the_cost():
    state = PipelineState(problem="p")
    out = await _JsonAgent().execute(state, _router("not json"))

    assert out.error and out.error.startswith("unparseable reply")
    assert out.tokens_in == 10
    assert state.total_cost_usd == pytest.approx(0.003)


async def test_a_degraded_reply_books_the_spend_the_router_carried():
    state = PipelineState(problem="p")
    router = AsyncMock()
    router.call.return_value = (
        DegradedLLMResponse(text="", error="timed out",
                            metadata={"model": "m", "discarded_cost_usd": 0.004}),
        {},
    )
    out = await _JsonAgent().execute(state, router)

    assert out.error == "timed out"
    assert state.total_cost_usd == pytest.approx(0.004)


async def test_replay_drops_a_field_the_event_class_no_longer_declares(tmp_path):
    """Schema drift is not corruption: one renamed field used to fail the whole history."""
    store = EventStore(tmp_path / "e.db")
    await store.save_events([
        make_event(PipelineEventType.PIPELINE_STARTED, aggregate_id="p1", version=1, problem="x"),
    ])
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE events SET payload = json_set(payload, '$.retired_field', 1)"
            " WHERE aggregate_id = 'p1'"
        )

    [event] = await store.get_events("p1")
    assert event.problem == "x"


async def test_sqlite_replay_refuses_an_unreadable_event(tmp_path):
    store = EventStore(tmp_path / "e.db")
    await store.save_events([
        make_event(PipelineEventType.PIPELINE_STARTED, aggregate_id="p1", version=1, problem="x"),
    ])
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE events SET payload = '{not json' WHERE aggregate_id = 'p1'")

    with pytest.raises(RuntimeError, match="Cannot read event"):
        await store.get_events("p1")


async def test_postgres_replay_refuses_an_unreadable_event_and_writes_nothing():
    store = PostgreSQLEventStore(connection_string="postgresql://unused/unused")
    row = {"event_id": "e1", "aggregate_id": "p1", "version": 3,
           "event_type": "pipeline_started", "payload": "{not json", "timestamp": 0.0}

    with patch.object(store, "_publish_error_or_persist", AsyncMock()) as publish:
        with pytest.raises(RuntimeError, match="Cannot read event e1"):
            await store._deserialize_event(row)
    publish.assert_not_called()
