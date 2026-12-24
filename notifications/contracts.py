"""Provider-neutral delivery identities, states, and results for P2 email.

Adapters (#66) validate provider responses and map them to these values. This
module does not configure providers, make requests, or grant permissions.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Protocol


@dataclass(frozen=True)
class DeliveryKey:
    """One logical delivery: original event, original recipient, and channel."""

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
    failure_code: str = field(default="", repr=False)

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
        """Apply one authoritative provider-account lookup without guessing.

        A trusted lookup may move an unknown attempt to a temporary rejection
        and retain its suggested retry time. Accepted and delivered attempts
        never regress to retryable, and terminal states never change here.
        """
        if lookup is None or self.status not in {
            DeliveryStatus.UNKNOWN, DeliveryStatus.ACCEPTED,
        }:
            return self

        outcome = lookup.outcome
        if outcome.key != self.key or outcome.status is DeliveryStatus.UNKNOWN:
            return self

        current_reference = (self.provider_reference or "").strip()
        outcome_reference = (outcome.provider_reference or "").strip()
        if current_reference and outcome_reference != current_reference:
            return self

        if outcome.status is DeliveryStatus.RETRYABLE_FAILURE:
            # Only an unknown first result may become retryable. An accepted
            # record is already evidence that the provider accepted at least
            # one attempt and must not be downgraded by a later/stale lookup.
            if self.status is not DeliveryStatus.UNKNOWN:
                return self
            if current_reference and not outcome_reference:
                return self
            return outcome

        if outcome.status in {DeliveryStatus.ACCEPTED, DeliveryStatus.DELIVERED, DeliveryStatus.PERMANENT_FAILURE}:
            if not outcome_reference:
                return self
            if self.status is DeliveryStatus.ACCEPTED and outcome.status is DeliveryStatus.ACCEPTED:
                # Keep the original acceptance unless the lookup supplied the
                # missing provider reference.
                return outcome if not current_reference else self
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


# Adapters that explicitly guarantee provider-side idempotency for the same
# logical key may expose ``idempotent_retry_supported = True``. Unknown results
# are only scheduled for such an explicit guarantee; otherwise they wait for a
# receipt or manual review.
