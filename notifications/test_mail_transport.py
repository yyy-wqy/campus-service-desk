import smtplib
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch

from django.core import mail
from django.core.mail import EmailMessage
from django.test import SimpleTestCase, override_settings

from .mail_transport import (
    MailResult, MailStatus, ProviderEvidence, receipt_matches, reconcile_lookup,
    send_business_mail, send_message,
)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend")
class SmtpTransportTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        factory = patch("django.core.mail.backends.smtp.smtplib.SMTP")
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        self.smtp = self.factory.return_value
        self.smtp.sendmail.return_value = {}
        self.message = EmailMessage("通知", "private-payload", to=["recipient@example.invalid"])

    def test_acceptance_has_no_provider_reference_and_quit_error_changes_nothing(self):
        self.smtp.quit.side_effect = OSError("raw-error")
        result = send_message(self.message)
        self.assertEqual(result, MailResult(MailStatus.ACCEPTED))
        self.assertEqual(self.smtp.sendmail.call_args.args[1], ["recipient@example.invalid"])
        self.smtp.sendmail.assert_called_once()

    def test_lost_data_response_is_unknown(self):
        self.smtp.sendmail.side_effect = smtplib.SMTPServerDisconnected("private-payload")
        self.assertEqual(send_message(self.message), MailResult(MailStatus.UNKNOWN))
        self.smtp.sendmail.assert_called_once()

    def test_definitive_rejections_and_pre_send_failures(self):
        for error, status in (
            (smtplib.SMTPDataError(451, b"private-provider-response"), MailStatus.RETRYABLE_FAILURE),
            (smtplib.SMTPRecipientsRefused({"recipient@example.invalid": (550, b"No such user")}), MailStatus.PERMANENT_FAILURE),
        ):
            with self.subTest(status=status):
                self.smtp.sendmail.side_effect = error
                self.assertEqual(send_message(self.message), MailResult(status))
        self.smtp.sendmail.reset_mock()
        self.factory.side_effect = TimeoutError()
        self.assertEqual(send_message(self.message), MailResult(MailStatus.RETRYABLE_FAILURE))
        self.smtp.sendmail.assert_not_called()


class ProviderLookupTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.account, self.key = "mock-account", "mock-attempt"
        self.unknown = MailResult(MailStatus.UNKNOWN)
        self.accepted = MailResult(MailStatus.ACCEPTED)
        self.delivered = MailResult(MailStatus.DELIVERED, "mock-reference")
        self.evidence = ProviderEvidence(self.account, self.key, self.delivered)

    def reconcile(self, current, query):
        return reconcile_lookup(current, account=self.account, attempt_key=self.key, query=query)

    def test_unavailable_and_uncorrelated_query_has_no_effect(self):
        def down(*args):
            raise TimeoutError("provider unavailable")

        for query in (None, down, lambda *_: None):
            self.assertIs(self.reconcile(self.unknown, query), self.unknown)
        for evidence in (
            [self.evidence, self.evidence],
            [replace(self.evidence, account="other-account")],
            [replace(self.evidence, attempt_key="old-attempt")],
            [replace(self.evidence, result=self.accepted)],
        ):
            self.assertIs(self.reconcile(self.unknown, lambda *_: evidence), self.unknown)

    def test_trusted_unique_lookup_fills_missing_reference_and_never_regresses(self):
        def query(account, key):
            self.assertEqual((account, key), (self.account, self.key))
            return [self.evidence]

        self.assertEqual(self.reconcile(self.unknown, query), self.delivered)
        self.assertEqual(self.reconcile(self.accepted, query), self.delivered)
        self.assertEqual(self.reconcile(replace(self.accepted, provider_reference="different"), query),
                         replace(self.accepted, provider_reference="different"))
        self.assertIs(self.reconcile(self.delivered, query), self.delivered)

    def test_only_unknown_attempt_can_recover_retryable_rejection_with_schedule(self):
        schedule = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
        deferred = MailResult(MailStatus.RETRYABLE_FAILURE, "mock-reference", schedule)
        evidence = replace(self.evidence, result=deferred)

        def query(*_):
            return [evidence]

        self.assertEqual(self.reconcile(self.unknown, query), deferred)
        self.assertIs(self.reconcile(self.accepted, query), self.accepted)
        self.assertIs(self.reconcile(self.delivered, query), self.delivered)

    def test_receipt_needs_account_attempt_and_known_provider_reference(self):
        def matches(result, evidence):
            return receipt_matches(result, evidence, account=self.account, attempt_key=self.key)

        self.assertTrue(matches(self.delivered, self.evidence))
        self.assertFalse(matches(self.accepted, self.evidence))
        self.assertFalse(matches(self.delivered, replace(self.evidence, attempt_key="other")))
        self.assertFalse(matches(self.delivered, replace(self.evidence, account="other")))
        self.assertFalse(matches(self.delivered, replace(self.evidence, result=replace(self.delivered, provider_reference="other"))))

    def test_business_mail_templates_use_generic_updates_and_mock_mailbox(self):
        for template in ("review", "assigned", "result", "confirmation_reminder"):
            self.assertEqual(send_business_mail(
                destination="recipient@example.invalid", template=template,
                portal_url="https://portal.example.invalid/notifications/",
            ).status, MailStatus.SIMULATED)
        self.assertEqual(len(mail.outbox), 4)
        for message in mail.outbox:
            self.assertIn("https://portal.example.invalid/notifications/", message.body)
            self.assertEqual(message.to, ["recipient@example.invalid"])
