"""The PipelineOwnershipPort contract, run against any repository that implements it.

Shared by the SQLite repository's unit test and the Postgres repository's live test
(audit 8 WS6-4), so the two adapters cannot drift apart.
"""

from __future__ import annotations

from reasoner.core.ports.pipeline_ownership_port import (
    OwnershipConflictError,
    OwnershipRecord,
)


async def exercise_ownership_contract(repo) -> None:
    # No row at all is None, which is not the same as an explicitly anonymous run.
    assert await repo.get_owner("missing") is None

    await repo.set_owner("p1", "user-a", "p1")
    assert await repo.get_owner("p1") == OwnershipRecord(user_id="user-a", run_id="p1")

    await repo.set_owner("anon", None, "anon")
    record = await repo.get_owner("anon")
    assert record is not None and record.user_id is None

    # First writer wins: a second tenant on the same id is refused, and nothing changes.
    try:
        await repo.set_owner("p1", "user-b", "p1")
    except OwnershipConflictError as exc:
        assert exc.pipeline_id == "p1"
    else:
        raise AssertionError("a second owner took over p1")
    assert (await repo.get_owner("p1")).user_id == "user-a"

    # The same owner claiming again is not a conflict.
    await repo.set_owner("p1", "user-a", "p1")

    # Exclusive: only the call that created the record passes. Anonymous owners are
    # all None, so this is what tells two anonymous callers apart (audit 2 A1).
    await repo.set_owner("anon-x", None, "anon-x", exclusive=True)
    try:
        await repo.set_owner("anon-x", None, "anon-x", exclusive=True)
    except OwnershipConflictError:
        pass
    else:
        raise AssertionError("a second anonymous caller claimed anon-x")
    await repo.set_owner("anon-x", None, "anon-x")  # the run's own later write
    await repo.delete_owner("anon-x")

    await repo.set_owner("p2", "user-a", "p2")
    await repo.set_owner("p3", "user-b", "p3")
    assert sorted(await repo.list_pipeline_ids_for_user("user-a")) == ["p1", "p2"]
    assert await repo.list_pipeline_ids_for_user("nobody") == []

    await repo.delete_owner("p1")
    assert await repo.get_owner("p1") is None
    assert await repo.list_pipeline_ids_for_user("user-a") == ["p2"]
    await repo.delete_owner("p1")  # deleting twice is harmless
