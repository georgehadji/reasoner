"""Remove health entries that were stored before Learn refused them.

Health text is special-category data (GDPR Art. 9) and is never stored now
(``NeuroService.ingest``), but entries saved earlier stay on disk. Stop the
backend first: a live one appends to the files this rewrites.

    PYTHONPATH=src python -m reasoner.neuro.purge_health           # count only
    PYTHONPATH=src python -m reasoner.neuro.purge_health --apply   # delete for good

It prints counts and file paths, never memory text. Safe to run again.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import json
import os
import sys
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from reasoner.domain.stakes import StakesDomain
from reasoner.hypergate.stakes_patterns import match_stakes
from reasoner.neuro.config import NeuroConfig, load_config
from reasoner.utils.atomic_file import locked


def health_match(prompt: str, response: str, metadata: dict | None) -> str | None:
    """Which part makes this memory a health entry: "question", "answer" or None.

    A run is judged by its question alone, so a run about code that says
    "diagnose" keeps its memory. In anything else the answer counts too: a
    follow-up question often names no health word.
    """
    if match_stakes(prompt) is StakesDomain.HEALTH:
        return "question"
    meta = metadata or {}
    # Runs stored before the provenance label existed carry their preset instead.
    label = meta.get("provenance", "pipeline_synthesis" if "preset" in meta else None)
    if label != "pipeline_synthesis" and match_stakes(response) is StakesDomain.HEALTH:
        return "answer"
    return None


def _parts(record: object) -> tuple[str, str, dict | None]:
    """(prompt, response, metadata) of an exchange or an L1/L2 entry. Raises on another shape."""
    if not isinstance(record, dict) or record.get("_type") == "unparsed":
        raise ValueError("not a memory record")
    if "content" in record:
        # The last marker, not the first: a question may hold a pasted chat, and
        # all of the question must be checked. An answer that holds the marker
        # is then partly checked as question, which can only remove more.
        prompt, _, response = str(record["content"]).rpartition("\nAssistant: ")
        prompt = prompt or response  # no marker: check it all as question
    else:
        prompt, response = str(record.get("prompt", "")), str(record.get("response", ""))
    return prompt, response, record.get("metadata")


def _replace(path: Path, data: bytes, seen: os.stat_result) -> None:
    """Swap in *data*, keeping the file's time: retention counts from the last use."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.utime(tmp, ns=(seen.st_atime_ns, seen.st_mtime_ns))
        _check_unchanged(path, seen)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _check_unchanged(path: Path, seen: os.stat_result) -> None:
    now = path.stat()
    if (now.st_mtime_ns, now.st_size) != (seen.st_mtime_ns, seen.st_size):
        raise RuntimeError("changed while it was read; stop the backend and run again")


class HealthPurge:
    """One pass over the memory folders. Writes nothing unless *apply*."""

    def __init__(self, apply: bool):
        self.apply = apply
        self.found: Counter[tuple[str, str]] = Counter()  # (store, matching part) -> copies
        self.kept: Counter[str] = Counter()  # store -> run copies with a health word in the answer
        self.problems: list[str] = []  # what could not be checked or changed

    def tenant(self, root: Path) -> None:
        # Only what Neuro writes: an agent's own data_dir may hold other files.
        files = [p for name in ("sessions", "cache") for p in (root / name).rglob("*")]
        for path in sorted(p for p in files if p.is_file() and not p.is_symlink()):
            handler = self._handler(path)
            if handler is None:
                self.problems.append(f"{path}: unknown file, not checked")
                continue
            try:
                handler(path)
            except (OSError, EOFError, ValueError, RuntimeError, zlib.error) as exc:
                self.problems.append(f"{path}: {type(exc).__name__}: {exc}")

    def _handler(self, path: Path) -> Callable[[Path], None] | None:
        folder, name = path.parent.name, path.name
        if name.endswith(".lock"):
            return lambda _: None
        if folder in ("hot", "warm", "cold"):
            if name.endswith((".jsonl", ".jsonl.gz")):
                return self._session
            if name.endswith(".json"):  # a summary, handled with its archive
                return lambda _: None
        if folder == "l1" and name.endswith(".json"):
            return self._bundle
        if folder == "l2" and name in ("index.jsonl", "index.json"):
            return self._index
        return None

    def _is_health(self, store: str, record: object) -> bool:
        prompt, response, metadata = _parts(record)
        part = health_match(prompt, response, metadata)
        if part:
            self.found[store, part] += 1
        elif match_stakes(response) is StakesDomain.HEALTH:
            self.kept[store] += 1
        return part is not None

    def _keep(self, store: str, path: Path, lines: Iterable[str]) -> Iterator[str]:
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                remove = self._is_health(store, json.loads(line))
            except ValueError:
                self.problems.append(f"{path}: line {number} is unreadable, kept")
                remove = False
            if not remove:
                yield line

    def _session(self, path: Path) -> None:
        packed = path.suffix == ".gz"
        seen = path.stat()
        raw = path.read_bytes()
        before = [x for x in (gzip.decompress(raw) if packed else raw).decode().split("\n") if x]
        after = list(self._keep("sessions", path, before))
        if not self.apply or len(after) == len(before):
            return
        summary = path.with_name(path.name.removesuffix(".jsonl.gz") + ".json")
        if any('"_type": "session_start"' not in line for line in after):
            if packed and summary.exists():
                self._reset_summary(summary, sum('"_type": "exchange"' in x for x in after))
            data = "".join(line + "\n" for line in after).encode()
            _replace(path, gzip.compress(data, 6) if packed else data, seen)
        else:
            _check_unchanged(path, seen)
            if packed:
                summary.unlink(missing_ok=True)
            path.unlink()

    @staticmethod
    def _reset_summary(path: Path, exchanges: int) -> None:
        """A summary may describe the removed exchanges, so its text goes with them."""
        seen = path.stat()
        summary = json.loads(path.read_text(encoding="utf-8"))
        summary.update(exchange_count=exchanges, summary="", key_facts=[])
        _replace(path, json.dumps(summary, indent=2).encode(), seen)

    def _bundle(self, path: Path) -> None:
        record = json.loads(path.read_text(encoding="utf-8"))
        if self._is_health("recall cache (L1)", record) and self.apply:
            path.unlink()

    def _index(self, path: Path) -> None:
        # The raw records, not the loaded index: a superseded line still holds text.
        with self._index_lock(path):
            seen = path.stat()
            text = path.read_text(encoding="utf-8")
            whole = path.suffix == ".json"  # the older format: one JSON list
            before = [json.dumps(r) for r in json.loads(text)] if whole else text.split("\n")
            before = [line for line in before if line.strip()]
            after = list(self._keep("recall index (L2)", path, before))
            if self.apply and len(after) < len(before):
                data = f"[{','.join(after)}]" if whole else "".join(x + "\n" for x in after)
                _replace(path, data.encode(), seen)

    @contextlib.contextmanager
    def _index_lock(self, path: Path) -> Iterator[None]:
        if not self.apply:  # counting must not create the lock file
            yield
            return
        index = path.with_name("index.jsonl")  # the one name every writer locks
        seen = path.stat()
        with locked(index):
            yield
        # A new lock file would look like recent use and delay the tenant's expiry.
        os.utime(f"{index}.lock", ns=(seen.st_atime_ns, seen.st_mtime_ns))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="delete the entries for good")
    apply = parser.parse_args(argv).apply

    config = load_config() or NeuroConfig()
    agents = Path(config.data_dir) / "agents"
    if not agents.is_dir():
        print(f"No memory folder at {agents}. Check NEURO_DATA_DIR.")
        return 1
    roots = [p for p in agents.iterdir() if p.is_dir() and not p.is_symlink()]
    own = {Path(a.data_dir) for a in config.agents.values() if a.data_dir}
    roots += [p for p in own if p.is_dir() and p not in roots]

    purge = HealthPurge(apply)
    for root in sorted(roots):
        purge.tenant(root)

    print(f"Checked {len(roots)} memory folder(s) under {agents}")
    for (store, part), count in sorted(purge.found.items()):
        print(f"  {store}: {count} with a health word in the {part}")
    total = sum(purge.found.values())
    # One saved answer usually has a session copy, an L2 copy and, for a day, an L1 copy.
    print(f"{total} stored copies matched")
    for store, count in sorted(purge.kept.items()):
        print(f"  {store}: {count} run copies kept: a health word in the answer only")
    for problem in purge.problems:
        print(f"NOT DONE {problem}", file=sys.stderr)
    if apply:
        print("Deleted" + (", except in the files listed as NOT DONE" if purge.problems else ""))
    else:
        print("Count only, nothing changed. Back up the folder, then pass --apply to delete.")
    return 1 if purge.problems else 0


if __name__ == "__main__":
    sys.exit(main())
