"""A command-line run that fails says so in one line and exits 1 (hunt 2026-12-31)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasoner.main import main, parse_args


async def _exit(argv: list[str], capsys) -> tuple[int, list[str]]:
    with pytest.raises(SystemExit) as stop:
        await main(parse_args(argv))
    out = capsys.readouterr().out
    return stop.value.code, [line for line in out.splitlines() if "[error]" in line.lower()]


@pytest.mark.parametrize("content", [b"\xff\xfe\x00bad", b"caf\xe9"])
async def test_a_problem_file_that_is_not_utf8(tmp_path, capsys, content):
    path = tmp_path / "problem.txt"
    path.write_bytes(content)
    code, errors = await _exit(["--problem-file", str(path)], capsys)
    assert code == 1 and len(errors) == 1 and "UTF-8" in errors[0]


async def test_a_resume_file_that_holds_no_object(tmp_path, capsys):
    path = tmp_path / "state.json"
    path.write_text("[1, 2]")
    code, errors = await _exit(["--resume", str(path)], capsys)
    assert code == 1 and len(errors) == 1 and "found a JSON list" in errors[0]


async def test_an_unknown_routing_model(capsys):
    code, errors = await _exit(["--routing", '{"primary": "nope"}', "--problem", "Open a second shop?"], capsys)
    assert code == 1 and errors == ["[ERROR] Unknown model ID: nope"]


async def test_a_failed_direct_answer(capsys):
    from reasoner.application.orchestrator import PreflightDecision
    from reasoner.infrastructure.llm.ports import DegradedLLMResponse

    router = MagicMock()
    router.call = AsyncMock(return_value=(DegradedLLMResponse(error="Connection error."), None))
    decision = PreflightDecision(action="direct", router=router, effective_preset_name="auto-budget")
    with patch("reasoner.main.PipelineOrchestrator") as orchestrator:
        orchestrator.return_value.preflight = AsyncMock(return_value=decision)
        code, errors = await _exit(["--problem", "What is a second shop?"], capsys)
    assert code == 1 and errors == ["[Error] Connection error."]
