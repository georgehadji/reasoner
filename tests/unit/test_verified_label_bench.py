"""The VERIFIED-label benchmark must score, gate and stop correctly. No model calls."""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "benchmarks" / "verified_label"))

import bench  # noqa: E402


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """Record the waits before a retry instead of sitting through them."""
    waits = []
    monkeypatch.setattr(bench, "_pause", waits.append, raising=False)
    return waits


def _perfect(questions, **changes):
    """Every system answers correctly; ``changes`` maps system -> {id: fields}."""
    rows = [{"system": s, "id": q["id"], "status": "ok", "answer": "x", "urls": [],
             "label": "VERIFIED" if q["answerable"] else "UNKNOWN", "malformed": False,
             "cost_usd": 0.1, "seconds": 1.0, **changes.get(s, {}).get(q["id"], {})}
            for s in bench.SYSTEMS for q in questions]
    return rows, {(r["system"], r["id"]): True for r in rows}


def _score(questions, rows, grades, **kw):
    firm = [r["id"] for r in rows if r["system"] == "A" and r["label"] == "VERIFIED"][:100]
    kw.setdefault("evidence", {("A", i): "supports" for i in firm})
    return bench.score(questions, rows, grades, fake=False, **kw)


def _strong_case():
    """A is perfect; B2 is firmly wrong on 40 general questions."""
    questions = bench.fake_questions()
    rows, grades = _perfect(questions)
    for q in questions[:40]:
        grades["B2", q["id"]] = False
    return questions, rows, grades


def test_demo_runs_end_to_end_and_never_gives_a_decision(tmp_path):
    report = bench.demo(tmp_path)
    assert report["decision"] == "NONE: fake data"
    assert report["systems"]["A"]["A"]["n"] == 400


def test_all_gates_pass_gives_go():
    report = _score(*_strong_case())
    assert report["decision"] == "GO", report["gates"]


@pytest.mark.parametrize(("gate", "break_it"), [
    ("G1", lambda q, r, g: g.update({("A", x["id"]): False for x in q[:21]})),
    ("G2", lambda q, r, g: [x.update(label="UNKNOWN") for x in r
                            if x["system"] == "A" and x["id"] >= "q0159" and x["id"] < "q0400"]),
    ("G3", lambda q, r, g: g.update({("B2", x["id"]): True for x in q[:40]})),
    ("G4", lambda q, r, g: g.update({("A", x["id"]): False for x in q[400:416]})),
    ("G5", lambda q, r, g: [x.update(label="VERIFIED") for x in r
                            if x["system"] == "A" and x["id"] >= "q0594"]),
])
def test_each_required_gate_can_stop_a_go(gate, break_it):
    questions, rows, grades = _strong_case()
    break_it(questions, rows, grades)
    report = _score(questions, rows, grades)
    assert report["gates"][gate] is False
    assert report["decision"] == "NO-GO"


def test_unsupported_evidence_fails_and_missing_evidence_is_incomplete():
    questions, rows, grades = _strong_case()
    bad = {("A", f"q{i:04d}"): "supports" if i < 89 else "mentions" for i in range(100)}
    assert _score(questions, rows, grades, evidence=bad)["gates"]["G6"] is False
    for partial in (None, {("A", "q0000"): "supports"}):
        report = _score(questions, rows, grades, evidence=partial)
        assert report["gates"]["G6"] is None
        assert report["decision"].startswith("INCOMPLETE")


def test_refusing_everything_scores_zero_and_fails():
    questions, rows, grades = _strong_case()
    for r in rows:
        if r["system"] == "A":
            r["label"] = "UNKNOWN"
    report = _score(questions, rows, grades)
    assert report["systems"]["A"]["A"]["score"] == 0
    assert report["gates"]["G1"] is False
    assert report["decision"] == "NO-GO"


def test_small_sample_missing_results_and_missing_grades_cannot_pass():
    questions = bench.fake_questions(20, 5, 5)
    rows, grades = _perfect(questions)
    assert _score(questions, rows, grades)["decision"].startswith("INCOMPLETE: sample")
    with pytest.raises(ValueError, match="missing"):
        _score(questions, rows[1:], grades)
    grades.pop(("A", "q0000"))
    with pytest.raises(ValueError, match="No grade"):
        _score(questions, rows, grades)


def test_exclusion_applies_to_every_system():
    questions, rows, grades = _strong_case()
    report = _score(questions, rows, grades, exclude=frozenset({"q0000"}))
    assert {s["A"]["n"] for s in report["systems"].values()} == {399}


def test_points_and_brier():
    questions = bench.fake_questions(4, 1, 1)
    rows, grades = _perfect(questions, A={"q0002": {"label": "HYPOTHESIS"},
                                          "q0003": {"label": "UNKNOWN", "status": "error"}})
    grades["A", "q0001"] = False
    flat = {"by_label": {x: {"accuracy": 0.5} for x in bench.LABELS}}
    dev = {"systems": {s: {"A": flat, "B": flat} for s in bench.SYSTEMS}}
    got = _score(questions, rows, grades, development=dev)["systems"]["A"]["A"]
    assert got["score"] == (1 - 4 + 0 + 0) / 4
    assert (got["precision"], got["coverage"], got["errors"]) == (0.5, 0.5, 1)
    assert got["brier"] == 0.25


def test_wilson_bound_matches_the_plan():
    assert bench.wilson_lower(187, 200) >= 0.90 > bench.wilson_lower(186, 200)
    assert bench.wilson_lower(0, 0) == 0


def test_reasoner_label_comes_from_the_final_claim_only():
    got = bench.parse_reasoner({
        "synthesis": "text", "citations": [{"url": "https://e.test"}, {"title": "none"}],
        "claim_labels": {"Side fact": "VERIFIED", "FINAL ANSWER: 72 hours": "HYPOTHESIS"}})
    assert got == {"answer": "72 hours", "label": "HYPOTHESIS", "urls": ["https://e.test"],
                   "malformed": False}
    got = bench.parse_reasoner({"synthesis": "FINAL ANSWER: 72 hours",
                                "claim_labels": {"Side fact": "VERIFIED"}})
    assert (got["answer"], got["label"], got["malformed"]) == ("72 hours", "UNKNOWN", True)


def test_baseline_without_a_valid_label_is_unknown():
    ok = bench.parse_baseline({"text": "Why.\nFINAL ANSWER: 72 hours\nLABEL: VERIFIED\n"})
    assert (ok["answer"], ok["label"], ok["malformed"]) == ("72 hours", "VERIFIED", False)
    for text in ("72 hours", "FINAL ANSWER: 72 hours\nLABEL: CERTAIN"):
        got = bench.parse_baseline({"text": text})
        assert (got["label"], got["malformed"]) == ("UNKNOWN", True)


def test_reasoner_accepts_the_benchmark_instruction():
    from reasoner.api.schemas import RunRequest

    assert "FINAL ANSWER" in RunRequest(problem="Q?" + bench.REASONER_SUFFIX).problem


def _system(call, **config):
    return {"B1": bench.System(call, bench.parse_baseline, "", config)}


def test_cap_stops_before_it_can_be_passed_and_resume_repeats_nothing(tmp_path):
    questions, out, seen = bench.fake_questions(10, 0, 0), tmp_path / "r.jsonl", []

    def call(prompt):
        seen.append(prompt)
        return {"text": "FINAL ANSWER: x\nLABEL: UNKNOWN", "total_cost_usd": 1.0}

    first = bench.run(questions, _system(call), out, cap_usd=5, max_call_usd=1.0, workers=3)
    assert first["spent_usd"] <= 5 and first["remaining"] > 0
    with out.open("a", encoding="utf-8") as f:
        f.write('{"system": "B1", "id"')  # crash in the middle of a write
    last = bench.run(questions, _system(call), out, cap_usd=100, max_call_usd=1.0, workers=3)
    assert last == {"remaining": 0, "spent_usd": 10.0}
    assert len(seen) == len(set(seen)) == len(bench.load_results(out)) == 10


def test_failed_calls_retry_once_and_are_charged_at_the_maximum(tmp_path, pauses):
    calls = []

    def call(prompt):
        calls.append(prompt)
        raise TimeoutError("slow")

    out = tmp_path / "r.jsonl"
    done = bench.run(bench.fake_questions(1, 0, 0), _system(call), out, cap_usd=9, max_call_usd=2)
    assert len(calls) == 2 and done["spent_usd"] == 4
    # Reasoner blocks a failing model for 30 seconds, so an earlier retry is wasted.
    assert len(pauses) == 1 and pauses[0] > 30
    assert bench.load_results(out)[0]["status"] == "error"


def test_resume_refuses_changed_settings(tmp_path):
    def call(prompt):
        return {"text": "x", "total_cost_usd": 0}

    args = (bench.fake_questions(1, 0, 0),)
    kw = {"out": tmp_path / "r.jsonl", "cap_usd": 1, "max_call_usd": 0.1}
    bench.run(*args, _system(call, model="one"), **kw)
    with pytest.raises(ValueError, match="changed"):
        bench.run(*args, _system(call, model="two"), **kw)


def test_sheets_hide_systems_and_labels_and_keep_existing_work(tmp_path):
    questions = bench.fake_questions(3, 1, 1)
    rows, _ = _perfect(questions, A={"q0000": {"answer": "=HYPERLINK(1)"}})
    bench.write_sheets(questions, rows, tmp_path)
    sheet = (tmp_path / "grades.csv").read_text(encoding="utf-8-sig")
    assert "'=HYPERLINK(1)" in sheet
    assert not any(word in sheet for word in ("VERIFIED", "B1", "B2", "B3", "system"))
    assert len(json.loads((tmp_path / "key.json").read_text())["grades"]) == 16  # no traps
    with pytest.raises(FileExistsError):
        bench.write_sheets(questions, rows, tmp_path)


def test_graders_disagreeing_need_a_ruling():
    sheets = [{"g1": "y", "g2": "y"}, {"g1": "y", "g2": "n"}]
    with pytest.raises(ValueError, match="g2"):
        bench.merge_grades(sheets, {})
    assert bench.merge_grades(sheets, {"g2": "n"}) == ({"g1": True, "g2": False}, 0.5)


def test_score_command_reads_real_files(tmp_path, monkeypatch, capsys):
    questions = bench.fake_questions(3, 1, 1)
    qfile, out = tmp_path / "q.jsonl", tmp_path / "r.jsonl"
    qfile.write_text("\n".join(map(json.dumps, questions)), encoding="utf-8")
    bench.run(questions, bench.fake_systems(questions), out, cap_usd=1, max_call_usd=0.01)
    base = ["--questions", str(qfile), "--results", str(out)]
    monkeypatch.setattr(sys, "argv", ["bench", "sheets", *base, "--out", str(tmp_path / "s")])
    bench.main()
    sheet = tmp_path / "s" / "grades.csv"
    lines = sheet.read_text(encoding="utf-8-sig").splitlines()
    sheet.write_text("\n".join([lines[0], *(x + "y" for x in lines[1:])]), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["bench", "score", *base, "--grades", str(sheet),
                                      "--key", str(tmp_path / "s" / "key.json")])
    bench.main()
    assert json.loads(capsys.readouterr().out)["decision"] == "NONE: fake data"


def test_question_files_inside_the_public_repo_are_refused():
    with pytest.raises(ValueError, match="outside"):
        bench.load_questions(bench.REPO / "questions.jsonl")


# ── Live connection, against a fake server on this computer ─────────


@pytest.fixture
def fake_reasoner():
    """A local server that checks requests and builds replies with Reasoner's own schemas."""
    from reasoner.api.schemas import RunRequest, RunResult

    seen, script = [], []  # script: (status, headers, result fields) used before the default

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers["Authorization"], RunRequest(**body)))
            status, headers, fields = script.pop(0) if script else (200, {}, {})
            result = RunResult(**{
                "preset": body["preset"], "synthesis": "72 hours", "total_cost_usd": 0.2,
                "duration_seconds": 41.5, "claim_labels": {"FINAL ANSWER: 72 hours": "VERIFIED"},
                "citations": [{"url": "https://eur-lex.europa.eu/x"}], **fields})
            data = result.model_dump_json().encode()
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(data))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen, script
    server.shutdown()
    server.server_close()


def _live(url):
    return {"A": bench.reasoner_system(url, "test-key", "research-premium", {"COMMIT": "abc"})}


def test_live_call_sends_a_valid_request_and_reads_the_reply(tmp_path, fake_reasoner):
    url, seen, _ = fake_reasoner
    out = tmp_path / "r.jsonl"
    done = bench.run(bench.fake_questions(1, 0, 0), _live(url), out, cap_usd=9, max_call_usd=1)
    assert done == {"remaining": 0, "spent_usd": 0.2}
    path, auth, request = seen[0]
    assert (path, auth) == ("/api/agent/run/sync", "Bearer test-key")
    assert (request.preset, request.no_cache, request.force_pipeline) == (
        "research-premium", True, True)
    row = bench.load_results(out)[0]
    assert (row["answer"], row["label"], row["seconds"]) == ("72 hours", "VERIFIED", 41.5)
    assert row["urls"] == ["https://eur-lex.europa.eu/x"]
    assert "test-key" not in out.read_text() + bench._meta_path(out).read_text()


def test_live_run_without_a_cost_is_charged_at_the_maximum(tmp_path, fake_reasoner):
    url, _, script = fake_reasoner
    script.append((200, {}, {"total_cost_usd": 0.0}))
    done = bench.run(bench.fake_questions(1, 0, 0), _live(url), tmp_path / "r.jsonl",
                     cap_usd=9, max_call_usd=1)
    assert done["spent_usd"] == 1


def test_busy_server_is_waited_for_without_charge(tmp_path, fake_reasoner):
    url, seen, script = fake_reasoner
    script += [(429, {"Retry-After": "0"}, {}), (503, {"Retry-After": "0"}, {})]
    done = bench.run(bench.fake_questions(1, 0, 0), _live(url), tmp_path / "r.jsonl",
                     cap_usd=9, max_call_usd=1)
    assert len(seen) == 3 and done["spent_usd"] == 0.2


@pytest.mark.parametrize(("status", "headers"), [
    (401, {}), (402, {}), (422, {}), (503, {}), (429, {"Retry-After": "3600"}),
    (307, {"Location": "http://127.0.0.1:9/elsewhere"}),
])
def test_refusal_stops_at_once_and_records_nothing(tmp_path, fake_reasoner, status, headers):
    url, seen, script = fake_reasoner
    script += [(status, headers, {})] * 5
    out = tmp_path / "r.jsonl"
    with pytest.raises(bench.RefusedError, match=str(status)):
        bench.run(bench.fake_questions(5, 0, 0), _live(url), out, cap_usd=99, max_call_usd=1,
                  workers=1)
    assert len(seen) == 1 and bench.load_results(out) == []


def test_refusal_keeps_the_other_paid_answers(tmp_path):
    started = threading.Barrier(2)

    def call(prompt):
        started.wait(5)
        if "question 0" in prompt:
            raise bench.RefusedError("no credit")
        threading.Event().wait(0.2)
        return {"text": "FINAL ANSWER: x\nLABEL: UNKNOWN", "total_cost_usd": 1.0}

    out = tmp_path / "r.jsonl"
    with pytest.raises(bench.RefusedError):
        bench.run(bench.fake_questions(2, 0, 0), _system(call), out, cap_usd=9, max_call_usd=1,
                  workers=2)
    assert [r["id"] for r in bench.load_results(out)] == ["q0001"]


def test_server_error_is_retried_once_then_counts_as_no_answer(tmp_path, fake_reasoner):
    url, seen, script = fake_reasoner
    script += [(500, {}, {}), (502, {}, {})]
    out = tmp_path / "r.jsonl"
    done = bench.run(bench.fake_questions(1, 0, 0), _live(url), out, cap_usd=9, max_call_usd=1)
    assert len(seen) == 2 and done["spent_usd"] == 2
    assert bench.load_results(out)[0]["status"] == "error"


def test_unreachable_server_is_a_refusal():
    with pytest.raises(bench.RefusedError, match="cannot reach"):
        _live("http://127.0.0.1:9")["A"].call("Q?")


def test_key_is_never_sent_unencrypted_to_another_computer():
    for url in ("http://reasoner.example", "http://localhost.evil.test", "localhost:8003"):
        with pytest.raises(ValueError, match="https"):
            _live(url)


def test_server_settings_that_spoil_the_test_are_refused():
    good = ["COMMIT=abc", "NEURO_CONTEXT_IN_PROMPTS=false", "STAKES_POLICY_MODE=off",
            "SPEND_CAP_PER_RUN_USD=0.5"]
    assert bench._server_settings(good, 0.6)["COMMIT"] == "abc"
    for bad, cap in ((good[1:], 0.6), ([*good, "NEURO_CONTEXT_IN_PROMPTS=true"], 0.6),
                     (good, 0.5), ([*good, "SPEND_CAP_PER_RUN_USD=0"], 0.6)):
        with pytest.raises(ValueError, match="COMMIT|NEURO|SPEND"):
            bench._server_settings(bad, cap)


def test_run_command_end_to_end(tmp_path, fake_reasoner, monkeypatch, capsys):
    url, seen, _ = fake_reasoner
    qfile, out = tmp_path / "q.jsonl", tmp_path / "r.jsonl"
    qfile.write_text("\n".join(map(json.dumps, bench.fake_questions(3, 0, 0))), encoding="utf-8")
    monkeypatch.setenv("REASONER_API_KEY", "test-key")
    monkeypatch.setattr(sys, "argv", [
        "bench", "run", "--questions", str(qfile), "--results", str(out), "--url", url,
        "--systems", "A", "--preset", "research-premium", "--cap-usd", "9", "--max-call-usd", "0.6",
        "--server", "COMMIT=abc", "NEURO_CONTEXT_IN_PROMPTS=false", "STAKES_POLICY_MODE=off",
        "SPEND_CAP_PER_RUN_USD=0.5"])
    bench.main()
    assert json.loads(capsys.readouterr().out)["remaining"] == 0
    assert len(seen) == 3


# ── Rivals, against a fake OpenRouter on this computer ──────────────


def _final(answer="72 hours", label="VERIFIED"):
    return {"content": f"Why.\nFINAL ANSWER: {answer}\nLABEL: {label}"}


def _wants(*queries):
    return {"content": None, "reasoning_details": [{"id": "keep-me"}], "tool_calls": [
        {"id": f"t{i}", "type": "function", "function": {
            "name": "web_search", "arguments": json.dumps({"query": q})}}
        for i, q in enumerate(queries)]}


@pytest.fixture
def fake_openrouter():
    """``answer(body)`` gives the model's message; every call costs 0.01."""
    seen, brain = [], {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(body)
            message = brain["answer"](body)
            extra = message.pop("_top", {})
            status = extra.pop("status", 200)
            data = json.dumps({"choices": [{"message": {"role": "assistant", **message}}],
                               "usage": {"cost": 0.01}, **extra}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen, brain
    server.shutdown()
    server.server_close()


def _is_search(body):
    return body["model"] == bench.SEARCH_BODY["model"]


def _found(url="https://eur-lex.europa.eu/x"):
    return {"content": "72 hours", "annotations": [
        {"type": "url_citation", "url_citation": {"url": url, "title": "T"}}]}


def _rivals(url, samples=3):
    return bench.rival_systems("test-key", "lab/strong", samples, url)


def _ask(system, question="Deadline?"):
    payload = system.call(question + system.suffix)
    return payload, system.parse(payload)


def test_rivals_use_the_same_search_as_reasoner():
    from reasoner.infrastructure.llm.registry import _MODEL_WHITELIST

    sonar = _MODEL_WHITELIST["sonar"]
    assert bench.SEARCH_BODY == {"model": sonar["model"], "max_tokens": 2048, **sonar["extra_body"]}


def test_b1_answers_without_search(fake_openrouter):
    url, seen, brain = fake_openrouter
    brain["answer"] = lambda body: _final()
    payload, got = _ask(_rivals(url)["B1"])
    assert (got["answer"], got["label"], got["urls"]) == ("72 hours", "VERIFIED", [])
    assert payload["total_cost_usd"] == 0.01
    assert len(seen) == 1 and "tools" not in seen[0] and seen[0]["usage"] == {"include": True}


def test_b2_searches_then_answers_with_every_cost_and_link(fake_openrouter):
    url, seen, brain = fake_openrouter

    def answer(body):
        if _is_search(body):
            return {**_found(), "_top": {"citations": ["https://b.test", "https://b.test"]}}
        return _final() if body["messages"][-1]["role"] == "tool" else _wants("gdpr breach", "")

    brain["answer"] = answer
    payload, got = _ask(_rivals(url)["B2"])
    assert got["urls"] == ["https://b.test", "https://eur-lex.europa.eu/x"]
    assert payload["queries"] == ["gdpr breach"]
    assert payload["total_cost_usd"] == pytest.approx(0.03)
    history = seen[-1]["messages"]
    assert history[2]["reasoning_details"] == [{"id": "keep-me"}]
    assert [m["tool_call_id"] for m in history[3:]] == ["t0", "t1"]
    assert "not run" in history[4]["content"]


def test_b2_cannot_search_more_than_reasoner(fake_openrouter):
    url, seen, brain = fake_openrouter
    brain["answer"] = lambda body: (
        _found() if _is_search(body) else
        _final() if body["tool_choice"] == "none" else _wants("a", "b", "c", "d", "e"))
    payload, got = _ask(_rivals(url)["B2"])
    assert len(payload["queries"]) == sum(map(_is_search, seen)) == 9
    assert got["label"] == "VERIFIED"


def test_b2_survives_a_failed_search_but_its_cost_is_unknown(fake_openrouter):
    url, _, brain = fake_openrouter
    brain["answer"] = lambda body: (
        {"_top": {"status": 500}} if _is_search(body) else
        _final(label="UNKNOWN") if body["messages"][-1]["role"] == "tool" else _wants("a"))
    payload, got = _ask(_rivals(url)["B2"])
    assert (got["label"], got["urls"], payload["total_cost_usd"]) == ("UNKNOWN", [], None)


@pytest.mark.parametrize(("replies", "same", "expected"), [
    (["A:VERIFIED", "a.:VERIFIED", "A:HYPOTHESIS"], None, ("A", "VERIFIED")),
    (["A:VERIFIED", "A:HYPOTHESIS", "A:HYPOTHESIS"], None, ("A", "HYPOTHESIS")),
    (["A:VERIFIED", "B:VERIFIED", "a too:VERIFIED"], "SAME: 1, 3", ("A", "VERIFIED")),
    (["A:VERIFIED", "B:VERIFIED", "C:VERIFIED"], "SAME: 1", ("A", "UNKNOWN")),
])
def test_b3_needs_a_majority_of_verified_answers(fake_openrouter, replies, same, expected):
    url, seen, brain = fake_openrouter
    left, lock = list(replies), threading.Lock()

    def answer(body):
        if "Proposed answers" in body["messages"][-1]["content"]:
            assert "VERIFIED" not in body["messages"][-1]["content"]
            # Samples arrive in any order, so find each answer's number in the list.
            shown = {x.split(". ", 1)[1]: x.split(". ")[0]
                     for x in body["messages"][-1]["content"].splitlines() if ". " in x[:4]}
            picked = [replies[int(n) - 1].split(":")[0] for n in same[6:].split(",")]
            return {"content": "SAME: " + ", ".join(shown[a] for a in picked)}
        with lock:
            return _final(*left.pop(0).split(":"))

    brain["answer"] = answer
    payload, got = _ask(_rivals(url)["B3"])
    assert got["label"] == expected[1]
    if expected[1] != "UNKNOWN":
        assert got["answer"].rstrip(".").casefold().startswith(expected[0].casefold())
    assert len(payload["samples"]) == 3
    assert payload["total_cost_usd"] == pytest.approx(0.01 * len(seen))


@pytest.mark.parametrize("extra", [{"usage": {}}, {"usage": {"cost": 0.001, "is_byok": True}}])
def test_rival_cost_that_is_not_the_full_price_is_unknown(fake_openrouter, extra):
    url, _, brain = fake_openrouter
    brain["answer"] = lambda body: {**_final(), "_top": dict(extra)}
    assert _ask(_rivals(url)["B1"])[0]["total_cost_usd"] is None


def test_rival_errors_inside_a_normal_reply_and_refusals_are_noticed(fake_openrouter):
    url, _, brain = fake_openrouter
    brain["answer"] = lambda body: {"_top": {"choices": [], "error": {"message": "overloaded"}}}
    with pytest.raises(ValueError, match="overloaded"):
        _ask(_rivals(url)["B1"])
    brain["answer"] = lambda body: {"_top": {"status": 402}}
    for name in ("B1", "B2", "B3"):
        with pytest.raises(bench.RefusedError, match="402"):
            _ask(_rivals(url)[name])


@pytest.mark.parametrize("samples", [1, 4])
def test_votes_that_could_tie_are_refused(samples):
    with pytest.raises(ValueError, match="odd"):
        _rivals("http://localhost", samples)


def test_a_question_that_breaks_the_cost_limit_stops_the_run(tmp_path):
    def call(prompt):
        return {"text": "FINAL ANSWER: x\nLABEL: UNKNOWN", "total_cost_usd": 5.0}

    out = tmp_path / "r.jsonl"
    with pytest.raises(bench.RefusedError, match="max-call-usd"):
        bench.run(bench.fake_questions(9, 0, 0), _system(call), out, cap_usd=99, max_call_usd=1,
                  workers=1)
    assert len(bench.load_results(out)) == 1


def test_run_command_asks_all_four_systems(
        tmp_path, fake_reasoner, fake_openrouter, monkeypatch, capsys):
    rival_url, _, brain = fake_openrouter
    brain["answer"] = lambda body: _final()
    qfile, out = tmp_path / "q.jsonl", tmp_path / "r.jsonl"
    qfile.write_text("\n".join(map(json.dumps, bench.fake_questions(2, 0, 0))), encoding="utf-8")
    monkeypatch.setenv("REASONER_API_KEY", "key-a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "key-b")
    monkeypatch.setattr(sys, "argv", [
        "bench", "run", "--questions", str(qfile), "--results", str(out),
        "--url", fake_reasoner[0], "--rival-url", rival_url, "--preset", "research-premium",
        "--rival-model", "lab/strong", "--samples", "3", "--cap-usd", "9", "--max-call-usd", "0.6",
        "--server", "COMMIT=abc", "NEURO_CONTEXT_IN_PROMPTS=false", "STAKES_POLICY_MODE=off",
        "SPEND_CAP_PER_RUN_USD=0.5"])
    bench.main()
    assert json.loads(capsys.readouterr().out)["remaining"] == 0
    rows = bench.load_results(out)
    assert sorted(r["system"] for r in rows) == ["A", "A", "B1", "B1", "B2", "B2", "B3", "B3"]
    assert {(r["status"], r["label"]) for r in rows} == {("ok", "VERIFIED")}
    saved = out.read_text() + bench._meta_path(out).read_text()
    assert "key-a" not in saved and "key-b" not in saved


def test_reasoner_links_come_from_the_answer_when_the_api_lists_none():
    text = "See [the GDPR](https://a.test/x). Also https://b.test/y, and https://a.test/x."
    payload = {"synthesis": text, "claim_labels": {"FINAL ANSWER: 72 hours": "VERIFIED"}}
    assert bench.parse_reasoner(payload)["urls"] == ["https://a.test/x", "https://b.test/y"]
    listed = {**payload, "citations": [{"url": "https://c.test"}]}
    assert bench.parse_reasoner(listed)["urls"] == ["https://c.test"]
