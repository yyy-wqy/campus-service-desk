"""Provider-neutral boundaries for the P2 business email delivery.

Adapters validate provider responses and map them to these values. This module
does not configure providers, make requests, or grant application permissions.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Protocol


@dataclass(frozen=True)
class DeliveryKey:
    event_id: int
    recipient_id: int
    channel: str


class DeliveryStatus(Enum):
    ACCEPTED = "accepted"
    DELIVERED = "delivered"
    RETRYABLE_FAILURE = "retryable_failure"
    PERMANENT_FAILURE = "permanent_failure"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DeliveryRequest:
    key: DeliveryKey
    destination: str = field(repr=False)
    template: str
    portal_url: str = field(repr=False)


@dataclass(frozen=True)
class DeliveryResult:
    key: DeliveryKey
    status: DeliveryStatus
    provider_reference: str | None = field(default=None, repr=False)
    retry_after: datetime | None = None

    @property
    def safe_to_retry_without_provider_deduplication(self) -> bool:
        """The adapter established the provider did not accept this attempt."""
        return self.status is DeliveryStatus.RETRYABLE_FAILURE

    def matches_receipt(self, receipt: "DeliveryResult") -> bool:
        """Check correlation after the adapter validates receipt authenticity."""
        return (
            self.key == receipt.key
            and bool(self.provider_reference and self.provider_reference.strip())
            and self.provider_reference == receipt.provider_reference
        )

    def reconcile_lookup(self, lookup: "VerifiedDeliveryLookup | None") -> "DeliveryResult":
        if lookup is None or self.status not in {DeliveryStatus.UNKNOWN, DeliveryStatus.ACCEPTED}:
            return self

        outcome = lookup.outcome
        if outcome.key != self.key or not (outcome.provider_reference or "").strip():
            return self

        must_match_reference = bool((self.provider_reference or "").strip())
        if must_match_reference and not self.matches_receipt(outcome):
            return self

        if outcome.status in {
            DeliveryStatus.ACCEPTED, DeliveryStatus.DELIVERED, DeliveryStatus.PERMANENT_FAILURE,
        }:
            return outcome
        return self


@dataclass(frozen=True)
class VerifiedDeliveryLookup:
    """Unambiguous outcome from the original provider account and logical key."""

    outcome: DeliveryResult


class NotificationProvider(Protocol):
    def send(self, request: DeliveryRequest) -> DeliveryResult:
        """Use the same logical key on replay and distinguish acceptance from delivery."""
        ...

    def lookup(self, delivery: DeliveryResult) -> VerifiedDeliveryLookup | None:
        """Verify the provider account and the original opaque idempotency key.

        Return None for unsupported lookup, unverifiable results, or an ambiguous match.
        Derive the outcome key from the validated match, never from a callback alone.
        """
        ...
