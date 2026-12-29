"""Outcomes shared by account verification and password recovery email."""

from enum import Enum


class DeliveryStatus(Enum):
    ACCEPTED = "accepted"
    DELIVERED = "delivered"
    RETRYABLE_FAILURE = "retryable_failure"
    PERMANENT_FAILURE = "permanent_failure"
    UNKNOWN = "unknown"
