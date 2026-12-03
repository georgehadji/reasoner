"""A refunded flat charge must not stay in ``lifetime_spent``.

A flat charge's hold is the charge itself (bare ``<kind>:<uuid>``), so it is
counted as spent when taken. Its refund used to go under ``:release``, which
``lifetime_deltas`` zeroes, leaving the refunded credits counted as spent.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from reasoner.api import dependencies as deps
from reasoner.api.run_admission import FlatCharge, close_flat_charge
from reasoner.application.services.credit_service import CreditService
from reasoner.domain.credits import CreditReason, lifetime_deltas
from reasoner.infrastructure.persistence.credit_repo_memory import InMemoryCreditRepository


def test_refund_suffix_unspends():
    assert lifetime_deltas(7, "image:abc:refund") == (0, -7)
    assert lifetime_deltas(7, "run:abc:release") == (0, 0)
    assert lifetime_deltas(-7, "image:abc") == (0, 7)


@pytest.mark.asyncio
async def test_unserved_flat_charge_leaves_lifetime_spent_unchanged(monkeypatch):
    repo = InMemoryCreditRepository()
    svc = CreditService(repo)
    monkeypatch.setattr(deps, "_get_credit_service", lambda: svc)
    uid = str(uuid4())
    await repo.record(uid, 100, CreditReason.PURCHASE, "seed", allow_overdraft=True)
    ref = f"image:{uuid4()}"
    await svc.charge(uid, 12, reference_id=ref, description="flat charge")

    await close_flat_charge(FlatCharge(uid, ref, 12, 0.12), served=False)

    bal = await repo.get_balance(uid)
    assert bal.balance == 100
    assert bal.lifetime_spent == 0
    assert bal.lifetime_granted == 100
