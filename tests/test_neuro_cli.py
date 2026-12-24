"""cli.py's `status` and `start` commands reach the exact same require_neuro_key
-gated router as the HTTP API and the standalone-app production checks in
api/__init__.py -- but as separate entry points, neither of those gates
applied to them for free. These tests guard both fixes.
"""

import gzip
import json
import os

import click.testing
import pytest

import reasoner.neuro.cli as cli
from reasoner.neuro import purge_health
from reasoner.neuro.cache import L2Index
from reasoner.neuro.config import CacheConfig, NeuroConfig, _apply_defaults


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text or str(payload)

    def json(self):
        return self._payload


@pytest.fixture
def runner():
    return click.testing.CliRunner()


def test_status_sends_the_internal_key_header(runner, monkeypatch):
    """/api/neuro/health is gated by require_neuro_key like every other
    /api/neuro/* route. Without this header, status() 403s against any
    deployment that has NEURO_INTERNAL_KEY set (required in production)."""
    monkeypatch.setenv("NEURO_INTERNAL_KEY", "the-shared-key")
    captured = {}

    def fake_get(url, timeout=5.0, headers=None):
        captured["headers"] = headers
        return _FakeResponse(
            200,
            {
                "status": "ok",
                "version": "x",
                "reasoning": {},
                "embedding": {},
                "sessions": {},
            },
        )

    monkeypatch.setattr(cli.httpx, "get", fake_get)
    result = runner.invoke(cli.main, ["status"])

    assert captured.get("headers") == {"X-Neuro-Key": "the-shared-key"}
    assert result.exit_code == 0


def test_status_reports_a_gated_response_instead_of_a_confusing_error(runner, monkeypatch):
    """Before: a 403 (or any non-200) fell through to resp.json()/data['status'],
    which either KeyErrors or misreports a reachable-but-gated server as
    unreachable via the broad except-Exception branch."""
    monkeypatch.delenv("NEURO_INTERNAL_KEY", raising=False)

    def fake_get(url, timeout=5.0, headers=None):
        return _FakeResponse(403, text="Neuro access required")

    monkeypatch.setattr(cli.httpx, "get", fake_get)
    result = runner.invoke(cli.main, ["status"])

    assert "403" in result.output
    assert "Neuro access required" in result.output


def test_start_refuses_when_key_unset_in_production(runner, monkeypatch):
    """start() builds its own FastAPI app, bypassing api/__init__.py's
    startup check entirely -- so it must carry its own copy of the guard
    that refuses to expose an unauthenticated /learn and /audit."""
    monkeypatch.delenv("NEURO_INTERNAL_KEY", raising=False)
    monkeypatch.setattr(cli.settings, "ENVIRONMENT", "production", raising=False)

    called = {"uvicorn_run": False}
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: called.__setitem__("uvicorn_run", True))

    result = runner.invoke(cli.main, ["start"])

    assert result.exit_code != 0
    assert not called["uvicorn_run"], "server started despite an unset key in production"


def test_start_allows_when_key_is_set(runner, monkeypatch):
    monkeypatch.setenv("NEURO_INTERNAL_KEY", "the-shared-key")
    monkeypatch.setattr(cli.settings, "ENVIRONMENT", "production", raising=False)

    called = {"uvicorn_run": False}
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: called.__setitem__("uvicorn_run", True))

    result = runner.invoke(cli.main, ["start"])

    assert result.exit_code == 0
    assert called["uvicorn_run"]


def test_start_allows_outside_production_even_with_no_key(runner, monkeypatch):
    """Local dev must keep working with no key configured."""
    monkeypatch.delenv("NEURO_INTERNAL_KEY", raising=False)
    monkeypatch.setattr(cli.settings, "ENVIRONMENT", "development", raising=False)

    called = {"uvicorn_run": False}
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: called.__setitem__("uvicorn_run", True))

    result = runner.invoke(cli.main, ["start"])

    assert result.exit_code == 0
    assert called["uvicorn_run"]


# ── purge_health: remove health entries stored before Learn refused them ──────

HEALTH = "What is the max dosage of ibuprofen?"
RUN = {"provenance": "pipeline_synthesis"}
LONG_AGO = 1_700_000_000


def _exchange(prompt, response="a", metadata=None):
    return json.dumps({"_type": "exchange", "prompt": prompt, "response": response,
                       "metadata": metadata or {}}) + "\n"


def _entry(prompt, response="a", metadata=None):
    return json.dumps({"id": prompt, "content": f"User: {prompt}\nAssistant: {response}",
                       "metadata": metadata or {}}) + "\n"


def _put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(text.encode()) if path.suffix == ".gz" else text.encode())
    os.utime(path, (LONG_AGO, LONG_AGO))


@pytest.fixture
def memory(tmp_path, monkeypatch):
    """One tenant holding each kind of file, with health and other entries in each."""
    monkeypatch.setattr(
        purge_health, "load_config", lambda: _apply_defaults(NeuroConfig(data_dir=str(tmp_path)))
    )
    root = tmp_path / "agents" / "t1"
    start = json.dumps({"_type": "session_start"}) + "\n"
    keep_run = _exchange("Why does it leak?", "Diagnose it with a heap dump.", RUN)
    _put(root / "sessions/hot/s1.jsonl", start + _exchange(HEALTH) + keep_run)
    _put(root / "sessions/hot/s2.jsonl", start + _exchange(HEALTH, metadata=RUN))
    summary = json.dumps({"session_id": "s3", "exchange_count": 2, "summary": "ibuprofen"})
    _put(root / "sessions/warm/s3.jsonl.gz", _exchange("VAT?") + _exchange(HEALTH))
    _put(root / "sessions/warm/s3.json", summary)
    _put(root / "sessions/cold/s4.jsonl.gz", start + _exchange(HEALTH))
    _put(root / "sessions/cold/s4.json", summary)
    _put(root / "cache/l1/a.json", _entry(HEALTH))
    _put(root / "cache/l1/b.json", _entry("VAT?"))
    _put(root / "cache/l2/index.jsonl",
         _entry(HEALTH) + _entry("VAT?")
         + _entry("And with alcohol?", "The side effects of ibuprofen get worse."))
    return root


def _files(root):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


def _all_text(root):
    return "".join(
        (gzip.decompress(p.read_bytes()) if p.suffix == ".gz" else p.read_bytes()).decode()
        for p in root.rglob("*") if p.is_file()
    )


def test_purge_counts_without_changing_anything(memory, capsys):
    before = _files(memory)
    assert purge_health.main([]) == 0
    assert _files(memory) == before
    out = capsys.readouterr().out
    assert "sessions: 4 with a health word in the question" in out
    assert "recall index (L2): 1 with a health word in the answer" in out
    assert "7 stored copies matched" in out and "nothing changed" in out
    assert "ibuprofen" not in out


def test_purge_removes_only_health_entries(memory, capsys):
    assert purge_health.main(["--apply"]) == 0
    text = _all_text(memory)
    assert "ibuprofen" not in text
    assert text.count("VAT?") >= 3 and "heap dump" in text
    assert not list(memory.glob("sessions/hot/s2*")) and not list(memory.glob("sessions/cold/s4*"))
    summary = json.loads((memory / "sessions/warm/s3.json").read_text())
    assert (summary["exchange_count"], summary["summary"]) == (1, "")

    # The retention clock counts from the last use, not from this cleanup.
    assert all(p.stat().st_mtime == LONG_AGO for p in memory.rglob("*") if p.is_file())
    # What is left still loads.
    index = L2Index(memory / "cache/l2", CacheConfig())
    assert [e["id"] for e in index.entries] == ["VAT?"]

    capsys.readouterr()
    assert purge_health.main(["--apply"]) == 0
    assert "0 stored copies matched" in capsys.readouterr().out


def test_purge_checks_the_whole_question_when_it_holds_a_pasted_chat(memory):
    pasted = "Summarise:\nUser: hi\nAssistant: hello\nUser: I got a cancer diagnosis"
    index = memory / "cache/l2/index.jsonl"
    _put(index, _entry(pasted, metadata=RUN) + _entry("VAT?"))
    _put(memory / "cache/l1/c.json", _entry(pasted, metadata=RUN))
    assert purge_health.main(["--apply"]) == 0
    assert "cancer" not in _all_text(memory)
    assert "VAT?" in index.read_text()


def test_purge_checks_an_entry_that_has_no_answer_marker(memory):
    index = memory / "cache/l2/index.jsonl"
    _put(index, json.dumps({"id": "x", "content": f"User: {HEALTH}", "metadata": RUN}) + "\n")
    assert purge_health.main(["--apply"]) == 0
    assert index.read_text() == ""


def test_purge_judges_runs_older_than_the_label_by_their_question(memory):
    old_run = {"preset": "debate-budget", "type": "pipeline"}
    log = memory / "sessions/hot/old.jsonl"
    _put(log, _exchange("Old crash?", "Diagnose it with a dump.", old_run)
         + _exchange(HEALTH, metadata=old_run)
         + _exchange("And with alcohol?", "The side effects get worse."))
    assert purge_health.main(["--apply"]) == 0
    assert [json.loads(x)["prompt"] for x in log.read_text().splitlines()] == ["Old crash?"]


def test_purge_says_how_many_run_answers_about_health_it_kept(memory, capsys):
    assert purge_health.main([]) == 0
    out = capsys.readouterr().out
    assert "sessions: 1 run copies kept: a health word in the answer only" in out


def test_purge_cleans_the_older_index_format(memory):
    legacy = memory / "cache/l2/index.json"
    _put(legacy, json.dumps([json.loads(_entry(HEALTH)), json.loads(_entry("Old VAT?"))]))
    assert purge_health.main(["--apply"]) == 0
    assert [e["id"] for e in json.loads(legacy.read_text())] == ["Old VAT?"]


def test_purge_reports_what_it_could_not_check(memory, capsys):
    hot = memory / "sessions/hot"
    _put(hot / "torn.jsonl", _exchange(HEALTH) + '{"_type": "exch\n')
    (memory / "sessions/cold/bad.jsonl.gz").write_bytes(b"not gzip")
    _put(memory / "cache/l2/index.json.corrupt-1", "x")
    assert purge_health.main(["--apply"]) == 1
    captured = capsys.readouterr()
    assert "Deleted, except in the files listed as NOT DONE" in captured.out
    for name in ("torn.jsonl: line 2 is unreadable", "bad.jsonl.gz", "index.json.corrupt-1"):
        assert name in captured.err
    assert (hot / "torn.jsonl").read_text() == '{"_type": "exch\n', "an unreadable line is kept"


def test_purge_does_not_overwrite_a_file_that_is_in_use(memory, monkeypatch, capsys):
    log = memory / "sessions/hot/s1.jsonl"
    real = purge_health.match_stakes

    def append_meanwhile(text):
        if "leak" in text:
            with open(log, "a") as f:
                f.write(_exchange("Written by a live backend"))
        return real(text)

    monkeypatch.setattr(purge_health, "match_stakes", append_meanwhile)
    assert purge_health.main(["--apply"]) == 1
    assert "stop the backend and run again" in capsys.readouterr().err
    assert "Written by a live backend" in log.read_text()
    assert not list(memory.rglob("*.tmp"))


def test_purge_says_so_when_there_is_no_memory_folder(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        purge_health, "load_config", lambda: _apply_defaults(NeuroConfig(data_dir=str(tmp_path)))
    )
    assert purge_health.main([]) == 1
    assert "NEURO_DATA_DIR" in capsys.readouterr().out
