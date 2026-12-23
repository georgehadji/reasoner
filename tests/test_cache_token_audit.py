"""Cache and token-saving audit (2026-12): each test fails on the code before it.

Covers the run cache (api/streaming, api/cache), the LLM response cache
(infrastructure/llm/executor), cached-token pricing (pricing_resolver), the
augmentation cache (application/flows/augmentation) and the prompt-size limits
(phases/multi_perspective, phases/_shared).
"""

from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from reasoner.domain.pipeline_state import PipelineState
from reasoner.infrastructure.llm.executor import LLMExecutor


class _DictCache:
    def __init__(self):
        self.store: dict[tuple, str] = {}

    async def get(self, problem, phase, model_id, prompt, agent_id=""):
        return self.store.get((agent_id, problem, phase, model_id, prompt))

    async def set(
        self, problem, phase, model_id, prompt, response, tokens_used, agent_id="", answered_by=""
    ):
        self.store[(agent_id, problem, phase, model_id, prompt)] = response


class _Router:
    def __init__(self):
        self.calls: list[dict] = []

    def get(self, role):
        return SimpleNamespace(model="m")

    async def call(self, role, system_prompt, user_prompt, **kwargs):
        self.calls.append({"user_prompt": user_prompt, **kwargs})
        return f"answer {len(self.calls)}", {"model": "m", "input_tokens": 1, "output_tokens": 1}


# ── Prompt-size limits ────────────────────────────────────────────────────


def test_perspectives_see_the_whole_question():
    from reasoner.phases.multi_perspective import perspective_prompt

    state = PipelineState(problem="intro " * 100 + "CONSTRAINT: budget under 5k")
    assert "CONSTRAINT: budget under 5k" in perspective_prompt(state, "constructive")


def test_a_cut_off_perspective_reply_is_retried():
    from reasoner.infrastructure.llm.utils import _requests_strict_json
    from reasoner.phases.multi_perspective import PERSPECTIVE_SYSTEMS

    for name, system in PERSPECTIVE_SYSTEMS.items():
        assert _requests_strict_json(system, ""), name


def test_followup_history_is_capped_and_keeps_the_newest_turn():
    from reasoner.phases._shared import FOLLOWUP_HISTORY_CHARS, build_followup_context

    history = [{"role": "user", "content": f"turn{i} " + "x" * 15_000} for i in range(6)]
    ctx = build_followup_context(history)

    assert "turn5" in ctx and "turn0" not in ctx
    assert len(ctx) < FOLLOWUP_HISTORY_CHARS + 2_000
    # Whole turns only: no fragment of a turn that did not fit.
    assert ctx.count("USER TURN") == FOLLOWUP_HISTORY_CHARS // 15_007


# ── Run cache ─────────────────────────────────────────────────────────────


async def _drain_cached_run(monkeypatch, user_id, share_anonymous=False):
    from reasoner.api import streaming
    from reasoner.api.schemas import RunRequest
    from reasoner.core.settings import settings

    async def _fake_run_stream(*a, **k):
        yield "data: " + json.dumps({"type": "done"}) + "\n\n"

    load = AsyncMock(return_value=None)
    save = AsyncMock()
    monkeypatch.setattr(settings, "CACHE_SHARE_ANONYMOUS", share_anonymous)
    monkeypatch.setattr(streaming, "run_stream", _fake_run_stream)
    monkeypatch.setattr(streaming, "_load_cache", load)
    monkeypatch.setattr(streaming, "_save_cache", save)
    req = RunRequest(problem="a perfectly normal problem")
    async for _ in streaming.run_stream_cached(
        req, user_id=user_id, preset_service=object(), pipeline_service=object()
    ):
        pass
    return load, save


@pytest.mark.asyncio
async def test_anonymous_runs_are_not_shared_by_default(monkeypatch):
    load, save = await _drain_cached_run(monkeypatch, user_id=None)
    load.assert_not_awaited()
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_signed_in_and_opted_in_runs_still_use_the_cache(monkeypatch):
    load, save = await _drain_cached_run(monkeypatch, user_id="u1")
    load.assert_awaited_once()
    save.assert_awaited_once()
    load, save = await _drain_cached_run(monkeypatch, user_id=None, share_anonymous=True)
    load.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_expired_run_is_a_miss(tmp_path, monkeypatch):
    from reasoner.api import cache

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    await cache._save_cache("k-ttl", [{"type": "done"}], user_id="u1")
    assert await cache._load_cache("k-ttl", user_id="u1") == [{"type": "done"}]

    path = cache._disk_path("k-ttl", "u1")
    old = time.time() - cache._RUN_CACHE_TTL_SECONDS - 60
    os.utime(path, (old, old))
    assert await cache._load_cache("k-ttl", user_id="u1") is None
    assert not path.exists()


def test_expired_runs_are_pruned_without_being_read(tmp_path, monkeypatch):
    from reasoner.api import cache

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path)
    old, fresh = tmp_path / "old.json", tmp_path / "fresh.json"
    old.write_text("[]")
    fresh.write_text("[]")
    stale = time.time() - cache._RUN_CACHE_TTL_SECONDS - 60
    os.utime(old, (stale, stale))

    cache._prune_disk_cache()

    assert not old.exists() and fresh.exists()


@pytest.mark.asyncio
async def test_no_cache_skips_every_response_cache_lookup():
    # The executor reads the flag, so calls that bypass services (fusion,
    # prompt enhancement, post-synthesis verify) honour it too.
    router = _Router()
    executor = LLMExecutor(
        router=router, phase_configs={}, token_cache=_DictCache(), caching_enabled=True
    )
    state = PipelineState(problem="q")
    call = dict(role="fusion", system_prompt="S", user_prompt="P", state=state)
    await executor.execute(**call)

    state._no_cache = True
    assert (await executor.execute(**call))[0] == "answer 2"


def test_a_bare_command_keeps_no_cache():
    from reasoner.api.execution.pipeline import _request_from_command
    from reasoner.application.commands import RunPipelineCommand

    command = RunPipelineCommand(
        command_id="c1", timestamp=time.time(), problem="a perfectly normal problem",
        preset="socratic-budget", no_cache=True,
    )
    assert _request_from_command(command).no_cache is True


# ── LLM response cache ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_quality_retry_replaces_the_failed_answer_under_the_plain_prompt():
    router = _Router()
    executor = LLMExecutor(router=router, phase_configs={}, token_cache=_DictCache(), caching_enabled=True)
    state = PipelineState(problem="q")
    plain = dict(role="constructive", system_prompt="S", user_prompt="P", state=state)

    assert (await executor.execute(**plain))[0] == "answer 1"
    await executor.execute(
        role="constructive", system_prompt="S", user_prompt="HINT\n\nP", state=state,
        bypass_cache_read=True, cache_as_prompt="P",
    )
    assert "cache_as_prompt" not in router.calls[-1]
    assert (await executor.execute(**plain))[0] == "answer 2"
    assert len(router.calls) == 2


class _CascadeRouter:
    replies: list = []

    def __init__(self, primary, verbose=False, **_kwargs):
        self.model = primary

    async def call(self, role, system_prompt, user_prompt, **kwargs):
        return _CascadeRouter.replies.pop(0)


def _cascade_executor(monkeypatch, models, replies, cache):
    from reasoner.infrastructure.llm import executor as executor_mod
    from reasoner.infrastructure.llm import registry

    monkeypatch.setattr(registry, "build_provider", lambda model_id: model_id)
    monkeypatch.setattr(executor_mod, "ProviderRouter", _CascadeRouter)
    _CascadeRouter.replies = replies
    return LLMExecutor(
        router=_Router(), phase_configs={}, token_cache=cache, caching_enabled=True,
        cascading_routing={"constructive": models}, cascading_quality_check=False,
    )


@pytest.mark.asyncio
async def test_cascade_caches_under_the_lookup_model_and_counts_failed_attempts(monkeypatch):
    cache = _DictCache()
    executor = _cascade_executor(monkeypatch, ["cheap", "strong"], [
        ("", {"model": "cheap", "input_tokens": 10, "output_tokens": 0}),
        ("good answer", {"model": "strong", "input_tokens": 20, "output_tokens": 5}),
    ], cache)
    state = PipelineState(problem="q")
    call = dict(role="constructive", system_prompt="S", user_prompt="P", state=state)

    assert (await executor.execute(**call))[0] == "good answer"
    assert state.detailed_token_usage["constructive"]["input"] == 30
    assert (await executor.execute(**call))[0] == "good answer"  # hit: no replies left
    assert {key[3] for key in cache.store} == {"cheap"}


@pytest.mark.asyncio
async def test_a_cut_off_cascade_reply_is_not_cached(monkeypatch):
    cache = _DictCache()
    executor = _cascade_executor(monkeypatch, ["only"], [
        ("partial", {"model": "only", "input_tokens": 1, "output_tokens": 1, "finish_reason": "length"}),
    ], cache)
    await executor.execute(
        role="constructive", system_prompt="S", user_prompt="P", state=PipelineState(problem="q")
    )
    assert cache.store == {}


# ── Pricing ───────────────────────────────────────────────────────────────


def test_cached_input_tokens_are_priced_at_their_rate(monkeypatch):
    from reasoner.domain.pricing import ModelPricing
    from reasoner.infrastructure.llm import pricing_resolver as pr

    from reasoner.core.settings import settings

    monkeypatch.setattr(pr, "get_pricing", lambda model: ModelPricing(input_per_token=1.0, output_per_token=0.0))
    monkeypatch.setattr(settings, "PROMPT_CACHE_TTL", "1h")
    base = {"model": "m", "input_tokens": 1000, "output_tokens": 0}
    claude = {**base, "model": "anthropic/claude-x", "cache_write_tokens": 1000}

    assert pr.call_cost_usd(base) == 1000
    assert pr.call_cost_usd({**base, "cache_read_tokens": 1000}) == 1000 * pr.CACHE_READ_PRICE_FACTOR
    # Only models that take a 1h breakpoint pay the 1h rate.
    write_5m = 1000 * pr.CACHE_WRITE_PRICE_FACTOR_5M
    assert pr.call_cost_usd({**base, "cache_write_tokens": 1000}) == write_5m
    assert pr.call_cost_usd(claude) == 1000 * pr.CACHE_WRITE_PRICE_FACTOR_1H
    monkeypatch.setattr(settings, "PROMPT_CACHE_TTL", "5m")
    assert pr.call_cost_usd(claude) == 1000 * pr.CACHE_WRITE_PRICE_FACTOR_5M
    assert pr.call_cost_usd({**base, "cost_usd": 3.0, "cache_read_tokens": 1000}) == 3.0  # reported wins


# ── Augmentation cache ────────────────────────────────────────────────────


@pytest.fixture
def aug(tmp_path, monkeypatch):
    from reasoner.application.flows import augmentation
    from reasoner.core.settings import settings

    monkeypatch.setattr(settings, "AUGMENTATION_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "CACHE_SHARE_ANONYMOUS", False)
    monkeypatch.setattr(settings, "RUN_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(augmentation, "_aug_cache", type(augmentation._aug_cache)())
    return augmentation


def test_augmentation_cache_is_per_owner_and_erased_with_the_account(aug):
    aug._set_cache("Q", ["m"], {"m": "insight"}, "summary", owner="alice")

    assert aug._get_cached("Q", ["m"], owner="bob") is None
    assert aug._get_cached("Q", ["m"], owner="alice")["summary"] == "summary"
    assert aug.erase_owner_augmentations("alice") == 1
    assert aug._get_cached("Q", ["m"], owner="alice") is None


def test_an_erase_in_another_worker_ends_the_hit(aug):
    aug._set_cache("Q", ["m"], {"m": "insight"}, "summary", owner="alice")
    # Another worker's erase: it cannot touch this dict, only the shared folder.
    saved = dict(aug._aug_cache)
    aug.erase_owner_augmentations("alice")
    aug._aug_cache.update(saved)

    assert aug._get_cached("Q", ["m"], owner="alice") is None
    assert aug._aug_cache == {}


def test_anonymous_augmentations_are_not_shared(aug, monkeypatch):
    from reasoner.core.settings import settings

    aug._set_cache("Q", ["m"], {"m": "insight"}, "summary", owner="")
    assert aug._aug_cache == {}
    monkeypatch.setattr(settings, "CACHE_SHARE_ANONYMOUS", True)
    aug._set_cache("Q", ["m"], {"m": "insight"}, "summary", owner="")
    assert aug._get_cached("Q", ["m"], owner="")["summary"] == "summary"
