"""Provider-neutral boundaries for the P2 external integration tasks.

Adapters validate provider responses and map them to these values. This module
does not configure providers, make requests, or grant application permissions.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Protocol


class VerificationStatus(Enum):
    VERIFIED = "verified"
    MISMATCH = "mismatch"
    NOT_FOUND = "not_found"
    TEMPORARY_FAILURE = "temporary_failure"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class MaterialVersion:
    material_id: int
    version: int


@dataclass(frozen=True)
class CertificateQuery:
    material: MaterialVersion
    certificate_number: str = field(repr=False)
    holder: str = field(repr=False)
    category: str
    issuer: str
    issued_on: date
    expires_on: date | None
    permanent: bool


@dataclass(frozen=True)
class CertificateResult:
    material: MaterialVersion
    status: VerificationStatus
    source: str
    reference: str | None = field(repr=False)
    checked_at: datetime

    def is_verified_for(self, current_material: MaterialVersion) -> bool:
        return (
            self.material == current_material
            and self.status is VerificationStatus.VERIFIED
            and bool(self.source.strip() and self.reference and self.reference.strip())
        )


class CertificateProvider(Protocol):
    def verify(self, query: CertificateQuery) -> CertificateResult:
        """Return the normalized outcome without making an approval decision."""
        ...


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

        must_match_reference = self.status is DeliveryStatus.ACCEPTED or self.provider_reference is not None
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


@dataclass(frozen=True)
class IdentityCallback:
    response: str = field(repr=False)
    browser_session: str = field(repr=False)


@dataclass(frozen=True)
class VerifiedIdentity:
    issuer: str
    subject: str = field(repr=False)

    def binding_key(self, expected_issuer: str) -> tuple[str, str]:
        if not expected_issuer.strip() or self.issuer != expected_issuer or not self.subject.strip():
            raise ValueError("Identity issuer or subject is invalid")
        return self.issuer, self.subject


class IdentityProvider(Protocol):
    def verify_callback(self, callback: IdentityCallback) -> VerifiedIdentity | None:
        """Validate the protocol and reject expired, unbound or replayed callbacks."""
        ...