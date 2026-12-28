import smtplib
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
    EMAIL_HOST="smtp.example.invalid",
    EMAIL_PORT=465,
    EMAIL_HOST_USER="sender@example.invalid",
    EMAIL_HOST_PASSWORD="test-authorization",
    DEFAULT_FROM_EMAIL="sender@example.invalid",
    EMAIL_USE_SSL=True,
    EMAIL_USE_TLS=False,
)
class SmtpCheckTests(SimpleTestCase):
    @patch("django.core.mail.backends.smtp.smtplib.SMTP_SSL")
    def test_normal_check_authenticates_without_sending(self, smtp):
        output = StringIO()
        call_command("check_smtp", stdout=output)
        smtp.return_value.login.assert_called_once_with("sender@example.invalid", "test-authorization")
        smtp.return_value.sendmail.assert_not_called()
        self.assertIn("认证通过", output.getvalue())
        self.assertNotIn("test-authorization", output.getvalue())

    @patch("django.core.mail.backends.smtp.smtplib.SMTP_SSL")
    def test_explicit_send_test_targets_only_the_sender(self, smtp):
        smtp.return_value.sendmail.return_value = {}
        output = StringIO()
        call_command("check_smtp", "--send-test", stdout=output)
        smtp.return_value.sendmail.assert_called_once()
        self.assertEqual(smtp.return_value.sendmail.call_args.args[1], ["sender@example.invalid"])
        self.assertIn("已受理", output.getvalue())

    @patch("django.core.mail.backends.smtp.smtplib.SMTP_SSL")
    def test_rejected_credentials_are_reported_without_provider_text(self, smtp):
        smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"private reply")
        with self.assertRaisesMessage(CommandError, "SMTP 认证被拒绝（535）") as error:
            call_command("check_smtp", "--send-test")
        self.assertNotIn("private reply", str(error.exception))
        smtp.return_value.sendmail.assert_not_called()

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    @patch("notifications.management.commands.check_smtp.get_connection")
    def test_console_backend_explains_how_to_switch(self, connection):
        with self.assertRaisesMessage(CommandError, "当前邮件后端未启用 SMTP"):
            call_command("check_smtp")
        connection.assert_not_called()

    @override_settings(EMAIL_USE_SSL=False, EMAIL_USE_TLS=False)
    @patch("notifications.management.commands.check_smtp.get_connection")
    def test_unencrypted_smtp_does_not_transmit_credentials(self, connection):
        with self.assertRaisesMessage(CommandError, "请启用 SSL 或 STARTTLS 中的一种"):
            call_command("check_smtp")
        connection.assert_not_called()
