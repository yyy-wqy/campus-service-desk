"""Offline contract examples using only process-local, synthetic providers."""

from dataclasses import replace
from datetime import date, datetime, timezone
from unittest import TestCase
from unittest.mock import create_autospec

from .p2_contracts import (
    CertificateProvider,
    CertificateQuery,
    CertificateResult,
    DeliveryKey,
    DeliveryRequest,
    DeliveryResult,
    DeliveryStatus,
    IdentityCallback,
    IdentityProvider,
    MaterialVersion,
    NotificationProvider,
    VerificationStatus,
    VerifiedDeliveryLookup,
    VerifiedIdentity,
)


class CertificateContractTests(TestCase):
    def setUp(self):
        self.material = MaterialVersion(material_id=3, version=2)
        self.query = CertificateQuery(
            self.material, "SYNTH-001", "Example Holder", "electrical", "Example Issuer",
            date(2026, 1, 1), date(2027, 12, 31), False,
        )
        self.result = CertificateResult(
            self.material, VerificationStatus.VERIFIED, "stub", "evidence-1",
            datetime(2026, 12, 10, tzinfo=timezone.utc),
        )
        self.provider = create_autospec(CertificateProvider, instance=True)

    def test_verified_evidence_applies_only_to_the_current_material_version(self):
        self.provider.verify.return_value = self.result
        outcome = self.provider.verify(self.query)

        self.provider.verify.assert_called_once_with(self.query)
        self.assertTrue(outcome.is_verified_for(self.material))
        self.assertFalse(outcome.is_verified_for(MaterialVersion(material_id=4, version=2)))
        self.assertFalse(outcome.is_verified_for(MaterialVersion(material_id=3, version=3)))
        self.assertNotIn(self.query.certificate_number, repr(self.query))
        self.assertNotIn(self.query.holder, repr(self.query))

    def test_mismatch_missing_or_unavailable_evidence_does_not_verify(self):
        for status in set(VerificationStatus) - {VerificationStatus.VERIFIED}:
            with self.subTest(status=status):
                self.provider.verify.return_value = replace(self.result, status=status)
                self.assertFalse(self.provider.verify(self.query).is_verified_for(self.material))

        for evidence in ({"reference": None}, {"reference": " "}, {"source": ""}):
            with self.subTest(evidence=evidence):
                self.assertFalse(replace(self.result, **evidence).is_verified_for(self.material))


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
            replace(delivered, status=DeliveryStatus.RETRYABLE_FAILURE),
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


class IdentityContractTests(TestCase):
    def test_only_validated_issuer_and_stable_subject_define_binding(self):
        provider = create_autospec(IdentityProvider, instance=True)
        callback = IdentityCallback("synthetic-callback", "synthetic-session")
        provider.verify_callback.return_value = VerifiedIdentity("school-test", "stable-1")

        verified = provider.verify_callback(callback)
        self.assertEqual(verified.binding_key("school-test"), ("school-test", "stable-1"))
        with self.assertRaises(ValueError):
            verified.binding_key("wrong-issuer")
        with self.assertRaises(ValueError):
            replace(verified, subject=" ").binding_key("school-test")
        self.assertNotIn(callback.response, repr(callback))

    def test_rejected_callback_cannot_supply_a_binding(self):
        provider = create_autospec(IdentityProvider, instance=True)
        provider.verify_callback.return_value = None

        for rejected in ("expired", "wrong-session", "replayed", "invalid-signature"):
            with self.subTest(rejected=rejected):
                self.assertIsNone(provider.verify_callback(IdentityCallback(rejected, "session")))