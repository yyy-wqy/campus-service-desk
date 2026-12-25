import smtplib
from unittest.mock import patch

from django.core.mail import EmailMessage
from django.test import SimpleTestCase, override_settings

from django.test import TestCase
from django.urls import reverse
from email import message_from_bytes
from email.policy import default

from .contracts import DeliveryKey, DeliveryResult, DeliveryStatus
from .delivery import dispatch_due_deliveries
from .mail_transport import AccountEvidence, SmtpNotificationProvider, send_message
from .models import Notification, NotificationDelivery, NotificationPreference
from .test_delivery import DELIVERY_SETTINGS, DeliveryFixtureMixin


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
        self.assertEqual(result, DeliveryStatus.ACCEPTED)
        self.assertEqual(self.smtp.sendmail.call_args.args[1], ["recipient@example.invalid"])
        self.smtp.sendmail.assert_called_once()

    def test_lost_data_response_is_unknown(self):
        self.smtp.sendmail.side_effect = smtplib.SMTPServerDisconnected("private-payload")
        self.assertEqual(send_message(self.message), DeliveryStatus.UNKNOWN)
        self.smtp.sendmail.assert_called_once()

    def test_definitive_rejections_and_pre_send_failures(self):
        for error, status in (
            (smtplib.SMTPDataError(451, b"private-provider-response"), DeliveryStatus.RETRYABLE_FAILURE),
            (smtplib.SMTPRecipientsRefused({"recipient@example.invalid": (550, b"No such user")}), DeliveryStatus.PERMANENT_FAILURE),
        ):
            with self.subTest(status=status):
                self.smtp.sendmail.side_effect = error
                self.assertEqual(send_message(self.message), status)
        self.smtp.sendmail.reset_mock()
        self.factory.side_effect = TimeoutError()
        self.assertEqual(send_message(self.message), DeliveryStatus.RETRYABLE_FAILURE)
        self.smtp.sendmail.assert_not_called()


@override_settings(**{
    **DELIVERY_SETTINGS,
    "NOTIFICATION_EMAIL_PROVIDER": "notifications.mail_transport.SmtpNotificationProvider",
    "NOTIFICATION_PORTAL_ORIGIN": "https://campus.example.invalid",
    "EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend",
})
class BusinessSmtpTests(DeliveryFixtureMixin, TestCase):
    @patch("django.core.mail.backends.smtp.smtplib.SMTP")
    def test_dispatch_uses_notification_detail_and_recipient(self, smtp):
        _, event, record = self.event_for()
        dispatch_due_deliveries()
        record.refresh_from_db()
        self.assertEqual(record.status, NotificationDelivery.Status.ACCEPTED)
        _, recipients, payload = smtp.return_value.sendmail.call_args.args
        self.assertEqual(recipients, [self.student.email])
        notification = Notification.objects.get(event=event, recipient=self.student)
        path = reverse("notifications:detail", args=[notification.pk])
        self.assertIn("https://campus.example.invalid" + path,
                      message_from_bytes(payload, policy=default).get_content())

    @patch("django.core.mail.backends.smtp.smtplib.SMTP")
    def test_disabled_preference_skips_smtp(self, smtp):
        NotificationPreference.objects.create(user=self.student, business_email_enabled=False)
        self.event_for()
        dispatch_due_deliveries()
        smtp.assert_not_called()

    @patch("django.core.mail.backends.smtp.smtplib.SMTP")
    def test_unknown_response_is_not_resent(self, smtp):
        smtp.return_value.sendmail.side_effect = smtplib.SMTPServerDisconnected()
        _, _, record = self.event_for()
        dispatch_due_deliveries()
        dispatch_due_deliveries()
        record.refresh_from_db()
        self.assertEqual(record.status, NotificationDelivery.Status.UNKNOWN)
        smtp.return_value.sendmail.assert_called_once()

class LookupAdapterTests(SimpleTestCase):
    def test_only_unique_account_and_key_match_reaches_shared_reconciliation(self):
        from django.utils import timezone

        key = DeliveryKey(4, 9, "email")
        current = DeliveryResult(key, DeliveryStatus.UNKNOWN)
        failure = DeliveryResult(key, DeliveryStatus.RETRYABLE_FAILURE, "ref", timezone.now())
        evidence = AccountEvidence("original", failure)
        records = [AccountEvidence("other", failure)]
        provider = SmtpNotificationProvider(account="original", query=lambda account, key: records)
        self.assertIsNone(provider.lookup(current))
        records.append(evidence)
        self.assertEqual(current.reconcile_lookup(provider.lookup(current)), failure)
        records.append(evidence)
        self.assertIsNone(provider.lookup(current))
