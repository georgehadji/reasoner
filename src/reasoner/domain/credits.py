"""
Credits Domain — prepaid usage currency for metered pipeline runs.

Pure domain: no HTTP, no database, no third-party APIs. Everything here is
deterministic and unit-testable without infrastructure.

Model
-----
A *credit* is the smallest billable unit the product exposes. One credit is
worth ``1 / CREDITS_PER_USD`` of underlying model spend, so credit amounts are
integers and can never accumulate floating-point drift across a ledger.

The ledger is append-only. Balance is a materialised projection of the ledger,
and every entry records ``balance_after`` so a balance can be audited without
replaying the whole history.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from uuid import UUID, uuid4

from reasoner.domain.saas import SubscriptionTier

# 1 credit = $0.001 USD of model spend. A budget run (~$0.02) costs ~20 credits,
# a premium run (~$0.20) costs ~200 credits.
CREDITS_PER_USD = 1000

# Monthly allowance granted per tier at the start of each billing period.
TIER_MONTHLY_CREDITS: dict[SubscriptionTier, int] = {
    SubscriptionTier.FREE: 500,
    SubscriptionTier.PRO: 25_000,
    SubscriptionTier.ENTERPRISE: 250_000,
}

# Synchronous charges must leave the balance at or above this floor. Post-run
# settlement is exempt (it charges work already performed and may push the
# balance negative); the next pre-flight check then blocks further runs.
MAX_OVERDRAFT_CREDITS = 0


class CreditReason(str, Enum):
    """Why a ledger entry exists. Persisted — do not renumber or rename."""

    SIGNUP_BONUS = "signup_bonus"
    MONTHLY_GRANT = "monthly_grant"
    PURCHASE = "purchase"
    ADMIN_ADJUSTMENT = "admin_adjustment"
    REFUND = "refund"
    PIPELINE_RUN = "pipeline_run"
    IMAGE_GENERATION = "image_generation"
    WEB_SEARCH = "web_search"


#: Reasons that add credits. Everything else removes them.
_CREDIT_REASONS = frozenset(
    {
        CreditReason.SIGNUP_BONUS,
        CreditReason.MONTHLY_GRANT,
        CreditReason.PURCHASE,
        CreditReason.ADMIN_ADJUSTMENT,
        CreditReason.REFUND,
    }
)


def is_grant_reason(reason: CreditReason) -> bool:
    """True when ``reason`` describes credits flowing into an account."""
    return reason in _CREDIT_REASONS


@dataclass(frozen=True, slots=True)
class CreditBalance:
    """A user's current credit position."""

    user_id: UUID
    balance: int = 0
    lifetime_granted: int = 0
    lifetime_spent: int = 0
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def is_exhausted(self) -> bool:
        return self.balance <= 0

    def to_dict(self) -> dict:
        return {
            "user_id": str(self.user_id),
            "balance": self.balance,
            "balance_usd": round(credits_to_usd(self.balance), 6),
            "lifetime_granted": self.lifetime_granted,
            "lifetime_spent": self.lifetime_spent,
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class LedgerWrite:
    """One movement to apply inside a batch (``CreditRepository.record_batch``).

    Same meaning as the arguments of ``record``: ``reference_id`` is the
    idempotency key, so a replayed write returns its original entry.
    """

    delta: int
    reason: CreditReason
    reference_id: str | None = None
    description: str | None = None
    allow_overdraft: bool = False
    # Skip this write unless an entry with this reference already exists for the
    # user. A release of a reservation that never landed would otherwise mint
    # credits (SM-M3).
    requires_reference: str | None = None


@dataclass(frozen=True, slots=True)
class CreditLedgerEntry:
    """One append-only movement of credits."""

    id: UUID
    user_id: UUID
    delta: int                       # positive = granted, negative = spent
    balance_after: int
    reason: CreditReason
    reference_id: str | None = None   # idempotency key, unique per user
    description: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "delta": self.delta,
            "balance_after": self.balance_after,
            "reason": self.reason.value,
            "reference_id": self.reference_id,
            "description": self.description,
            "created_at": self.created_at.isoformat(),
        }


class InsufficientCreditsError(Exception):
    """Raised when a charge would take the balance below the overdraft floor."""

    def __init__(self, required: int, available: int):
        self.required = required
        self.available = available
        super().__init__(
            f"Insufficient credits: {required} required, {available} available."
        )


def usd_to_credits(cost_usd: float) -> int:
    """Convert model spend in USD to whole credits, always rounding up.

    Rounding up means a run that costs anything at all costs at least one
    credit, so a caller can never execute unbounded free work by staying under
    a fractional threshold.
    """
    if cost_usd <= 0:
        return 0
    # round() first: float noise (2.007 * 1000 = 2007.0000000000002) must not add a credit.
    return math.ceil(round(cost_usd * CREDITS_PER_USD, 6))


def credits_to_usd(credits: int) -> float:
    """Convert credits back to their USD face value."""
    return credits / CREDITS_PER_USD


def monthly_allowance(tier: SubscriptionTier) -> int:
    """Credits granted per billing period for ``tier``."""
    return TIER_MONTHLY_CREDITS.get(tier, TIER_MONTHLY_CREDITS[SubscriptionTier.FREE])


#: First billing period granted as per-tier increments (``allowance_steps``).
#: Earlier periods were granted once, at the full tier amount, under the bare
#: period key. Switching keys mid-period would double-grant paid users.
TIERED_ALLOWANCE_FROM = "2026-11"

_TIER_ORDER = (SubscriptionTier.FREE, SubscriptionTier.PRO, SubscriptionTier.ENTERPRISE)


def allowance_steps(tier: SubscriptionTier) -> list[tuple[SubscriptionTier, int]]:
    """Per-tier increments that sum to *tier*'s allowance. Each is granted once per period.

    The grant was keyed by period only, so the first grant of the month, often
    at FREE before an upgrade, was the only one. A user who paid for PRO
    mid-month got nothing until the next month. With one key per increment,
    an upgrade grants exactly the difference and a downgrade grants nothing
    (docs/plans/audit-remediation-2026-10-20.md BIL-6).
    """
    steps: list[tuple[SubscriptionTier, int]] = []
    granted = 0
    for step in _TIER_ORDER:
        amount = monthly_allowance(step)
        steps.append((step, max(0, amount - granted)))
        granted = max(granted, amount)
        if step == tier:
            break
    return steps


def run_reference(client_run_id: str | None, kind: str = "run") -> str:
    """Ledger reference for one run. It is never reused, whatever the caller sends.

    The ledger treats a repeated reference as a replay and moves no credits.
    ``client_run_id`` is chosen by the caller and only deduplicated for an
    hour, so using it directly let a client resend an old id later and run
    for free (docs/plans/audit-remediation-2026-10-20.md BIL-1). The id stays
    as the prefix, so support can find a run by the id the client knows.
    """
    return f"{client_run_id or kind}:{uuid4().hex}"


HOLD_SUFFIXES = (":reserve", ":release")
#: Gives back a charge that was counted as spent: a flat charge has no separate
#: hold (its reservation *is* the charge), so its refund must un-spend it.
REFUND_SUFFIX = ":refund"


def lifetime_deltas(delta: int, reference_id: str | None) -> tuple[int, int]:
    """``(granted, spent)`` a write adds to the lifetime counters.

    A reservation and its release are a hold, not a grant or a spend: counting
    them inflated both counters by the reserved amount on every run (audit 8
    WS3-14). The run's own charge at ``<ref>`` is what counts as spent.
    """
    if reference_id is not None and reference_id.endswith(HOLD_SUFFIXES):
        return 0, 0
    if reference_id is not None and reference_id.endswith(REFUND_SUFFIX):
        return 0, -max(delta, 0)
    return max(delta, 0), max(-delta, 0)


def can_afford(balance: int, cost: int) -> bool:
    """Whether ``cost`` can be charged against ``balance`` within the overdraft floor."""
    return balance - cost >= -MAX_OVERDRAFT_CREDITS
