"""Subprocess-mode lockdown (docs/plans/method-product-decisions-2026-12-11.md item 4).

Subprocess mode runs model-written Python on the API host. Its AST guard can
be bypassed (``inspect.importlib.import_module('socket')`` passes it), so the
child can open sockets and read files such as ``/proc/<ppid>/environ``. The
rule: it never runs on a host whose environment holds secrets, unless the
operator sets EXEC_SUBPROCESS_UNSAFE_EXPOSE_SECRETS.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from reasoner.application.flows import services as services_mod
from reasoner.application.flows.services import PipelineWorkflowServices
from reasoner.core.settings import settings
from reasoner.infrastructure.execution.noop_executor import NoopExecutor
from reasoner.infrastructure.execution.subprocess_executor import (
    SubprocessExecutor,
    secret_env_names,
)


class _FakePipeline:
    router = None


@pytest.fixture
def clean_host(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Subprocess mode enabled on a host with no secret-looking variables."""
    monkeypatch.setattr(settings, "EXEC_SANDBOX_ENABLED", True)
    monkeypatch.setattr(settings, "EXEC_SANDBOX_MODE", "subprocess")
    monkeypatch.setattr(settings, "EXEC_SUBPROCESS_UNSAFE_EXPOSE_SECRETS", False, raising=False)
    for name in secret_env_names(os.environ):
        monkeypatch.delenv(name)
    services_mod._log_subprocess_refused.cache_clear()
    return monkeypatch


def _executor():
    return PipelineWorkflowServices(_FakePipeline()).code_executor


@pytest.mark.parametrize(
    "name",
    ["OPENAI_API_KEY", "SANDBOX_WORKER_TOKEN", "STRIPE_WEBHOOK_SECRET", "POSTGRES_PASSWORD",
     "DATABASE_URL", "SENTRY_DSN", "PAYPAL_WEBHOOK_ID", "openrouter_api_key",
     "OPENAIAPIKEY", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKENS"],
)
def test_secret_names_are_recognised(name: str) -> None:
    assert secret_env_names({name: "x", "PATH": "/usr/bin", "HOME": "/root"}) == [name]


def test_empty_values_and_plain_names_are_not_secrets() -> None:
    assert secret_env_names({"OPENAI_API_KEY": "", "LOG_LEVEL": "INFO", "PATH": "/bin"}) == []


@pytest.mark.parametrize("name", ["TOKENIZERS_PARALLELISM", "KEYCLOAK_URL", "MAX_TOKENS_PER_RUN"])
def test_words_inside_a_longer_name_part_are_not_secrets(name: str) -> None:
    # MAX_TOKENS_PER_RUN ends a part in TOKENS, so it counts; the other two do not.
    expected = [name] if name == "MAX_TOKENS_PER_RUN" else []
    assert secret_env_names({name: "1"}) == expected


def test_clean_host_gets_the_subprocess_executor(clean_host) -> None:
    assert isinstance(_executor(), SubprocessExecutor)


def test_subprocess_mode_refuses_when_a_secret_is_set(clean_host, caplog) -> None:
    clean_host.setenv("ANTHROPIC_API_KEY", "sk-ant-not-real")
    executor = _executor()
    assert isinstance(executor, NoopExecutor)
    result = asyncio.run(executor.execute("print(1)"))
    assert result.blocked and result.blocked_reason == "execution_disabled"
    # Names the variable, never its value.
    assert "ANTHROPIC_API_KEY" in caplog.text and "sk-ant-not-real" not in caplog.text


def test_refusal_is_logged_once_per_process(clean_host, caplog) -> None:
    # A run builds the services more than once; the error must not repeat.
    clean_host.setenv("ANTHROPIC_API_KEY", "sk-ant-not-real")
    for _ in range(3):
        assert isinstance(_executor(), NoopExecutor)
    assert caplog.text.count("EXEC_SANDBOX_MODE=subprocess refused") == 1


def test_explicit_opt_in_runs_it_anyway(clean_host) -> None:
    clean_host.setenv("ANTHROPIC_API_KEY", "sk-ant-not-real")
    clean_host.setattr(settings, "EXEC_SUBPROCESS_UNSAFE_EXPOSE_SECRETS", True)
    assert isinstance(_executor(), SubprocessExecutor)


def test_child_environment_carries_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-not-real-but-secret")
    seen: dict = {}

    async def _capture(*args, env=None, **kwargs):
        seen.update(env or {})
        raise FileNotFoundError  # stop before anything runs

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _capture)
    asyncio.run(SubprocessExecutor().execute("print(1)"))
    assert set(seen) <= {"PATH", "HOME"}
    assert secret_env_names(seen) == []
    assert "sk-not-real-but-secret" not in "".join(seen.values())
