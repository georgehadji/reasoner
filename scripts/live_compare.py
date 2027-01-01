"""One-off: answers from 23 Western presets on their old and new models. Real, billed calls.

`python scripts/live_compare.py` runs everything and stops launching runs when the
money spent plus the worst case of the runs in flight would pass LIMIT_USD.
Answers go to live-compare/answers.jsonl under random ids; live-compare/key.json
says which models wrote which, so the answers can be graded blind.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = json.loads((ROOT / "scripts" / "live_compare_data.json").read_text(encoding="utf-8"))
OUT = ROOT / "live-compare"
LIMIT_USD = 15.0
WORKERS = 6
RUN_TIMEOUT = 900
FAKE = os.getenv("LIVE_COMPARE_FAKE") == "1"
# No other provider's key reaches a run, so OpenRouter is the only account billed.
OTHER_KEYS = ("_API_KEY", "_TOKEN", "_SECRET")

GENERAL = [
    "We are a 12-person software company with 9 months of cash. Our largest customer, 45% of "
    "revenue, offers to buy an exclusive licence to our product for 18 months of their current "
    "fees paid up front. Should we accept? Say what would change your answer.",
    "A screening test has 90% sensitivity and 91% specificity for a disease with 1% prevalence. "
    "A hospital will screen 10,000 people and wants to send every positive for a biopsy, but can "
    "do only 200 biopsies a month. Is the plan workable, and what should it do instead? "
    "Show the numbers.",
]
CODING = [
    "Write a Python class TTLCache(maxsize, ttl, clock=time.monotonic) with get(key, default=None), "
    "set(key, value) and __len__. Entries expire ttl seconds after set; when full, evict the least "
    "recently used live entry. It must be thread-safe. Standard library only.",
    "Write a Python function parse_duration(text) that returns seconds as an int for strings such "
    "as '1h30m', '2d', '45s' and '1d2h3m4s'. Units must appear in the order d, h, m, s, each at "
    "most once. Raise ValueError for anything else, including an empty string. Standard library only.",
]
WRITING = [
    "Are heat pumps a better choice than gas boilers when renovating homes in southern Europe?",
    "Why did the Tacoma Narrows Bridge collapse in 1940, and what did engineers change afterwards?",
]


def question(preset: str, n: int) -> str:
    if preset.startswith("coding"):
        return CODING[n]
    return (WRITING if preset.startswith(("article", "writing")) else GENERAL)[n]


async def one(preset: str, lineup: str, n: int) -> dict:
    if lineup == "old":
        from reasoner.domain.preset_registry_western import WESTERN_PRESETS

        WESTERN_PRESETS[preset] = DATA["old"][preset]
    if FAKE:
        sys.argv = [sys.argv[0], "8099"]
        sys.path.insert(0, str(ROOT / ".claude" / "skills" / "verify"))
        import mock_server  # noqa: F401
    from reasoner import headless
    from reasoner.presets import PRESETS

    assert PRESETS[preset].routing == (
        DATA["old"][preset]["routing"] if lineup == "old" else PRESETS[preset].routing
    )
    result = await headless.ask(question(preset, n), preset=preset)
    state = result.state
    final = getattr(state, "final_solution", None)
    await headless.shutdown()
    return {
        "action": result.action,
        "error": result.error,
        "answer": dataclasses.asdict(final) if final else result.answer or "",
        "coding": getattr(state, "coding_state", None) if preset.startswith("coding") else None,
        "errors": [str(e)[:300] for e in getattr(state, "errors", [])],
        "degradations": [str(d)[:300] for d in getattr(state, "degradations", None) or []],
        "cost": getattr(state, "total_cost_usd", 0.0),
        "usage": getattr(state, "detailed_token_usage", None),
    }


def key_usage() -> float:
    """What OpenRouter says this key has spent so far."""
    if FAKE:
        return 0.0
    import httpx

    response = httpx.get(
        "https://openrouter.ai/api/v1/key",
        headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"},
        timeout=30,
    )
    response.raise_for_status()
    return float(response.json()["data"]["usage"])


def load_key() -> None:
    """Take OPENROUTER_API_KEY, and nothing else, from the .env named in LIVE_COMPARE_ENV."""
    path = os.getenv("LIVE_COMPARE_ENV")
    if path:
        from dotenv import dotenv_values

        os.environ["OPENROUTER_API_KEY"] = dotenv_values(path)["OPENROUTER_API_KEY"] or ""


def check_key() -> str | None:
    """One 1-token call: a rejected key or an empty balance shows before any run."""
    if FAKE:
        return None
    import httpx

    response = httpx.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"},
        json={"model": "mistralai/mistral-small-2603", "max_tokens": 1,
              "messages": [{"role": "user", "content": "ok"}]},
        timeout=60,
    )
    return None if response.is_success else f"HTTP {response.status_code}"


async def spawn(preset: str, lineup: str, n: int) -> dict:
    """A process, home and working folder of its own, so no run reads another's cache or memory."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        target = Path(tmp) / "result.json"
        kept = {
            k: v for k, v in os.environ.items()
            if k == "OPENROUTER_API_KEY" or not k.upper().endswith(OTHER_KEYS)
        }
        env = {
            **kept, "HOME": tmp, "USERPROFILE": tmp, "PYTHONUTF8": "1", "NEURO_DATA_DIR": f"{tmp}/neuro", "RUN_CACHE_DIR": f"{tmp}/runs",
            "PYTHONPATH": str(ROOT / "src"), "CSRF_ENFORCE_BACKEND": "false",
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable, __file__, preset, lineup, str(n), str(target),
            cwd=tmp, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), RUN_TIMEOUT)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return {"error": f"timed out after {RUN_TIMEOUT}s", "answer": ""}
        if not target.exists():
            return {"error": "crashed: " + err.decode(errors="replace")[-600:], "answer": ""}
        return json.loads(target.read_text(encoding="utf-8"))


async def main() -> int:
    load_key()
    if problem := check_key():
        print(f"STOPPED before spending: OpenRouter answered {problem}")
        return 1
    OUT.mkdir(exist_ok=True)
    only = os.getenv("LIVE_COMPARE_ONLY", "").split()
    presets = [p for p in DATA["old"] if not only or p in only]
    jobs = [(p, lineup, n) for n in (0, 1) for p in presets for lineup in ("old", "new")]
    start = key_usage()
    reported = 0.0
    in_flight: dict[asyncio.Task, tuple[tuple, float]] = {}
    answers, key, skipped = [], {}, []

    def billed() -> float:
        try:
            return key_usage() - start
        except Exception as exc:  # a blip here must not lose paid answers
            print(f"usage check failed: {type(exc).__name__}", flush=True)
            return 0.0

    def spent() -> float:
        return max(reported, billed())

    def save() -> dict:
        """After every run, in an order that says nothing about who wrote what."""
        rows = sorted(answers, key=lambda a: a["id"])
        (OUT / "answers.jsonl").write_text(
            "".join(json.dumps(a, default=str) + "\n" for a in rows), encoding="utf-8")
        totals = {"reported": reported, "openrouter": billed(), "skipped": skipped}
        (OUT / "key.json").write_text(
            json.dumps({"runs": key, "totals": totals}), encoding="utf-8")
        return totals

    while jobs or in_flight:
        while jobs and len(in_flight) < WORKERS:
            worst = DATA["ceiling"][jobs[0][0]]
            if spent() + sum(w for _, w in in_flight.values()) + worst > LIMIT_USD:
                break
            job = jobs.pop(0)
            in_flight[asyncio.create_task(spawn(*job))] = (job, worst)
        if not in_flight:
            skipped, jobs = jobs, []
            break
        done, _ = await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            (preset, lineup, n), worst = in_flight.pop(task)
            result = task.result()
            # A run that died without a total is counted at its worst case.
            reported += result["cost"] if "cost" in result else worst
            run_id = uuid.uuid4().hex[:8]
            key[run_id] = {"preset": preset, "lineup": lineup, "q": n, "cost": result.get("cost"),
                           "usage": result.get("usage")}
            answers.append({
                "id": run_id, "pair": f"{preset}#{n}", "question": question(preset, n),
                **{k: v for k, v in result.items() if k not in ("cost", "usage")},
            })
            save()
            if "402" in str(result.get("error")) + str(result.get("errors")):
                print("STOPPING: OpenRouter is out of credit", flush=True)
                skipped, jobs = [*skipped, *jobs], []
            print(f"{len(answers)} done, ${reported:.2f} reported", flush=True)
    totals = save()
    print(json.dumps(totals))
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 5:
        _, preset_, lineup_, n_, target_ = sys.argv
        Path(target_).write_text(
            json.dumps(asyncio.run(one(preset_, lineup_, int(n_))), default=str), encoding="utf-8")
    else:
        sys.exit(asyncio.run(main()))
