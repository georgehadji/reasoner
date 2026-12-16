"""Duplicate-subscription refund, non-USD claw-back skip and PayPal refund events."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from reasoner.application.services import billing_service as bs
from reasoner.application.services.billing_service import PAYPAL_HANDLERS, BillingService
from reasoner.domain.saas import (
    SubscriptionStatus,
    SubscriptionTier,
    UnresolvedBillingOwnerError,
)
from reasoner.infrastructure.billing.paypal_adapter import (
    PAYPAL_EVENT_STATUS,
    PayPalBillingAdapter,
)

pytestmark = pytest.mark.unit


class _Port:
    def __init__(self):
        self.calls = []

    async def cancel_subscription(self, sid):
        self.calls.append(("cancel", sid))

    async def refund_latest_charge(self, sid):
        self.calls.append(("refund", sid))


class _Repo:
    def __init__(self, existing=None, paypal_user=None):
        self.existing, self.paypal_user = existing, paypal_user
        self.upserts = 0

    async def get_subscription_by_user(self, uid):
        return self.existing

    async def upsert_subscription(self, sub, at):
        self.upserts += 1
        return True

    async def sync_quota_for_subscription(self, sub):
        pass

    async def get_user_by_paypal_sub_id(self, pid):
        return self.paypal_user


class _Credits:
    def __init__(self):
        self.charges = []

    async def charge_usd(self, user_id, cost_usd, reference_id, **kw):
        self.charges.append((user_id, cost_usd, reference_id))

    async def list_ledger(self, user_id, limit=50, offset=0):
        return [SimpleNamespace(reference_id=c[2]) for c in self.charges]


@pytest.fixture
def credits():
    svc = _Credits()
    bs.set_credit_service_provider(lambda: svc)
    yield svc
    bs.set_credit_service_provider(None)


def _sub(stripe_id):
    return SimpleNamespace(
        user_id=uuid4(), stripe_subscription_id=stripe_id, tier=SubscriptionTier.PRO,
        status=SubscriptionStatus.ACTIVE, paypal_subscription_id=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["checkout.session.completed", "customer.subscription.updated"])
async def test_duplicate_live_subscription_is_cancelled_and_refunded(event):
    port, live = _Port(), _sub("sub_old")
    repo = _Repo(existing=live)
    await BillingService(port)._apply_webhook(event, _sub("sub_dup"), repo, None)
    assert port.calls == [("cancel", "sub_dup"), ("refund", "sub_dup")]
    assert repo.upserts == 0


def _paypal_sub(paypal_id, user_id=None):
    return SimpleNamespace(
        user_id=user_id or uuid4(), stripe_subscription_id=None, tier=SubscriptionTier.PRO,
        status=SubscriptionStatus.ACTIVE, paypal_subscription_id=paypal_id,
    )


@pytest.mark.asyncio
async def test_paypal_activation_on_top_of_a_live_stripe_plan_is_a_duplicate():
    """PayPal activation ran no duplicate check, so a user paying through both
    providers was charged twice and merged into one row (defect audit D19)."""
    port, live = _Port(), _sub("sub_live")
    repo = _Repo(existing=live)
    incoming = _paypal_sub("I-DUP", user_id=live.user_id)
    await BillingService(port)._apply_webhook(
        "BILLING.SUBSCRIPTION.ACTIVATED", incoming, repo, None
    )
    assert port.calls == [("cancel", "I-DUP"), ("refund", "I-DUP")]
    assert repo.upserts == 0


@pytest.mark.asyncio
async def test_stripe_checkout_on_top_of_a_live_paypal_plan_is_a_duplicate():
    port, live = _Port(), _paypal_sub("I-LIVE")
    repo = _Repo(existing=live)
    await BillingService(port)._apply_webhook(
        "checkout.session.completed", _sub("sub_dup"), repo, None
    )
    assert port.calls == [("cancel", "sub_dup"), ("refund", "sub_dup")]
    assert repo.upserts == 0


@pytest.mark.asyncio
async def test_paypal_reactivation_of_the_same_plan_is_not_a_duplicate():
    port, live = _Port(), _paypal_sub("I-LIVE")
    repo = _Repo(existing=live)
    await BillingService(port)._apply_webhook(
        "BILLING.SUBSCRIPTION.RE-ACTIVATED", _paypal_sub("I-LIVE"), repo, None
    )
    assert port.calls == [] and repo.upserts == 1


@pytest.mark.asyncio
async def test_same_subscription_update_is_not_a_duplicate():
    port = _Port()
    repo = _Repo(existing=_sub("sub_old"))
    await BillingService(port)._apply_webhook(
        "customer.subscription.updated", _sub("sub_old"), repo, None
    )
    assert port.calls == [] and repo.upserts == 1


@pytest.mark.asyncio
async def test_non_usd_refund_is_not_clawed_back(credits):
    obj = {"id": "ch_1", "amount_refunded": 5000, "currency": "eur"}
    await BillingService(_Port())._apply_webhook("charge.refunded", _sub("s"), _Repo(), None, obj)
    assert credits.charges == []
    obj["currency"] = "usd"
    await BillingService(_Port())._apply_webhook("charge.refunded", _sub("s"), _Repo(), None, obj)
    assert [c[1:] for c in credits.charges] == [(50.0, "refund:ch_1:5000")]


class _StatusRepo(_Repo):
    def __init__(self, existing):
        super().__init__(existing=existing)
        self.statuses = []

    async def set_subscription_status(self, sid, status, at):
        self.statuses.append((sid, status))
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("charge_sub", "expected", "clawed"),
    [
        # Refunded duplicate: it bought no credits and the live one is left alone.
        ("sub_dup", [], []),
        ("sub_live", [("sub_live", "past_due")], [(20.0, "refund:ch_1:2000")]),  # genuine refund
        (None, [("sub_live", "past_due")], [(20.0, "refund:ch_1:2000")]),  # unknown: as before
    ],
)
async def test_full_refund_flips_only_the_subscription_it_paid_for(
    credits, charge_sub, expected, clawed
):
    repo = _StatusRepo(_sub("sub_live"))
    event = SimpleNamespace(user_id=repo.existing.user_id, stripe_subscription_id=charge_sub)
    obj = {"id": "ch_1", "amount_refunded": 2000, "currency": "usd", "refunded": True}
    await BillingService(_Port())._apply_webhook("charge.refunded", event, repo, None, obj)
    assert repo.statuses == expected
    assert [c[1:] for c in credits.charges] == clawed


@pytest.mark.asyncio
async def test_partial_refund_does_not_flip_status():
    repo = _StatusRepo(_sub("sub_live"))
    event = SimpleNamespace(user_id=repo.existing.user_id, stripe_subscription_id="sub_live")
    obj = {"id": "ch_2", "amount_refunded": 500, "currency": "usd", "refunded": False}
    await BillingService(_Port())._apply_webhook("charge.refunded", event, repo, None, obj)
    assert repo.statuses == []


def test_paypal_refund_events_are_rows_in_both_tables():
    for ev in ("PAYMENT.SALE.REFUNDED", "PAYMENT.SALE.REVERSED"):
        assert ev in PAYPAL_HANDLERS and ev in PAYPAL_EVENT_STATUS


@pytest.mark.asyncio
async def test_paypal_refund_claws_back_by_refund_id(credits):
    event = {
        "event_type": "PAYMENT.SALE.REFUNDED",
        "resource": {"id": "RF-1", "billing_agreement_id": "I-1",
                     "amount": {"total": "12.50", "currency": "USD"}},
    }
    sub = await PayPalBillingAdapter.__new__(PayPalBillingAdapter).sync_subscription(event)
    repo = _Repo(paypal_user="user-9")
    await BillingService(_Port())._apply_webhook(
        "PAYMENT.SALE.REFUNDED", sub, repo, None, event["resource"]
    )
    assert credits.charges == [("user-9", 12.5, "refund:RF-1")]


def _sale_lookup(monkeypatch, sale: dict, seen: list):
    """A PayPal adapter whose GET /v1/payments/sale/<id> answers ``sale``."""
    import httpx

    from reasoner.infrastructure.billing import paypal_adapter

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=sale)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        paypal_adapter.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    adapter = PayPalBillingAdapter.__new__(PayPalBillingAdapter)
    adapter.base_url = "https://api-m.sandbox.paypal.com"

    async def _token():
        return "t"

    adapter._get_access_token = _token
    return adapter


@pytest.mark.asyncio
async def test_paypal_refund_finds_its_subscription_through_the_sale(credits, monkeypatch):
    """PayPal's Refund resource has sale_id but no billing_agreement_id (payments v1
    schema), so reading it off the refund found no subscription and every refund
    dead-lettered (defect audit D18). The fixture above invented the field."""
    seen: list = []
    adapter = _sale_lookup(monkeypatch, {"id": "SALE-1", "billing_agreement_id": "I-1"}, seen)
    event = {
        "event_type": "PAYMENT.SALE.REFUNDED",
        "resource": {"id": "RF-3", "sale_id": "SALE-1", "parent_payment": "PAY-1",
                     "state": "completed", "amount": {"total": "12.50", "currency": "USD"}},
    }
    sub = await adapter.sync_subscription(event)
    assert sub.paypal_subscription_id == "I-1"
    assert seen == ["/v1/payments/sale/SALE-1"]

    await BillingService(_Port())._apply_webhook(
        "PAYMENT.SALE.REFUNDED", sub, _Repo(paypal_user="user-9"), None, event["resource"]
    )
    assert credits.charges == [("user-9", 12.5, "refund:RF-3")]


@pytest.mark.asyncio
async def test_a_sale_event_with_its_agreement_needs_no_lookup(monkeypatch):
    seen: list = []
    adapter = _sale_lookup(monkeypatch, {}, seen)
    event = {"event_type": "PAYMENT.SALE.COMPLETED",
             "resource": {"id": "SALE-2", "billing_agreement_id": "I-2"}}
    assert (await adapter.sync_subscription(event)).paypal_subscription_id == "I-2"
    assert seen == []


def _paypal_refunds(monkeypatch, transactions: list, sent: list):
    """A PayPal adapter whose subscription lists ``transactions``; records each request."""
    import httpx

    from reasoner.infrastructure.billing import paypal_adapter

    def handler(request):
        sent.append(request)
        if request.url.path.endswith("/transactions"):
            return httpx.Response(200, json={"transactions": transactions})
        return httpx.Response(201, json={"id": "RF-9", "state": "completed"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        paypal_adapter.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    adapter = PayPalBillingAdapter.__new__(PayPalBillingAdapter)
    adapter.base_url = "https://api-m.sandbox.paypal.com"

    async def _token():
        return "t"

    adapter._get_access_token = _token
    return adapter


@pytest.mark.asyncio
async def test_duplicate_paypal_subscription_refunds_its_latest_settled_sale(monkeypatch):
    """The duplicate was cancelled but its first payment was left for a manual refund
    in the PayPal dashboard; now the newest COMPLETED sale is refunded, once."""
    sent: list = []
    adapter = _paypal_refunds(monkeypatch, [
        {"id": "S-OLD", "status": "COMPLETED", "time": "2026-12-01T10:00:00Z"},
        {"id": "S-NEW", "status": "COMPLETED", "time": "2026-12-16T10:00:00Z"},
        {"id": "S-FAIL", "status": "DECLINED", "time": "2026-12-16T11:00:00Z"},
    ], sent)

    await adapter.refund_latest_charge("I-DUP")

    listing, refund = sent
    assert listing.url.path == "/v1/billing/subscriptions/I-DUP/transactions"
    assert {"start_time", "end_time"} <= set(listing.url.params)
    assert refund.method == "POST"
    assert refund.url.path == "/v1/payments/sale/S-NEW/refund"
    # A retried or replayed webhook sends the same key, so PayPal refunds once.
    assert refund.headers["PayPal-Request-Id"] == "duplicate-subscription-refund:I-DUP"


@pytest.mark.asyncio
async def test_an_already_refunded_duplicate_is_not_refunded_again(monkeypatch):
    sent: list = []
    adapter = _paypal_refunds(
        monkeypatch, [{"id": "S-1", "status": "REFUNDED", "time": "2026-12-16T10:00:00Z"}], sent
    )
    await adapter.refund_latest_charge("I-DUP")
    assert [r.method for r in sent] == ["GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transactions",
    [[], [{"id": "S-1", "status": "PENDING", "time": "2026-12-16T10:00:00Z"}]],
    ids=["none-yet", "pending"],
)
async def test_a_duplicate_with_no_settled_payment_is_retried(monkeypatch, transactions):
    """Activation can arrive before the first payment settles. Raising dead-letters
    the webhook and PayPal retries it, instead of the charge never being refunded."""
    sent: list = []
    adapter = _paypal_refunds(monkeypatch, transactions, sent)
    with pytest.raises(RuntimeError, match="No settled PayPal payment"):
        await adapter.refund_latest_charge("I-DUP")
    assert [r.method for r in sent] == ["GET"]


@pytest.mark.asyncio
async def test_paypal_refund_with_unknown_owner_is_unresolved(credits):
    sub = SimpleNamespace(paypal_subscription_id="I-x")
    with pytest.raises(UnresolvedBillingOwnerError):
        await bs._paypal_refund(sub, _Repo(paypal_user=None), None, {"id": "RF-2"})


class _LiveRepo(_StatusRepo):
    """Knows which subscriptions were ever live (``subscriptions.activated_at``)."""

    def __init__(self, existing=None, paypal_user=None, live=None):
        super().__init__(existing)
        self.paypal_user = paypal_user
        self.live = live or {}

    async def subscription_was_live(self, *, stripe_sub_id=None, paypal_sub_id=None):
        return self.live.get(stripe_sub_id or paypal_sub_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(("was_live", "clawed"), [
    # The automatically refunded duplicate: PayPal's CANCELLED stored a tombstone
    # under the real user; its refund must not debit their credits.
    (False, []),
    (True, [("user-9", 12.5, "refund:RF-1")]),
])
async def test_paypal_refund_claws_back_only_a_once_live_subscription(credits, was_live, clawed):
    repo = _LiveRepo(paypal_user="user-9", live={"I-1": was_live})
    sub = SimpleNamespace(paypal_subscription_id="I-1")
    obj = {"id": "RF-1", "amount": {"total": "12.50", "currency": "USD"}}
    await BillingService(_Port())._apply_webhook("PAYMENT.SALE.REFUNDED", sub, repo, None, obj)
    assert credits.charges == clawed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("charge_sub", "live", "statuses", "clawed"),
    [
        # Cancelled A, re-subscribed as B, then A's payment is refunded: the
        # credits A bought go back, and B is not downgraded.
        ("sub_old", {"sub_old": True}, [], [(20.0, "refund:ch_1:2000")]),
        # A stored duplicate that never went live bought nothing.
        ("sub_dup", {"sub_dup": False}, [], []),
        # A duplicate never stored at all: as before, nothing.
        ("sub_gone", {}, [], []),
        # The current subscription: clawed back and put past_due, as before.
        ("sub_live", {"sub_live": True}, [("sub_live", "past_due")], [(20.0, "refund:ch_1:2000")]),
    ],
)
async def test_stripe_refund_follows_the_subscription_it_paid_for(
    credits, charge_sub, live, statuses, clawed
):
    repo = _LiveRepo(_sub("sub_live"), live=live)
    event = SimpleNamespace(user_id=repo.existing.user_id, stripe_subscription_id=charge_sub)
    obj = {"id": "ch_1", "amount_refunded": 2000, "currency": "usd", "refunded": True}
    await BillingService(_Port())._apply_webhook("charge.refunded", event, repo, None, obj)
    assert repo.statuses == statuses
    assert [c[1:] for c in credits.charges] == clawed


def _ended_sub(stripe_id):
    sub = _sub(stripe_id)
    sub.status = SubscriptionStatus.CANCELLED
    return sub


@pytest.mark.asyncio
async def test_update_for_an_ended_subscription_does_not_refund_the_live_one():
    """WS3-1: subscription.updated for ended A while B is live cancels and refunds nothing."""
    port = _Port()
    repo = _Repo(existing=_sub("sub_live"))
    await BillingService(port)._apply_webhook(
        "customer.subscription.updated", _ended_sub("sub_old"), repo, None
    )
    assert port.calls == []


@pytest.mark.asyncio
async def test_second_partial_refund_on_one_charge_is_clawed_back(credits):
    """WS3-3: amount_refunded is cumulative; the second event debits only the new part."""
    sub = _sub("s")
    svc = BillingService(_Port())
    for cents in (500, 2900):
        obj = {"id": "ch_9", "amount_refunded": cents, "currency": "usd"}
        await svc._apply_webhook("charge.refunded", sub, _Repo(), None, obj)
    assert [c[1:] for c in credits.charges] == [
        (5.0, "refund:ch_9:500"),
        (24.0, "refund:ch_9:2900"),
    ]


@pytest.mark.asyncio
async def test_replayed_refund_event_moves_nothing_twice(credits):
    sub = _sub("s")
    obj = {"id": "ch_8", "amount_refunded": 500, "currency": "usd"}
    svc = BillingService(_Port())
    await svc._apply_webhook("charge.refunded", sub, _Repo(), None, obj)
    await svc._apply_webhook("charge.refunded", sub, _Repo(), None, obj)
    assert len(credits.charges) == 1


@pytest.mark.asyncio
async def test_concurrent_partial_refunds_claw_back_only_the_refund_total():
    """Two partial-refund events in flight both read no earlier claw-back and
    each debited their own cumulative figure: 15 dollars for a 10 dollar refund
    (defect audit D2). The per-user lock makes the second read the first."""
    import asyncio
    from contextlib import asynccontextmanager

    class _SlowCredits(_Credits):
        async def list_ledger(self, user_id, limit=50, offset=0):
            await asyncio.sleep(0)
            return await super().list_ledger(user_id, limit, offset)

        async def charge_usd(self, user_id, cost_usd, reference_id, **kw):
            await asyncio.sleep(0)
            await super().charge_usd(user_id, cost_usd, reference_id, **kw)

    class _LockingRepo(_Repo):
        locks: dict = {}

        @asynccontextmanager
        async def user_lock(self, uid):
            async with self.locks.setdefault(uid, asyncio.Lock()):
                yield

    credits = _SlowCredits()
    bs.set_credit_service_provider(lambda: credits)
    try:
        sub = _sub("s")
        svc = BillingService(_Port())
        repo = _LockingRepo()
        await asyncio.gather(*(
            svc._apply_webhook(
                "charge.refunded", sub, repo, None,
                {"id": "ch_c", "amount_refunded": cents, "currency": "usd"},
            )
            for cents in (500, 1000)
        ))
        assert sum(c[1] for c in credits.charges) == 10.0
    finally:
        bs.set_credit_service_provider(None)


async def test_refunded_total_is_found_past_the_first_ledger_page():
    """A first partial refund buried under 200+ newer rows still counts."""
    rows = [SimpleNamespace(reference_id=f"run:{i}") for i in range(250)]
    rows.append(SimpleNamespace(reference_id="refund:ch_p:500"))

    class _Ledger:
        async def list_ledger(self, user_id, limit=50, offset=0):
            return rows[offset : offset + limit]

    bs.set_credit_service_provider(lambda: _Ledger())
    try:
        assert await bs._refunded_cents_so_far("u", "ch_p", 2900) == 500
    finally:
        bs.set_credit_service_provider(None)
