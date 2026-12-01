"""Audit 7, phase 8: dead code removed, the active-users gauge, and the vector-store helpers."""

from __future__ import annotations

import inspect

import pytest

from reasoner.documents import vector_store as vs


def test_the_router_and_executor_have_no_stream_parameter():
    from reasoner.infrastructure.llm.executor import LLMExecutor
    from reasoner.infrastructure.llm.router import ProviderRouter

    assert "stream" not in inspect.signature(ProviderRouter.call).parameters
    assert "stream" not in inspect.signature(LLMExecutor.execute).parameters


def test_require_tier_is_gone():
    from reasoner.api import dependencies

    assert not hasattr(dependencies, "require_tier")


def test_the_dead_active_users_gauge_task_is_gone():
    """Audit 8 WS5-14: it read a pool nothing assigned, so it always reported 0."""
    import reasoner.api as api
    from reasoner.infrastructure import metrics

    for name in ("_update_active_users_loop", "ACTIVE_USERS_SQL", "_health_postgres_pool"):
        assert not hasattr(api, name)
    assert not hasattr(metrics, "REASONER_ACTIVE_USERS")


def test_rank_orders_chunks_by_cosine_similarity():
    query = [1.0, 0.0]
    chunks = [
        ("a", {"text": "far", "embedding": [0.0, 1.0]}),
        ("a", {"text": "near", "embedding": [1.0, 0.1]}),
        ("b", {"text": "none"}),  # no embedding: skipped
        ("b", {"text": "mid", "embedding": [1.0, 1.0]}),
    ]
    ranked = vs._rank(query, chunks, top_k=2)
    assert [text for _, _, text in ranked] == ["near", "mid"]
    assert ranked[0][0] == pytest.approx(vs._cosine_similarity(query, [1.0, 0.1]))


def test_a_sidecar_round_trips_through_the_thread_helpers(tmp_path):
    sidecar = {"chunks": [{"text": "hello", "embedding": [0.5, 0.5]}]}
    path = tmp_path / "f1.json"
    vs._write_sidecar(path, sidecar)
    assert "hello" not in path.read_text()  # encrypted on disk
    assert vs._load_chunks([("f1", path), ("missing", tmp_path / "none.json")]) == [
        ("f1", sidecar["chunks"][0])
    ]
