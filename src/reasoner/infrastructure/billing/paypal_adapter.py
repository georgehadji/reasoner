"""PayPal implementation of BillingPort for one-time and subscription payments."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx

from reasoner.core.exceptions import ConfigurationError
from reasoner.core.ports.billing_port import BillingPort
from reasoner.domain.saas import LIVE_STATUSES, Subscription, SubscriptionStatus, SubscriptionTier

logger = logging.getLogger(__name__)

_PAYPAL_BASE_URL = "https://api-m.{env}.paypal.com"

# Lifecycle event -> the status the subscription ends in. BillingService holds
# the matching table of writes; tests/test_paypal_events.py pins that the two
# have the same rows, so an event added to one cannot be missed in the other.
PAYPAL_EVENT_STATUS: dict[str, SubscriptionStatus] = {
    "BILLING.SUBSCRIPTION.ACTIVATED": SubscriptionStatus.ACTIVE,
    "BILLING.SUBSCRIPTION.RE-ACTIVATED": SubscriptionStatus.ACTIVE,
    "BILLING.SUBSCRIPTION.CANCELLED": SubscriptionStatus.CANCELLED,
    "BILLING.SUBSCRIPTION.EXPIRED": SubscriptionStatus.CANCELLED,
    "BILLING.SUBSCRIPTION.SUSPENDED": SubscriptionStatus.PAST_DUE,
    "BILLING.SUBSCRIPTION.PAYMENT.FAILED": SubscriptionStatus.PAST_DUE,
    # A successful retry after a failure; resource.billing_agreement_id is the
    # subscription id.
    "PAYMENT.SALE.COMPLETED": SubscriptionStatus.ACTIVE,
    # Money taken back; BillingService claws the credits back. resource.id is the
    # refund/reversal id, resource.amount {total, currency} what was returned.
    "PAYMENT.SALE.REFUNDED": SubscriptionStatus.PAST_DUE,
    "PAYMENT.SALE.REVERSED": SubscriptionStatus.PAST_DUE,
}

# verify-webhook-signature request field -> delivery header carrying it.
_VERIFY_HEADERS = {
    "auth_algo": "paypal-auth-algo",
    "cert_url": "paypal-cert-url",
    "transmission_id": "paypal-transmission-id",
    "transmission_sig": "paypal-transmission-sig",
    "transmission_time": "paypal-transmission-time",
}


class PayPalBillingAdapter(BillingPort):
    """PayPal REST API adapter for billing operations.

    Supports PayPal Checkout for subscriptions via PayPal Subscriptions API.
    """

    def __init__(self) -> None:
        self.client_id = os.environ.get("PAYPAL_CLIENT_ID", "")
        self.client_secret = os.environ.get("PAYPAL_CLIENT_SECRET", "")
        self.env = os.environ.get("PAYPAL_ENV", "sandbox")
        self.base_url = _PAYPAL_BASE_URL.format(env=self.env)
        self._access_token: str | None = None
        self._token_expires: datetime | None = None

    async def _get_access_token(self) -> str:
        """Fetch or refresh PayPal OAuth access token."""
        if self._access_token and self._token_expires and datetime.now(UTC) < self._token_expires:
            return self._access_token

        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            resp = await client.post(
                f"{self.base_url}/v1/oauth2/token",
                auth=(self.client_id, self.client_secret),
                data={"grant_type": "client_credentials"},
                headers={"Accept": "application/json", "Accept-Language": "en_US"},
            )
            resp.raise_for_status()
            data = resp.json()
            self._access_token = data["access_token"]
            expires_in = data.get("expires_in", 3600)
            self._token_expires = datetime.now(UTC) + timedelta(seconds=expires_in - 60)
            return self._access_token

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def create_checkout_session(
        self,
        user_id: str,
        tier: SubscriptionTier,
        success_url: str,
        cancel_url: str,
    ) -> str:
        """Create a PayPal subscription checkout URL.

        Returns the approval URL that the user should be redirected to.
        """
        plan_id = self._plan_id_for_tier(tier)
        if not plan_id:
            raise ValueError(f"No PayPal plan configured for tier {tier.value}")

        token = await self._get_access_token()
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            # Create a subscription
            resp = await client.post(
                f"{self.base_url}/v1/billing/subscriptions",
                headers=self._headers(token),
                json={
                    "plan_id": plan_id,
                    "application_context": {
                        "brand_name": "Reasoner",
                        "locale": "en-US",
                        "shipping_preference": "NO_SHIPPING",
                        "user_action": "SUBSCRIBE_NOW",
                        "payment_method": {
                            "payer_selected": "PAYPAL",
                            "payee_preferred": "IMMEDIATE_PAYMENT_REQUIRED",
                        },
                        "return_url": success_url,
                        "cancel_url": cancel_url,
                    },
                    "custom_id": user_id,
                },
            )
            resp.raise_for_status()
            data = resp.json()

        # Extract the approval URL
        for link in data.get("links", []):
            if link.get("rel") == "approve":
                return link["href"]

        raise RuntimeError("PayPal subscription created but no approval URL found")

    async def create_portal_session(self, user_id: str, return_url: str) -> str:
        """PayPal does not have a native billing portal like Stripe.

        Returns the PayPal account management URL as a fallback.
        """
        return "https://www.paypal.com/myaccount/autopay/connect/"

    async def sync_subscription(self, provider_event: dict) -> Subscription:
        """Sync a PayPal webhook event to domain Subscription.

        Handles the events in PAYPAL_EVENT_STATUS.
        """
        event_type = provider_event.get("event_type", "")
        resource = provider_event.get("resource", {})

        status = PAYPAL_EVENT_STATUS.get(event_type)
        if event_type.startswith("PAYMENT.SALE."):
            resource = {"id": await self._billing_agreement_of(resource)}
        if status is not None:
            return self._paypal_sub_to_domain(resource, status=status)

        return Subscription(
            id=uuid4(),
            user_id=uuid4(),
            tier=SubscriptionTier.FREE,
            status=SubscriptionStatus.CANCELLED,
        )

    async def _billing_agreement_of(self, resource: dict) -> str | None:
        """The subscription id a PAYMENT.SALE.* event belongs to.

        A Sale (COMPLETED) carries billing_agreement_id. A Refund (REFUNDED,
        REVERSED) carries only sale_id, so the sale is fetched for it: reading the
        field off the refund found nothing, and every refund dead-lettered with its
        credits never clawed back (defect audit D18). A failed fetch raises, so the
        event is retried rather than dropped.
        """
        if agreement := resource.get("billing_agreement_id"):
            return str(agreement)
        sale_id = resource.get("sale_id")
        if not sale_id:
            return None
        token = await self._get_access_token()
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            resp = await client.get(
                f"{self.base_url}/v1/payments/sale/{sale_id}", headers=self._headers(token)
            )
            resp.raise_for_status()
            agreement = resp.json().get("billing_agreement_id")
        return str(agreement) if agreement else None

    def _plan_id_for_tier(self, tier: SubscriptionTier) -> str:
        if tier == SubscriptionTier.FREE:
            return ""
        mapping = {
            SubscriptionTier.PRO: os.environ.get("PAYPAL_PRO_PLAN_ID", ""),
            SubscriptionTier.ENTERPRISE: os.environ.get("PAYPAL_ENTERPRISE_PLAN_ID", ""),
        }
        return mapping.get(tier, "")

    def _tier_from_plan(self, plan_id: str | None) -> SubscriptionTier:
        # Without this guard a missing plan_id matched an unset env var
        # (None == None) and mapped to PRO.
        if not plan_id:
            return SubscriptionTier.FREE
        if plan_id == os.environ.get("PAYPAL_PRO_PLAN_ID"):
            return SubscriptionTier.PRO
        if plan_id == os.environ.get("PAYPAL_ENTERPRISE_PLAN_ID"):
            return SubscriptionTier.ENTERPRISE
        return SubscriptionTier.FREE

    def _paypal_sub_to_domain(
        self,
        paypal_sub: dict,
        status: SubscriptionStatus,
    ) -> Subscription:
        custom_id = paypal_sub.get("custom_id", "")
        try:
            user_id = UUID(custom_id) if custom_id else uuid4()
        except ValueError:
            user_id = uuid4()

        plan_id = paypal_sub.get("plan_id")
        tier = self._tier_from_plan(plan_id)
        if plan_id and tier == SubscriptionTier.FREE and status in LIVE_STATUSES:
            # Same guard as stripe_adapter: syncing an unmapped paying plan to FREE
            # would cut the user's quota while PayPal keeps billing them. Raising
            # dead-letters the event and leaves the stored tier unchanged.
            logger.error(
                "Live PayPal subscription %s has unmapped plan %s; tier left unchanged",
                paypal_sub.get("id"), plan_id,
            )
            raise ConfigurationError(f"PayPal plan {plan_id} maps to no tier")

        # Parse billing info for current period end
        current_period_end = None
        billing_info = paypal_sub.get("billing_info", {})
        next_billing_time = billing_info.get("next_billing_time")
        if next_billing_time:
            try:
                current_period_end = datetime.fromisoformat(next_billing_time.replace("Z", "+00:00"))
            except Exception:
                pass

        return Subscription(
            id=uuid4(),
            user_id=user_id,
            tier=tier,
            status=status,
            stripe_subscription_id=None,
            stripe_customer_id=None,
            paypal_subscription_id=paypal_sub.get("id"),
            current_period_end=current_period_end,
        )

    async def cancel_subscription(self, paypal_subscription_id: str) -> None:
        """Cancel a PayPal subscription immediately. Already gone counts as done.

        PayPal answers 404 for an unknown subscription and 422
        SUBSCRIPTION_STATUS_INVALID for one already cancelled; both used to fail
        account deletion with 502 forever (BIL-19).
        """
        token = await self._get_access_token()
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            resp = await client.post(
                f"{self.base_url}/v1/billing/subscriptions/{paypal_subscription_id}/cancel",
                headers=self._headers(token),
                json={"reason": "User requested cancellation"},
            )
            if resp.status_code == 404 or (
                resp.status_code == 422 and "SUBSCRIPTION_STATUS_INVALID" in resp.text
            ):
                return
            resp.raise_for_status()

    async def refund_latest_charge(self, paypal_subscription_id: str) -> None:
        """Refund the subscription's latest settled payment.

        Lists the subscription's transactions and refunds the newest COMPLETED one
        as the v1 Sale it is, the object _billing_agreement_of reads.
        PayPal-Request-Id makes a retried or replayed webhook refund once, and a
        payment already refunded counts as done. With nothing settled yet this
        raises: the webhook is dead-lettered and PayPal retries it, by which time
        the first payment has settled.
        """
        token = await self._get_access_token()
        now = datetime.now(UTC)
        # Wide enough for a dead-letter replay weeks later. The duplicate is
        # cancelled at once, so its first payment is the only one in range.
        params = {
            "start_time": (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_time": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            resp = await client.get(
                f"{self.base_url}/v1/billing/subscriptions/{paypal_subscription_id}/transactions",
                headers=self._headers(token),
                params=params,
            )
            resp.raise_for_status()
            transactions = resp.json().get("transactions") or []
            settled = [t for t in transactions if t.get("status") == "COMPLETED" and t.get("id")]
            if not settled:
                if any(t.get("status") in ("REFUNDED", "PARTIALLY_REFUNDED") for t in transactions):
                    return
                raise RuntimeError(
                    f"No settled PayPal payment to refund yet for {paypal_subscription_id}"
                )
            sale_id = max(settled, key=lambda t: t.get("time") or "")["id"]
            refund = await client.post(
                f"{self.base_url}/v1/payments/sale/{sale_id}/refund",
                headers={
                    **self._headers(token),
                    "PayPal-Request-Id": f"duplicate-subscription-refund:{paypal_subscription_id}",
                },
                json={},
            )
            refund.raise_for_status()
        logger.info(
            "Refunded sale %s of duplicate PayPal subscription %s",
            sale_id, paypal_subscription_id,
        )

    async def verify_webhook_signature(self, headers: dict, body: str) -> bool:
        """Verify a webhook delivery with PayPal's verify-webhook-signature API.

        True only when PayPal answers ``SUCCESS``. A missing webhook id or
        transmission header is False without a network call. Network and HTTP
        errors raise, so the caller can ask PayPal to retry instead of
        dropping a genuine event.

        This replaced a check that accepted any non-empty
        ``paypal-transmission-sig`` header, which let anyone forge
        subscription events (docs/plans/audit-remediation-2026-10-20.md SEC-1).
        """
        webhook_id = os.environ.get("PAYPAL_WEBHOOK_ID", "")
        values = {field: headers.get(header, "") for field, header in _VERIFY_HEADERS.items()}
        if not webhook_id or not all(values.values()):
            return False

        token = await self._get_access_token()
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            resp = await client.post(
                f"{self.base_url}/v1/notifications/verify-webhook-signature",
                headers=self._headers(token),
                json={**values, "webhook_id": webhook_id, "webhook_event": json.loads(body)},
            )
            resp.raise_for_status()
        return resp.json().get("verification_status") == "SUCCESS"
