"""Offline contract examples using only process-local, synthetic providers."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import TestCase
from unittest.mock import create_autospec

from .contracts import (
    DeliveryKey,
    DeliveryRequest,
    DeliveryResult,
    DeliveryStatus,
    NotificationProvider,
    VerifiedDeliveryLookup,
)


class NotificationContractTests(TestCase):
    def setUp(self):
        self.key = DeliveryKey(event_id=42, recipient_id=8, channel="email")
        self.request = DeliveryRequest(
            self.key, "recipient@example.invalid", "generic_update", "/notifications/",
        )
        self.provider = create_autospec(NotificationProvider, instance=True)

    def test_lost_response_remains_unknown_until_correlated_evidence(self):
        self.provider.send.return_value = DeliveryResult(self.key, DeliveryStatus.UNKNOWN)
        uncertain = self.provider.send(self.request)
        self.provider.lookup.return_value = None

        self.assertIs(uncertain.reconcile_lookup(self.provider.lookup(uncertain)), uncertain)
        self.assertFalse(uncertain.safe_to_retry_without_provider_deduplication)
        self.provider.send.assert_called_once_with(self.request)
        self.assertNotIn(self.request.destination, repr(self.request))

    def test_acceptance_and_delivery_are_separate_and_receipt_matches_one_attempt(self):
        accepted = DeliveryResult(self.key, DeliveryStatus.ACCEPTED, "provider-ref-1")
        self.provider.send.return_value = accepted
        receipt = replace(accepted, status=DeliveryStatus.DELIVERED)
        self.provider.lookup.return_value = VerifiedDeliveryLookup(receipt)

        sent = self.provider.send(self.request)
        self.assertEqual(sent.reconcile_lookup(self.provider.lookup(sent)), receipt)
        self.assertEqual(sent.status, DeliveryStatus.ACCEPTED)
        self.assertEqual(receipt.status, DeliveryStatus.DELIVERED)
        self.assertTrue(sent.matches_receipt(receipt))
        self.assertFalse(sent.matches_receipt(replace(receipt, provider_reference="other")))
        self.assertFalse(sent.matches_receipt(replace(receipt, key=replace(self.key, recipient_id=9))))
        self.assertFalse(sent.matches_receipt(replace(receipt, key=replace(self.key, channel="sms"))))
        self.assertFalse(replace(sent, provider_reference=None).matches_receipt(receipt))

    def test_verified_lookup_recovers_a_lost_send_response_without_a_reference(self):
        self.provider.send.return_value = DeliveryResult(self.key, DeliveryStatus.UNKNOWN)
        receipt = DeliveryResult(self.key, DeliveryStatus.DELIVERED, "provider-ref")
        self.provider.lookup.return_value = VerifiedDeliveryLookup(receipt)

        uncertain = self.provider.send(self.request)
        outcome = uncertain.reconcile_lookup(self.provider.lookup(uncertain))

        self.assertFalse(uncertain.matches_receipt(receipt))
        self.assertEqual(outcome, receipt)
        self.assertTrue(outcome.matches_receipt(receipt))
        self.provider.send.assert_called_once_with(self.request)
        self.provider.lookup.assert_called_once_with(uncertain)

    def test_accepted_without_reference_requires_verified_lookup(self):
        delivered = DeliveryResult(self.key, DeliveryStatus.DELIVERED, "provider-ref")
        for reference in (None, "", " "):
            with self.subTest(reference=reference):
                accepted = DeliveryResult(self.key, DeliveryStatus.ACCEPTED, reference)
                self.assertFalse(accepted.matches_receipt(delivered))
                self.assertIs(accepted.reconcile_lookup(None), accepted)
                self.assertFalse(accepted.safe_to_retry_without_provider_deduplication)
                self.assertEqual(accepted.reconcile_lookup(VerifiedDeliveryLookup(delivered)), delivered)
        known = DeliveryResult(self.key, DeliveryStatus.ACCEPTED, "original")
        self.assertIs(known.reconcile_lookup(VerifiedDeliveryLookup(delivered)), known)

    def test_lookup_rejects_mismatched_keys_references_and_inconclusive_results(self):
        uncertain = DeliveryResult(self.key, DeliveryStatus.UNKNOWN)
        delivered = DeliveryResult(self.key, DeliveryStatus.DELIVERED, "provider-ref")
        for outcome in (
            replace(delivered, key=replace(self.key, event_id=43)),
            replace(delivered, key=replace(self.key, recipient_id=9)),
            replace(delivered, key=replace(self.key, channel="sms")),
            replace(delivered, provider_reference=None),
            replace(delivered, provider_reference=" "),
            replace(delivered, status=DeliveryStatus.UNKNOWN),
        ):
            with self.subTest(outcome=outcome):
                self.assertIs(uncertain.reconcile_lookup(VerifiedDeliveryLookup(outcome)), uncertain)
        known = replace(uncertain, provider_reference="other-ref")
        self.assertIs(known.reconcile_lookup(VerifiedDeliveryLookup(delivered)), known)

    def test_lookup_cannot_regress_a_confirmed_delivery(self):
        delivered = DeliveryResult(self.key, DeliveryStatus.DELIVERED, "provider-ref")
        earlier = replace(delivered, status=DeliveryStatus.ACCEPTED)
        self.assertIs(delivered.reconcile_lookup(VerifiedDeliveryLookup(earlier)), delivered)
        self.assertIs(delivered.reconcile_lookup(VerifiedDeliveryLookup(delivered)), delivered)

    def test_trusted_lookup_can_confirm_a_temporary_rejection_with_retry_time(self):
        uncertain = DeliveryResult(self.key, DeliveryStatus.UNKNOWN)
        suggested = datetime(2026, 12, 25, 9, 30, tzinfo=dt_timezone.utc)
        rejected = DeliveryResult(
            self.key, DeliveryStatus.RETRYABLE_FAILURE, None, suggested, "temporary_rejected",
        )
        reconciled = uncertain.reconcile_lookup(VerifiedDeliveryLookup(rejected))
        self.assertEqual(reconciled.status, DeliveryStatus.RETRYABLE_FAILURE)
        self.assertEqual(reconciled.retry_after, suggested)
        self.assertEqual(reconciled.failure_code, "temporary_rejected")
        self.assertTrue(reconciled.safe_to_retry_without_provider_deduplication)

        accepted = DeliveryResult(self.key, DeliveryStatus.ACCEPTED, "provider-ref")
        delivered = replace(accepted, status=DeliveryStatus.DELIVERED)
        for settled in (accepted, delivered):
            with self.subTest(settled=settled.status):
                self.assertIs(
                    settled.reconcile_lookup(VerifiedDeliveryLookup(
                        replace(rejected, provider_reference="provider-ref"),
                    )),
                    settled,
                )
        self.assertIs(
            uncertain.reconcile_lookup(VerifiedDeliveryLookup(replace(
                rejected, key=replace(self.key, event_id=43),
            ))),
            uncertain,
        )
        # A lookup that does not verify the original provider key or attempt is
        # not enough to resend blindly; adapters return None in that case.
        self.assertIs(uncertain.reconcile_lookup(None), uncertain)

    def test_only_clear_temporary_rejection_can_retry_without_provider_deduplication(self):
        for status in DeliveryStatus:
            with self.subTest(status=status):
                result = DeliveryResult(self.key, status)
                self.assertEqual(
                    result.safe_to_retry_without_provider_deduplication,
                    status is DeliveryStatus.RETRYABLE_FAILURE,
                )
        self.assertEqual(self.request.key, replace(self.request).key)
        self.assertNotEqual(self.request.key, replace(self.key, event_id=43))
        self.assertEqual(
            DeliveryResult(self.key, DeliveryStatus.RETRYABLE_FAILURE).retry_after,
            None,
        )
