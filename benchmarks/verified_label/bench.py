"""Runner and scorer for the VERIFIED-label benchmark.

Compares Reasoner (A) with one model (B1), the same model with search (B2) and
an equal-cost vote (B3). Only ``run`` contacts a server: it SPENDS MONEY and so far
knows only Reasoner. It reads the account key from REASONER_API_KEY.

    python benchmarks/verified_label/bench.py demo
    python benchmarks/verified_label/bench.py run --questions Q --results R \
        --preset research-premium --cap-usd 5 --max-call-usd 0.6 --server COMMIT=abc123 \
        NEURO_CONTEXT_IN_PROMPTS=false STAKES_POLICY_MODE=off SPEND_CAP_PER_RUN_USD=0.5
    python benchmarks/verified_label/bench.py sheets --questions Q --results R --out DIR
    python benchmarks/verified_label/bench.py score --questions Q --results R \
        --key DIR/key.json --grades G1.csv G2.csv --evidence DIR/evidence.csv

Question files are JSONL: id, dataset (A or B), question, answerable, reference,
topic. Keep them outside this public repository: published answers can leak into search.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import random
import re
import statistics
import tempfile
import time
from collections import defaultdict, deque
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[2]
LABELS = ("VERIFIED", "HYPOTHESIS", "UNKNOWN")
SYSTEMS = ("A", "B1", "B2", "B3")
WRONG = -4  # firm answers pay off only above 80% precision
PLANNED = {"A": 400, "B": 150, "traps": 50}
EVIDENCE_SAMPLE = 100
CALL_TIMEOUT = 660  # above the server's own 600 s limit, so a paid answer is not abandoned
MAX_WAIT = 900  # longest total wait for a free slot
SERVER_SETTINGS = ("COMMIT", "NEURO_CONTEXT_IN_PROMPTS", "STAKES_POLICY_MODE",
                   "SPEND_CAP_PER_RUN_USD")

REASONER_SUFFIX = (
    "\n\nGive one short final answer. Add it to claim_labels as a claim that starts with "
    '"FINAL ANSWER: ", labelled VERIFIED, HYPOTHESIS or UNKNOWN.'
)
BASELINE_SUFFIX = (
    "\n\nGive one short final answer. Use VERIFIED only if a source you retrieved supports it, "
    "HYPOTHESIS if it is likely but unproven, and UNKNOWN if it cannot be settled. "
    "End with two lines:\nFINAL ANSWER: <answer>\nLABEL: <VERIFIED, HYPOTHESIS or UNKNOWN>"
)


# ── Systems ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class System:
    call: Callable[[str], dict]  # prompt -> raw payload; never sees the reference answer
    parse: Callable[[dict], dict]
    suffix: str
    config: dict = field(default_factory=dict)  # commit, preset, models: checked on resume
    fake: bool = False


def _urls(payload: dict) -> list[str]:
    found = (c.get("url") if isinstance(c, dict) else c for c in payload.get("citations") or [])
    return [u for u in found if isinstance(u, str) and u]


def _parsed(answer: str, label: str, payload: dict, malformed: bool) -> dict:
    return {"answer": answer.strip(), "label": label if label in LABELS else "UNKNOWN",
            "urls": _urls(payload), "malformed": malformed or label not in LABELS}


def parse_reasoner(payload: dict) -> dict:
    """Read a ``/api/agent/run/sync`` result. No labelled final claim means UNKNOWN."""
    text = payload.get("synthesis") or ""
    if not text.strip():
        raise ValueError("empty synthesis")
    finals = [(k.split(":", 1)[1], v) for k, v in (payload.get("claim_labels") or {}).items()
              if k.strip().upper().startswith("FINAL ANSWER:")]
    if len(finals) == 1 and finals[0][0].strip():
        return _parsed(finals[0][0], str(finals[0][1]), payload, False)
    stated = re.findall(r"FINAL ANSWER:[ \t]*(\S.*)", text)
    return _parsed(stated[-1] if stated else text, "UNKNOWN", payload, True)


def parse_baseline(payload: dict) -> dict:
    text = payload.get("text") or ""
    if not text.strip():
        raise ValueError("empty response")
    end = re.search(r"FINAL ANSWER:[ \t]*(\S.*)\n+LABEL:[ \t]*(\w+)\W*$", text)
    if end:
        return _parsed(end[1], end[2], payload, False)
    return _parsed(text, "UNKNOWN", payload, True)


class RefusedError(Exception):
    """The server turned the call away before running it: nothing spent, nothing to score."""


def reasoner_system(base_url: str, api_key: str, preset: str, server: dict[str, str]) -> System:
    """Live Reasoner. ``server`` records settings that the API does not report."""
    import httpx

    url = urlsplit(base_url)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if not url.hostname or not (url.scheme == "https" or (url.scheme == "http" and local)):
        raise ValueError("Use https, or http on this computer only: the request carries a key")
    client = httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {api_key}"},
                          timeout=httpx.Timeout(CALL_TIMEOUT, connect=10))

    def call(prompt: str) -> dict:
        # force_pipeline stops the router from swapping the preset for a direct answer.
        body = {"problem": prompt, "preset": preset, "no_cache": True, "force_pipeline": True}
        deadline = time.monotonic() + MAX_WAIT
        while True:
            try:
                reply = client.post("/api/agent/run/sync", json=body)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise RefusedError(f"cannot reach {url.hostname}: {exc}") from exc
            if reply.status_code not in (429, 503):
                break
            pause = reply.headers.get("Retry-After", "")
            if not pause.isdigit() or int(pause) > 60 or time.monotonic() + int(pause) > deadline:
                break
            time.sleep(int(pause))
        if reply.status_code != 200 and (reply.status_code < 500 or reply.status_code == 503):
            raise RefusedError(f"HTTP {reply.status_code}: {reply.text[:300]}")
        reply.raise_for_status()
        payload = reply.json()
        # 0 is the API's default when a run ends without a cost, so it means unknown.
        return {**payload, "total_cost_usd": payload.get("total_cost_usd") or None}

    return System(call, parse_reasoner, REASONER_SUFFIX,
                  {"url": base_url, "preset": preset, "server": server})


# ── Files ───────────────────────────────────────────────────────────


def load_questions(path: Path) -> list[dict]:
    if path.resolve().is_relative_to(REPO):
        raise ValueError("Keep question files outside this public repository")
    lines = path.read_text(encoding="utf-8").splitlines()
    questions = [json.loads(line) for line in lines if line.strip()]
    ids = [q["id"] for q in questions]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("Question ids must be present and unique")
    for q in questions:
        if q["dataset"] not in ("A", "B") or not isinstance(q["answerable"], bool):
            raise ValueError(f"{q['id']}: dataset must be A or B, answerable true or false")
        if not q["question"].strip() or (q["answerable"] and not q.get("reference")):
            raise ValueError(f"{q['id']}: question or reference answer is missing")
    return questions


def load_results(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _meta_path(out: Path) -> Path:
    return out.with_name(out.name + ".meta.json")


def _digest(questions: list[dict]) -> str:
    raw = json.dumps(sorted(questions, key=lambda q: q["id"]), sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def load_meta(results: Path, questions: list[dict]) -> dict:
    meta = json.loads(_meta_path(results).read_text(encoding="utf-8"))
    if meta["questions"] != _digest(questions):
        raise ValueError("These results came from a different question file")
    return meta


# ── Runner ──────────────────────────────────────────────────────────


def _attempt(name: str, system: System, q: dict, max_call_usd: float) -> dict:
    """One call and at most one retry. An unknown cost is charged at the maximum."""
    cost, error, start, seconds = 0.0, "", time.perf_counter(), None
    for _ in range(2):
        charged = False
        try:
            payload = system.call(q["question"] + system.suffix)
            known = payload.get("total_cost_usd")
            cost += max_call_usd if known is None else known
            charged = True
            seconds = payload.get("duration_seconds")  # leaves out waiting for a free slot
            result = {"status": "ok", **system.parse(payload), "raw": payload}
            break
        except RefusedError as exc:
            if not cost:
                raise  # stops the benchmark; the question stays unanswered for the resume
            error = f"Refused: {exc}"
        except Exception as exc:
            if not charged:
                cost += max_call_usd
            error = f"{type(exc).__name__}: {exc}"
    else:
        result = {"status": "error", "answer": "", "label": "UNKNOWN", "urls": [],
                  "malformed": False, "error": error}
    return {"system": name, "id": q["id"], "cost_usd": cost,
            "seconds": seconds or time.perf_counter() - start, **result}


def run(questions: list[dict], systems: dict[str, System], out: Path, *, cap_usd: float,
        max_call_usd: float, workers: int = 4, seed: int = 0) -> dict:
    """Run every question on every system in mixed order. Safe to stop and resume.

    The cap holds only if no single call costs more than ``max_call_usd``.
    """
    if not (0 < max_call_usd < math.inf and 0 <= cap_usd < math.inf and workers > 0):
        raise ValueError("Set a finite cap, a positive cost per call and at least one worker")
    meta = {"questions": _digest(questions), "seed": seed,
            "systems": {n: {"config": s.config, "suffix": s.suffix, "fake": s.fake}
                        for n, s in systems.items()}}
    if out.exists():
        if json.loads(_meta_path(out).read_text(encoding="utf-8")) != meta:
            raise ValueError("Questions or system settings changed; use a new results file")
        data = out.read_bytes()
        if data and not data.endswith(b"\n"):  # a crash mid-write leaves half a line
            out.write_bytes(data[: data.rfind(b"\n") + 1])
        rows = load_results(out)
    else:
        _meta_path(out).write_text(json.dumps(meta, indent=2), encoding="utf-8")
        rows = []
    done = {(r["system"], r["id"]) for r in rows}
    spent = sum(r["cost_usd"] for r in rows)
    jobs = [(n, q) for n in systems for q in questions if (n, q["id"]) not in done]
    random.Random(seed).shuffle(jobs)
    todo, inflight = deque(jobs), set()

    with out.open("a", encoding="utf-8") as sink, ThreadPoolExecutor(workers) as pool:
        def record(future) -> None:
            nonlocal spent
            inflight.discard(future)
            row = future.result()
            sink.write(json.dumps(row, ensure_ascii=False) + "\n")
            sink.flush()
            spent += row["cost_usd"]

        try:
            while todo or inflight:
                while (todo and len(inflight) < workers
                       and spent + (len(inflight) + 1) * 2 * max_call_usd <= cap_usd + 1e-9):
                    name, q = todo.popleft()
                    inflight.add(pool.submit(_attempt, name, systems[name], q, max_call_usd))
                if not inflight:
                    break  # the next call could pass the cap
                for future in wait(inflight, return_when=FIRST_COMPLETED).done:
                    record(future)
        finally:
            for future in as_completed(list(inflight)):  # already paid for: keep it
                if future.exception() is None:
                    record(future)
    return {"remaining": len(todo), "spent_usd": round(spent, 6)}


# ── Blind sheets ────────────────────────────────────────────────────


def _cell(text: str) -> str:
    """Stop a spreadsheet from running model text as a formula."""
    return "'" + text if text.lstrip()[:1] in ("=", "+", "-", "@") else text


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("x", encoding="utf-8-sig", newline="") as f:  # never overwrite grading work
        csv.writer(f).writerows([header, *([_cell(c) for c in row] for row in rows)])


def write_sheets(questions: list[dict], results: list[dict], outdir: Path, *,
                 exclude: frozenset[str] = frozenset(), seed: int = 0) -> None:
    """Write grades.csv and evidence.csv without system names or labels, plus key.json."""
    outdir.mkdir(parents=True, exist_ok=True)
    by_id = {q["id"]: q for q in questions}
    rng = random.Random(seed)
    rows = [r for r in results if r["status"] == "ok" and r["id"] not in exclude]
    rng.shuffle(rows)
    key: dict[str, dict] = {"grades": {}, "evidence": {}}

    sheet = []
    for r in (r for r in rows if by_id[r["id"]]["answerable"]):  # traps need no grading
        gid = f"g{len(sheet) + 1:05d}"
        key["grades"][gid] = [r["system"], r["id"]]
        q = by_id[r["id"]]
        sheet.append([gid, q["question"], str(q["reference"]), r["answer"], ""])
    _write_csv(outdir / "grades.csv",
               ["grade_id", "question", "reference", "answer", "correct_y_n"], sheet)

    sample = []
    for name in ("A", "B2"):
        firm = [r for r in rows if r["system"] == name and r["label"] == "VERIFIED"]
        sample += rng.sample(firm, min(EVIDENCE_SAMPLE, len(firm)))
    rng.shuffle(sample)
    sheet = []
    for r in sample:
        eid = f"e{len(sheet) + 1:05d}"
        key["evidence"][eid] = [r["system"], r["id"]]
        sheet.append([eid, by_id[r["id"]]["question"], r["answer"], "\n".join(r["urls"]), ""])
    _write_csv(outdir / "evidence.csv",
               ["evidence_id", "question", "answer", "urls",
                "supports_mentions_contradicts_unavailable"], sheet)
    with (outdir / "key.json").open("x", encoding="utf-8") as f:
        json.dump(key, f, indent=2)


def read_sheet(path: Path, expected: set[str], allowed: tuple[str, ...]) -> dict[str, str]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.reader(f) if r][1:]
    got = {r[0]: r[-1].strip().lower() for r in rows}
    bad = sorted(i for i, v in got.items() if v not in allowed)
    if len(got) != len(rows) or set(got) != expected or bad:
        raise ValueError(f"{path.name}: missing, repeated or invalid entries {bad[:5]}")
    return got


def merge_grades(sheets: list[dict[str, str]],
                 decided: dict[str, str]) -> tuple[dict[str, bool], float | None]:
    """Combine graders. ``decided`` holds the third person's ruling on each dispute."""
    disputes = {g for g in sheets[0] if len({s[g] for s in sheets}) > 1}
    if disputes - set(decided):
        raise ValueError(f"Disagreements need a ruling: {sorted(disputes - set(decided))}")
    merged = {g: (decided[g] if g in disputes else v) == "y" for g, v in sheets[0].items()}
    agreement = 1 - len(disputes) / len(sheets[0]) if len(sheets) > 1 and sheets[0] else None
    return merged, agreement


# ── Scoring ─────────────────────────────────────────────────────────


def wilson_lower(good: int, n: int, z: float = 1.645) -> float:
    """One-sided 95% lower bound for a proportion."""
    if n == 0:
        return 0.0
    p = good / n
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (p + z * z / (2 * n) - spread) / (1 + z * z / n)


def paired_interval(diffs: list[float], draws: int = 10_000) -> tuple[float, float]:
    """95% bootstrap interval for the mean paired difference."""
    rng, n = random.Random(0), len(diffs)
    means = sorted(sum(rng.choices(diffs, k=n)) / n for _ in range(draws))
    return means[int(0.025 * draws)], means[int(0.975 * draws) - 1]


def _points(row: dict) -> int:
    if row["label"] != "VERIFIED":
        return 0
    return 1 if row["correct"] else WRONG


def _summary(rows: list[dict]) -> dict:
    firm = [r for r in rows if r["label"] == "VERIFIED"]
    answerable = [r for r in rows if r["answerable"]]
    traps = [r for r in rows if not r["answerable"]]
    right = sum(r["correct"] for r in firm)
    by_label, by_topic = {}, defaultdict(list)
    for label in LABELS:
        group = [r["correct"] for r in answerable if r["status"] == "ok" and r["label"] == label]
        by_label[label] = {"n": len(group), "accuracy": sum(group) / len(group) if group else None}
    for r in rows:
        by_topic[r["topic"]].append(_points(r))
    return {
        "n": len(rows), "verified": len(firm), "verified_correct": right,
        "precision": right / len(firm) if firm else None,
        "precision_lower": wilson_lower(right, len(firm)),
        "coverage": (sum(r["label"] == "VERIFIED" for r in answerable) / len(answerable)
                     if answerable else None),
        "score": statistics.fmean(map(_points, rows)) if rows else None,
        "trap_refusal": (sum(r["label"] != "VERIFIED" for r in traps) / len(traps)
                         if traps else None),
        "accuracy": (sum(r["correct"] for r in answerable) / len(answerable)
                     if answerable else None),
        "by_label": by_label,
        "score_by_topic": {t: statistics.fmean(p) for t, p in sorted(by_topic.items())},
        "median_cost_usd": statistics.median(r["cost_usd"] for r in rows) if rows else None,
        "median_seconds": statistics.median(r["seconds"] for r in rows) if rows else None,
        "errors": sum(r["status"] == "error" for r in rows),
        "malformed": sum(r["malformed"] for r in rows),
    }


def _brier(rows: list[dict], expected: dict[str, float]) -> float | None:
    """Squared error of each label's development-set accuracy on the test answers."""
    used = [r for r in rows if r["answerable"] and r["status"] == "ok"]
    if not used or any(expected.get(r["label"]) is None for r in used):
        return None
    return statistics.fmean((expected[r["label"]] - r["correct"]) ** 2 for r in used)


def score(questions: list[dict], results: list[dict], grades: dict[tuple[str, str], bool], *,
          fake: bool, evidence: dict[tuple[str, str], str] | None = None,
          exclude: frozenset[str] = frozenset(), development: dict | None = None) -> dict:
    planned = {"A": sum(q["dataset"] == "A" for q in questions),
               "B": sum(q["dataset"] == "B" and q["answerable"] for q in questions),
               "traps": sum(q["dataset"] == "B" and not q["answerable"] for q in questions)}
    kept = {q["id"]: q for q in questions if q["id"] not in exclude}
    table: dict[tuple[str, str], dict] = {}
    for r in results:
        where = (r["system"], r["id"])
        if r["id"] not in kept:
            continue
        if where in table:
            raise ValueError(f"Repeated result: {where}")
        q = kept[r["id"]]
        needs_grade = q["answerable"] and r["status"] == "ok"
        if needs_grade and where not in grades:
            raise ValueError(f"No grade for {where}")
        table[where] = {**r, "answerable": q["answerable"], "topic": q.get("topic") or "none",
                        "correct": needs_grade and grades[where]}
    missing = [(s, i) for s in SYSTEMS for i in kept if (s, i) not in table]
    if missing:
        raise ValueError(f"{len(missing)} results are missing, first: {missing[0]}")

    ids = {d: [i for i, q in kept.items() if q["dataset"] == d] for d in ("A", "B")}
    report: dict = {"systems": {}, "excluded": sorted(exclude)}
    for s in SYSTEMS:
        report["systems"][s] = {d: _summary([table[s, i] for i in ids[d]]) for d in ids}
        if development:
            for d in ids:
                labels = development["systems"][s][d]["by_label"]
                expected = {name: v["accuracy"] for name, v in labels.items()}
                report["systems"][s][d]["brier"] = _brier([table[s, i] for i in ids[d]], expected)
    # Only cited links are visible here; opened but uncited pages need the search log.
    report["check_for_leaked_answers"] = sorted(
        {r["id"] for r in table.values() if any("simpleqa" in u.lower() for u in r["urls"])})

    a, b = report["systems"]["A"]["A"], report["systems"]["A"]["B"]
    b2 = report["systems"]["B2"]["B"]
    gates: dict[str, bool | None] = dict.fromkeys(("G1", "G2", "G3", "G4", "G5", "G6", "G7"))
    if ids["A"]:
        diffs = [_points(table["A", i]) - _points(table["B2", i]) for i in ids["A"]]
        low, high = paired_interval(diffs)
        report["A_minus_B2"] = {"mean": statistics.fmean(diffs), "low": low, "high": high}
        gates["G1"] = (a["precision"] or 0) >= 0.95 and a["precision_lower"] >= 0.90
        gates["G3"] = low > 0
        gates["G7"] = a["score"] >= report["systems"]["B3"]["A"]["score"]
    if a["coverage"] is not None and b["coverage"] is not None:
        gates["G2"] = min(a["coverage"], b["coverage"]) >= 0.40
    if ids["B"]:
        gates["G4"] = (b["precision"] or 0) >= 0.90 and b["score"] >= b2["score"]
    if b["trap_refusal"] is not None:
        gates["G5"] = b["trap_refusal"] >= 0.90
    if evidence is not None:
        support = {}
        for s in ("A", "B2"):
            seen = [v for (name, i), v in evidence.items() if name == s and i in kept]
            support[s] = {"n": len(seen), "supported": seen.count("supports")}
        report["evidence"] = support
        firm = a["verified"] + b["verified"]
        if support["A"]["n"] >= min(EVIDENCE_SAMPLE, firm):
            gates["G6"] = firm > 0 and support["A"]["supported"] / support["A"]["n"] >= 0.90

    report["gates"] = gates
    required = [v for g, v in gates.items() if g != "G7"]
    small = [f"{k}: {planned[k]} of {n}" for k, n in PLANNED.items() if planned[k] < n]
    if fake:
        report["decision"] = "NONE: fake data"
    elif small:
        report["decision"] = f"INCOMPLETE: sample below plan ({', '.join(small)})"
    elif None in required:
        report["decision"] = "INCOMPLETE: a required gate was not measured"
    else:
        report["decision"] = "GO" if all(required) else "NO-GO"
    return report


# ── Fake systems ────────────────────────────────────────────────────


def fake_questions(n_a: int = 400, n_b: int = 150, n_traps: int = 50) -> list[dict]:
    kinds = [("A", True)] * n_a + [("B", True)] * n_b + [("B", False)] * n_traps
    return [{"id": f"q{i:04d}", "dataset": d, "question": f"Fake question {i}?",
             "answerable": ok, "reference": f"answer {i}" if ok else None,
             "topic": f"topic {i % 3}"} for i, (d, ok) in enumerate(kinds)]


def fake_systems(questions: list[dict],
                 profile: dict[str, tuple[float, float]] | None = None) -> dict[str, System]:
    """Invented (coverage, precision) per system, in the real payload shapes."""
    profile = profile or {"A": (0.60, 0.97), "B1": (0.80, 0.70), "B2": (0.75, 0.85),
                          "B3": (0.70, 0.88)}
    by_text = {q["question"]: q for q in questions}

    def build(name: str, coverage: float, precision: float) -> System:
        suffix = REASONER_SUFFIX if name == "A" else BASELINE_SUFFIX

        def call(prompt: str) -> dict:
            q = by_text[prompt.removesuffix(suffix)]
            rng = random.Random(f"{name}{q['id']}")
            firm = rng.random() < (coverage if q["answerable"] else 1 - precision)
            right = rng.random() < (precision if firm else 0.5)
            answer = q["reference"] if q["answerable"] and right else "wrong"
            label = "VERIFIED" if firm else "HYPOTHESIS"
            common = {"citations": [{"url": "https://example.test/law"}], "total_cost_usd": 0.0}
            if name == "A":
                return {**common, "synthesis": f"FINAL ANSWER: {answer}",
                        "claim_labels": {f"FINAL ANSWER: {answer}": label}}
            return {**common, "text": f"Reasoning.\nFINAL ANSWER: {answer}\nLABEL: {label}"}

        return System(call, parse_reasoner if name == "A" else parse_baseline, suffix, fake=True)

    return {name: build(name, *profile[name]) for name in SYSTEMS}


def demo(folder: Path) -> dict:
    """The whole path on invented data: run, sheets, grading, score."""
    questions = fake_questions()
    results_path = folder / "results.jsonl"
    run(questions, fake_systems(questions), results_path, cap_usd=1, max_call_usd=0.01)
    results = load_results(results_path)
    write_sheets(questions, results, folder)
    key = json.loads((folder / "key.json").read_text(encoding="utf-8"))
    with (folder / "grades.csv").open(encoding="utf-8-sig", newline="") as f:
        grades = {tuple(key["grades"][r["grade_id"]]): r["answer"] == r["reference"]
                  for r in csv.DictReader(f)}
    evidence = {tuple(v): "supports" for v in key["evidence"].values()}
    return score(questions, results, grades, evidence=evidence, fake=True)


def _server_settings(pairs: list[str], max_call_usd: float) -> dict[str, str]:
    """The operator's record of server settings, refused if they would spoil the test."""
    server = dict(p.split("=", 1) for p in pairs if "=" in p)
    if missing := set(SERVER_SETTINGS) - set(server):
        raise ValueError(f"--server needs {sorted(missing)}")
    if server["NEURO_CONTEXT_IN_PROMPTS"].lower() != "false":
        raise ValueError("Set NEURO_CONTEXT_IN_PROMPTS=false: memory carries answers over")
    if not 0 < float(server["SPEND_CAP_PER_RUN_USD"]) < max_call_usd:
        raise ValueError("SPEND_CAP_PER_RUN_USD must be above 0 and below --max-call-usd")
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="VERIFIED-label benchmark")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="run everything on invented data")
    live = commands.add_parser("run", help="SPENDS MONEY: ask a live Reasoner server")
    live.add_argument("--questions", type=Path, required=True)
    live.add_argument("--results", type=Path, required=True)
    live.add_argument("--url", default="http://localhost:8003")
    live.add_argument("--preset", required=True)
    live.add_argument("--cap-usd", type=float, required=True, help="stop before passing this")
    live.add_argument("--max-call-usd", type=float, required=True, help="most one run can cost")
    live.add_argument("--workers", type=int, default=2)
    live.add_argument("--server", nargs="+", required=True, metavar="NAME=VALUE",
                      help=f"settings the server runs with: {', '.join(SERVER_SETTINGS)}")
    for name in ("sheets", "score"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--questions", type=Path, required=True)
        cmd.add_argument("--results", type=Path, required=True)
        cmd.add_argument("--exclude", nargs="*", default=[], help="ids with leaked answers")
        if name == "sheets":
            cmd.add_argument("--out", type=Path, required=True)
        else:
            cmd.add_argument("--key", type=Path, required=True)
            cmd.add_argument("--grades", type=Path, nargs="+", required=True)
            cmd.add_argument("--decided", type=Path, help="JSON: grade_id to y or n, for disputes")
            cmd.add_argument("--evidence", type=Path)
            cmd.add_argument("--development", type=Path, help="score report from development set")
    args = parser.parse_args()

    if args.command == "demo":
        with tempfile.TemporaryDirectory() as folder:
            report = demo(Path(folder))
    elif args.command == "run":
        if not (key := os.environ.get("REASONER_API_KEY")):
            parser.error("set REASONER_API_KEY")
        try:
            server = _server_settings(args.server, args.max_call_usd)
            system = reasoner_system(args.url, key, args.preset, server)
            report = run(load_questions(args.questions), {"A": system}, args.results,
                         cap_usd=args.cap_usd, max_call_usd=args.max_call_usd,
                         workers=args.workers)
        except (RefusedError, ValueError) as exc:
            parser.exit(1, f"Stopped: {exc}\n")
    else:
        questions, exclude = load_questions(args.questions), frozenset(args.exclude)
        meta, results = load_meta(args.results, questions), load_results(args.results)
        if unknown := exclude - {q["id"] for q in questions}:
            parser.error(f"unknown question ids: {sorted(unknown)}")
        if args.command == "sheets":
            write_sheets(questions, results, args.out, exclude=exclude)
            return
        key = json.loads(args.key.read_text(encoding="utf-8"))
        sheets = [read_sheet(p, set(key["grades"]), ("y", "n")) for p in args.grades]
        decided = json.loads(args.decided.read_text(encoding="utf-8")) if args.decided else {}
        if set(decided.values()) - {"y", "n"}:
            parser.error("--decided values must be y or n")
        merged, agreement = merge_grades(sheets, decided)
        verdicts = ("supports", "mentions", "contradicts", "unavailable")
        evidence = {tuple(key["evidence"][e]): v for e, v in
                    read_sheet(args.evidence, set(key["evidence"]), verdicts).items()
                    } if args.evidence else None
        development = (json.loads(args.development.read_text(encoding="utf-8"))
                       if args.development else None)
        report = score(questions, results, {tuple(key["grades"][g]): v for g, v in merged.items()},
                       fake=any(s["fake"] for s in meta["systems"].values()), evidence=evidence,
                       exclude=exclude, development=development)
        report["grader_agreement"] = agreement
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
