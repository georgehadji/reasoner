"""
Pipeline Ownership Port — who is allowed to read/stop/resume a pipeline run.

Replaces the JSON-file store (domain/pipeline_owner.py), whose lookup
swallowed every read error (missing file, corrupt JSON) into `None`, and
whose every caller treated `None` as authorization to proceed. That made
"no ownership record" and "explicitly unowned" and "the store is broken"
indistinguishable — a fail-open authorization bug.

This port distinguishes all three: `get_owner` returns `None` only when no
record exists for the pipeline at all (callers should fail closed on that),
an `OwnershipRecord` with `user_id=None` for an explicitly anonymous/unowned
run (callers should allow), or a record with a `user_id` to check for a
match. A genuine storage error must propagate as an exception rather than
collapse to `None` — callers fail closed on errors too.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class OwnershipRecord:
    """An ownership record for one pipeline run.

    `user_id=None` means the run was explicitly created without an owner
    (e.g. an anonymous/unauthenticated request) — distinct from no record
    existing at all, which `PipelineOwnershipPort.get_owner` signals by
    returning `None` rather than a record.
    """

    user_id: str | None
    run_id: str


class OwnershipConflictError(Exception):
    """*pipeline_id* already belongs to someone else; ownership never moves.

    A caller-chosen ``client_run_id`` is the pipeline id, so two tenants can
    pick the same one. The old upsert let the second take the first one's
    pipeline (docs/plans/audit-remediation-2-2026-10-20.md SEC-7). The API
    maps this to 409.
    """

    def __init__(self, pipeline_id: str) -> None:
        self.pipeline_id = pipeline_id
        super().__init__(f"Pipeline {pipeline_id} belongs to another owner")


class PipelineOwnershipPort(Protocol):
    """Port for persisting and querying pipeline ownership."""

    async def get_owner(self, pipeline_id: str) -> OwnershipRecord | None:
        """Return the ownership record for *pipeline_id*.

        Returns None if no record exists for this pipeline at all (unknown
        pipeline — callers should fail closed, not treat this as allowed).
        Raises on a genuine storage/lookup failure; callers must not
        interpret an exception as "unowned".
        """
        ...

    async def set_owner(
        self, pipeline_id: str, user_id: str | None, run_id: str, *, exclusive: bool = False
    ) -> None:
        """Record *user_id* as the owner of *pipeline_id* if it has none yet.

        First writer wins: calling again with the same owner is a no-op, and a
        different owner (``None`` included) raises OwnershipConflictError and
        leaves the record unchanged.

        ``exclusive`` also raises when the record already existed. Every
        anonymous owner is ``None``, so the owner comparison cannot tell two
        anonymous callers apart; admission passes it for them (SEC-7).
        """
        ...

    async def list_pipeline_ids_for_user(self, user_id: str) -> list[str]:
        """Return every pipeline_id owned by *user_id* (for GDPR erasure)."""
        ...


def is_authorized(record: OwnershipRecord | None, user_id: str | None) -> bool:
    """Fail-closed authorization decision from an ownership lookup.

    - No record at all -> deny. An unknown pipeline is not "unowned"; it
      might belong to someone, or the ID might be guessed/enumerated. Denying
      is the safe default a caller can only override via a deliberate
      backfill (see PipelineOwnershipRepository.backfill_from_json), not by
      this function inventing an allow.
    - Record with user_id=None -> allow anonymous callers only. The run was
      created without an owner, so the anonymous client that started it can
      still watch it; a signed-in user holding a leaked id cannot read,
      resume or delete it.
    - Otherwise -> allow only for the matching owner.

    This function is pure and cannot see lookup failures — callers must
    catch exceptions from the port themselves and treat them as deny, not
    call this with a None standing in for "the store errored".
    """
    if record is None:
        return False
    if record.user_id is None:
        return user_id is None
    return record.user_id == user_id
