import smtplib
from unittest.mock import patch

from django.core.mail import EmailMessage
from django.test import SimpleTestCase, override_settings


from .contracts import DeliveryStatus
from .mail_transport import send_message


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
