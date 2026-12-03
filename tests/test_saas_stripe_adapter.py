"""Unit tests for StripeBillingAdapter with mocked stripe module."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import stripe

from reasoner.domain.saas import SubscriptionStatus, SubscriptionTier
from reasoner.infrastructure.billing.stripe_adapter import StripeBillingAdapter


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_PRO_PRICE_ID", "price_pro_123")
    monkeypatch.setenv("STRIPE_ENTERPRISE_PRICE_ID", "price_ent_123")
    return StripeBillingAdapter()


@pytest.mark.asyncio
async def test_create_checkout_session(adapter):
    mock_session = MagicMock()
    mock_session.url = "https://checkout.stripe.com/test"

    with patch("stripe.checkout.Session.create", return_value=mock_session) as mock_create:
        url = await adapter.create_checkout_session(
            user_id="user-1",
            tier=SubscriptionTier.PRO,
            success_url="http://localhost/success",
            cancel_url="http://localhost/cancel",
        )
        assert url == "https://checkout.stripe.com/test"
        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        assert kwargs["client_reference_id"] == "user-1"
        assert kwargs["mode"] == "subscription"
        assert kwargs["allow_promotion_codes"] is True


@pytest.mark.asyncio
async def test_create_portal_session(adapter):
    """The portal opens on the customer id stored with the subscription; it no
    longer pages through every Stripe customer for metadata (BIL-13)."""
    from uuid import uuid4

    from reasoner.domain.saas import Subscription, SubscriptionStatus, SubscriptionTier

    stored = Subscription(
        id=uuid4(), user_id=uuid4(), tier=SubscriptionTier.PRO,
        status=SubscriptionStatus.ACTIVE, stripe_customer_id="cus_123",
    )
    repo = MagicMock()
    repo.get_subscription_by_user = AsyncMock(return_value=stored)
    mock_portal = MagicMock()
    mock_portal.url = "https://billing.stripe.com/test"

    repo_path = "reasoner.infrastructure.billing.stripe_adapter._subscription_repo"
    with patch(repo_path, return_value=repo), \
         patch("stripe.Customer.list") as mock_list, \
         patch("stripe.billing_portal.Session.create", return_value=mock_portal) as mock_create:
        url = await adapter.create_portal_session("user-1", "http://localhost/dashboard")
        assert url == "https://billing.stripe.com/test"
        mock_list.assert_not_called()
        mock_create.assert_called_once_with(customer="cus_123", return_url="http://localhost/dashboard")


@pytest.mark.asyncio
async def test_sync_subscription_checkout_completed(adapter):
    # Pass a plain dict to avoid MagicMock dict-conversion quirks
    mock_sub = {
        "id": "sub_123",
        "status": "active",
        "customer": "cus_123",
        "items": {"data": [{"price": {"id": "price_pro_123"}}]},
        "current_period_end": 1893456000,
    }

    event = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "client_reference_id": "12345678-1234-5678-1234-567812345678",
                "subscription": "sub_123",
            }
        },
    }

    with patch("stripe.Subscription.retrieve", return_value=mock_sub), \
         patch.object(adapter, "_tier_from_price", return_value=SubscriptionTier.PRO):
        sub = await adapter.sync_subscription(event)
        assert sub.tier == SubscriptionTier.PRO
        assert sub.status == SubscriptionStatus.ACTIVE
        assert str(sub.user_id) == "12345678-1234-5678-1234-567812345678"
        assert sub.stripe_subscription_id == "sub_123"
        assert sub.current_period_end is not None


@pytest.mark.asyncio
async def test_sync_subscription_deleted(adapter):
    mock_customer = stripe.Customer.construct_from(
        {"id": "cus_123", "metadata": {"reasoner_user_id": "12345678-1234-5678-1234-567812345678"}},
        "sk_test_123",
    )

    event = {
        "type": "customer.subscription.deleted",
        "data": {
            "object": {
                "id": "sub_123",
                "customer": "cus_123",
                "status": "canceled",
            }
        },
    }

    with patch("stripe.Customer.retrieve", return_value=mock_customer):
        sub = await adapter.sync_subscription(event)
        assert sub.tier == SubscriptionTier.FREE
        assert sub.status == SubscriptionStatus.CANCELLED
        assert sub.stripe_subscription_id == "sub_123"


@pytest.mark.asyncio
async def test_tier_from_price_unknown(adapter):
    assert adapter._tier_from_price("price_unknown") == SubscriptionTier.FREE


def test_timestamp_to_datetime(adapter):
    ts = 1893456000
    dt = adapter._timestamp_to_datetime(ts)
    assert dt is not None
    assert dt.tzinfo is not None


def test_timestamp_to_datetime_none(adapter):
    assert adapter._timestamp_to_datetime(None) is None
