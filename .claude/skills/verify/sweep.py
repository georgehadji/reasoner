# ruff: noqa: E501
"""Try to break the real HTTP API with fake models (mock_server.py). About 20 seconds, no key, no cost.

    python .claude/skills/verify/sweep.py [preset ...]     # the presets your change touches, besides the default

Prints one line per check and exits 1 if any failed. The app's log goes to the file named at the end.
"""

import json
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

PORT = 8014
BASE = f"http://127.0.0.1:{PORT}"
presets = sys.argv[1:]
sys.argv = [sys.argv[0], str(PORT)]
screen = sys.stdout
log = Path(tempfile.gettempdir(), f"reasoner-sweep-{uuid.uuid4().hex[:8]}.log")
sys.stdout = sys.stderr = open(log, "w", encoding="utf-8", buffering=1)  # noqa: SIM115 - open until the process ends

try:
    import httpx
    import mock_server
    import uvicorn
except BaseException as exc:
    print(f"the backend does not start: {exc!r}\nlog: {log}", file=screen)
    raise SystemExit(1) from exc

mock = mock_server.mock
failed = 0


def question():
    return f"Should bakery {uuid.uuid4().hex[:6]} open on Sundays?"  # new each time: the app answers a repeat from its cache


def post(path, body, mode="ok", until=lambda events: False, limit=60):
    """The status and the events of a stream; leaves it when `until` says so."""
    if mode:
        mock.update(mode=mode, calls=0, blocked=[])
    events, end = [], time.time() + limit
    with httpx.stream("POST", BASE + path, json=body, timeout=limit) as response:
        if response.status_code != 200:
            return response.status_code, [json.loads(response.read())]
        for line in response.iter_lines():
            if line.startswith("data:") and line[5:].strip() != "[DONE]":
                events.append(json.loads(line[5:]))
            if until(events):
                break
            if time.time() > end:
                raise TimeoutError(f"no end after {limit} s")
    return 200, events


def answer(events):
    text = "".join(e.get("text", "") for e in events if e.get("type") == "text_chunk")
    phases = [e.get("data") or {} for e in events if e.get("type") == "phase_complete"]
    files = [f for data in phases for f in (data.get("coding_state") or {}).get("final_files", [])]
    return text or "".join(f.get("content", "") for f in files)  # Coding streams no text: its files are the answer


def check(name, test):
    global failed
    started = time.time()
    try:
        problem = test()
    except Exception as exc:
        problem = repr(exc)
    failed += bool(problem)
    print(f"{'FAIL' if problem else 'ok  '} {name} ({time.time() - started:.1f} s){': ' + str(problem)[:400] if problem else ''}", file=screen, flush=True)


def answers(mode="ok", **body):
    def test():
        status, events = post("/api/run", {"problem": question(), **body}, mode)
        bad = [e for e in events if e.get("type") in ("error", "phase_error")]
        if status != 200 or bad or events[-1].get("type") != "done" or not answer(events):
            return status, bad or events[-1]
    return test


def fails_openly(mode):
    def test():
        status, events = post("/api/run", {"problem": question()}, mode)
        if status == 200 and (answer(events) or not any(e.get("type") == "error" for e in events) or events[-1].get("type") != "done"):
            return "no model answered, but the stream does not say so", events[-1]
    return test


def refuses(**body):
    def test():
        status, events = post("/api/run", {"problem": question(), **body})
        if status not in (400, 413, 422) or mock["calls"]:
            return status, mock["calls"], events[-1]
    return test


def repeat():
    body = {"problem": question()}
    first = answer(post("/api/run", body)[1])
    second = answer(post("/api/run", body)[1])
    if mock["calls"] or first != second:
        return f"{mock['calls']} model calls for a repeated question, same answer: {first == second}"


def followup():
    status, events = post("/api/run-followup", {
        "question": question(), "conversation_id": uuid.uuid4().hex, "previous_synthesis": "Open on Sundays.",
        "history": [{"role": "user", "content": "Should we open?"}, {"role": "assistant", "content": "Open on Sundays."}]})
    if status != 200 or not answer(events):
        return status, events[-1]


def quiet_after(calls):
    time.sleep(4)  # longer than one slow reply
    if mock["calls"] > calls:
        return f"{mock['calls'] - calls} more model calls after the end"


def leave():
    post("/api/run", {"problem": question()}, "slow", until=lambda events: mock["calls"] > 0)
    time.sleep(1)
    return quiet_after(mock["calls"])


def stop():
    run_id, answers_seen, seen = str(uuid.uuid4()), [], []

    def press(events):
        if mock["calls"] and not answers_seen:
            token = next(e["stop_token"] for e in events if e.get("stop_token"))
            wrong = httpx.post(f"{BASE}/api/stop", params={"run_id": run_id}, headers={"X-Stop-Token": "wrong"})
            right = httpx.post(f"{BASE}/api/stop", params={"run_id": run_id}, headers={"X-Stop-Token": token})
            answers_seen.extend([wrong.status_code, right.status_code])
            seen.append(mock["calls"])
        return False

    _, events = post("/api/run", {"problem": question(), "client_run_id": run_id}, "slow", until=press)
    if answers_seen != [403, 200]:
        return f"wrong token, right token: {answers_seen}, wanted [403, 200]"
    if answer(events):
        return "a stopped run still gave an answer"
    return quiet_after(mock["calls"])


server = uvicorn.Server(uvicorn.Config(mock_server.app, host="127.0.0.1", port=PORT, log_level="warning"))
thread = threading.Thread(target=server.run, daemon=True)
thread.start()
while not server.started:
    if not thread.is_alive():
        print(f"the server did not start: is port {PORT} taken?\nlog: {log}", file=screen)
        raise SystemExit(1)
    time.sleep(0.1)

check("health", lambda: None if httpx.get(f"{BASE}/api/health").json()["status"] == "healthy" else "not healthy")
check("default preset answers", answers())
for preset in presets:
    check(f"{preset} answers", answers(preset=preset))
check("a third of the calls fail, still answers", answers("flaky"))
check("follow-up answers", followup)
check("same question twice costs nothing", repeat)
for scenario in ("notjson", "empty", "nokey", "down"):
    check(f"models {scenario}: says it failed", fails_openly(scenario))
check("works again after an outage", answers())
check("empty question refused", refuses(problem="   "))
check("huge question refused", refuses(problem="word " * 60_000))
check("unknown field refused", refuses(surprise=1))
check("unknown preset refused", refuses(preset="nope"))
check("leaving halfway stops the calls", leave)
check("Stop needs its token and stops the calls", stop)

server.should_exit = True
thread.join(10)
print(f"{failed} failed. log: {log}", file=screen, flush=True)
sys.exit(bool(failed))
