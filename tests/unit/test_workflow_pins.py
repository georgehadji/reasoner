"""Workflow supply-chain hygiene (audit 8 WS8-14): SHA-pinned actions, explicit permissions."""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parents[2] / ".github" / "workflows").glob("*.yml"))
PINNED = re.compile(r"^\s*-?\s*uses:\s*\S+@[0-9a-f]{40} # v\S+\s*$")
USES = re.compile(r"^\s*-?\s*uses:\s*(?!\./)\S+")


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_actions_are_sha_pinned(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    bad = [ln for ln in lines if USES.match(ln) and not PINNED.match(ln)]
    assert not bad, f"unpinned actions in {path.name}: {bad}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_declares_permissions(path):
    assert "permissions" in yaml.safe_load(path.read_text(encoding="utf-8"))


def test_workflows_found():
    assert WORKFLOWS
