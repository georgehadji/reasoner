"""NotificationSubscriber: which events mail the admin (audit 8 WS7-10)."""

from __future__ import annotations

import pytest

from reasoner.application.services.notification_subscriber import NotificationSubscriber
from reasoner.core.events.domain_events import DomainEvent, PipelineEventType, SaaSEventType
from reasoner.core.settings import settings


class _Mailer:
    def __init__(self, fail: bool = False):
        self.sent = []
        self.fail = fail

    async def send(self, message):
        if self.fail:
            raise ConnectionError("smtp down")
        self.sent.append(message)


def _event(event_type, **metadata):
    return DomainEvent(
        event_id="e1",
        event_type=event_type,
        timestamp=1.0,
        aggregate_id="user-7",
        version=0,
        metadata=metadata,
    )


@pytest.fixture(autouse=True)
def admin_email(monkeypatch):
    monkeypatch.setattr(settings, "NOTIFICATION_EMAIL", "ops@example.com")


@pytest.mark.parametrize(
    "event_type,metadata,subject",
    [
        (
            SaaSEventType.WEBHOOK_PROCESSING_FAILED,
            {"provider": "stripe", "error": "bad sig"},
            "[Reasoner] Webhook Failure — stripe",
        ),
        (
            SaaSEventType.SPEND_CAP_EXCEEDED,
            {"cap_amount": 2, "total_cost": 2.5, "cap_type": "per_run"},
            "[Reasoner] Spend Cap Exceeded (per_run)",
        ),
        (SaaSEventType.PAYMENT_FAILED, {}, "[Reasoner] Payment Failed"),
        (SaaSEventType.SUBSCRIPTION_CANCELLED, {}, "[Reasoner] Subscription Cancelled"),
    ],
)
async def test_critical_events_mail_the_admin(event_type, metadata, subject):
    mailer = _Mailer()
    await NotificationSubscriber(mailer).handle_critical_event(_event(event_type, **metadata))
    [message] = mailer.sent
    assert (message.to, message.subject) == ("ops@example.com", subject)


async def test_spend_cap_mail_carries_the_amounts():
    mailer = _Mailer()
    event = _event(SaaSEventType.SPEND_CAP_EXCEEDED, cap_amount=2, total_cost=2.5)
    await NotificationSubscriber(mailer).handle_critical_event(event)
    assert "$2.50" in mailer.sent[0].text_body
    assert "$2.00" in mailer.sent[0].text_body


@pytest.mark.parametrize(
    "event_type", [SaaSEventType.PAYMENT_SUCCEEDED, PipelineEventType.PIPELINE_FAILED]
)
async def test_informational_events_send_nothing(event_type):
    mailer = _Mailer()
    await NotificationSubscriber(mailer).handle_critical_event(_event(event_type))
    assert mailer.sent == []


async def test_no_admin_address_sends_nothing(monkeypatch):
    monkeypatch.setattr(settings, "NOTIFICATION_EMAIL", "")
    mailer = _Mailer()
    await NotificationSubscriber(mailer).handle_critical_event(
        _event(SaaSEventType.PAYMENT_FAILED)
    )
    assert mailer.sent == []


async def test_a_mail_failure_does_not_escape_into_the_bus():
    await NotificationSubscriber(_Mailer(fail=True)).handle_critical_event(
        _event(SaaSEventType.PAYMENT_FAILED)
    )


async def test_without_an_adapter_events_are_dropped():
    await NotificationSubscriber(None).handle_critical_event(_event(SaaSEventType.PAYMENT_FAILED))
