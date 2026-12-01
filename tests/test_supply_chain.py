"""Image build and supply chain (audit 8 Phase 7b).

Static checks on what the images install and what they are built from. The
image-smoke job in test.yml builds and runs them.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _tracked(pattern: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    return [f for f in out if re.search(pattern, f) and not f.startswith(".claude/")]


_IMAGE_FILES = r"(^|/)Dockerfile[^/]*$|(^|/)docker-compose[^/]*\.ya?ml$"


def _image_refs() -> list[tuple[str, str]]:
    refs = []
    for rel in _tracked(_IMAGE_FILES):
        text = _read(rel)
        stages = set(re.findall(r"(?im)^\s*FROM\s.*\sAS\s+(\S+)", text))
        for ref in re.findall(r"(?m)^\s*FROM\s+(?:--\S+\s+)*(\S+)", text):
            if ref not in stages and ref != "scratch":
                refs.append((rel, ref))
        refs += [(rel, r) for r in re.findall(r"(?m)^\s*image:\s*[\"']?([^\"'\s]+)", text)]
    return refs


def test_image_files_are_found():
    files = {rel for rel, _ in _image_refs()}
    assert {"Dockerfile", "ui-next/Dockerfile", "docker-compose.yml"} <= files


@pytest.mark.parametrize("rel,ref", _image_refs())
def test_every_base_image_carries_a_digest(rel, ref):
    # WS10-8: a tag alone can be moved upstream. scripts/pin_base_images.sh adds
    # the digests; Dependabot's docker and docker-compose ecosystems move them.
    assert re.search(r"@sha256:[0-9a-f]{64}$", ref), f"{rel}: {ref}"


def test_backend_image_installs_the_hash_lock():
    # WS10-1: the ranges in requirements.txt resolved whatever was newest on the
    # day of the build, not what CI tested.
    dockerfile = _read("Dockerfile")
    assert "pip install --no-cache-dir --require-hashes -r requirements.lock.txt" in dockerfile
    assert "-r requirements.txt" not in dockerfile


def test_ci_test_lane_installs_the_hash_lock():
    workflow = _read(".github/workflows/test.yml")
    assert workflow.count("pip install --require-hashes -r requirements.lock.txt") == 3


def _requirement_lines(rel: str) -> dict[str, str]:
    lines = {}
    for line in _read(rel).splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            lines[re.split(r"[\[<>=!~;]", line, maxsplit=1)[0].lower()] = line
    return lines


def test_sandbox_worker_ranges_match_the_root():
    # WS10-3: the worker used to install fastapi<0.117 beside an API on 0.162.
    worker = _requirement_lines("requirements-sandbox-worker.txt")
    root = _requirement_lines("requirements.txt")
    assert worker
    for name, line in worker.items():
        assert root.get(name) == line, name
    dockerfile = _read("src/reasoner/infrastructure/execution/sandbox_worker/Dockerfile")
    assert "-r requirements-sandbox-worker.txt" in dockerfile
    assert "pip-audit --requirement requirements-sandbox-worker.txt" in _read(
        ".github/workflows/security.yml"
    )


def test_unused_uv_lock_is_gone_and_unreferenced():
    # WS10-6: requirements.lock (uv) sat beside requirements.lock.txt and was
    # installed by nothing.
    assert not (ROOT / "requirements.lock").exists()
    stale = re.compile(r"requirements\.lock(?!\.txt)\b")
    for rel in _tracked(r"^(\.github/|scripts/|Dockerfile|pyproject\.toml|DEPLOY\.md)") + [
        ".claude/skills/map-ops/SKILL.md"
    ]:
        assert not stale.search(_read(rel)), rel


@pytest.mark.parametrize("rel", [".dockerignore", "ui-next/.dockerignore"])
def test_local_databases_stay_out_of_build_contexts(rel):
    # WS8-7: a bare *.db only matches the context root.
    lines = set(_read(rel).splitlines())
    assert {"**/*.db", "**/*.db-wal", "**/*.sqlite*"} <= lines


def test_frontend_context_excludes_local_env_files():
    lines = set(_read("ui-next/.dockerignore").splitlines())
    assert {".env", ".env.*", "node_modules", ".next"} <= lines


def test_both_npm_projects_are_audited():
    security = _read(".github/workflows/security.yml")
    assert "for dir in ui-next sdk/typescript" in security
    dependabot = _read(".github/dependabot.yml")
    assert 'directory: "/sdk/typescript"' in dependabot
    assert 'package-ecosystem: "docker-compose"' in dependabot
