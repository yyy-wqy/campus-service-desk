import smtplib
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings
from dotenv import dotenv_values


@patch("notifications.management.commands.configure_qq_smtp.sys.stdin.isatty", return_value=True)
@patch("builtins.input", return_value="sender@qq.com")
@patch("notifications.management.commands.configure_qq_smtp.getpass", return_value="mock-authorization-code")
@patch("django.core.mail.backends.smtp.smtplib.SMTP_SSL")
class ConfigureQqSmtpTests(SimpleTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.project = Path(self.directory.name)
        self.env_path = self.project / ".env"
        self.original = b"# local settings\r\nDJANGO_DEBUG=False\r\n"
        self.env_path.write_bytes(self.original)
        override = override_settings(BASE_DIR=self.project)
        override.enable()
        self.addCleanup(override.disable)

    def test_shared_sender_configures_all_three_flows(self, smtp, getpass, input, tty):
        output = StringIO()
        call_command("configure_qq_smtp", "--work-order-origin", "https://campus.example.edu/", stdout=output)
        smtp.return_value.login.assert_called_once_with("sender@qq.com", "mock-authorization-code")
        smtp.return_value.sendmail.assert_not_called()
        values = dotenv_values(self.env_path)
        self.assertEqual(values["DJANGO_EMAIL_HOST_PASSWORD"], "mock-authorization-code")
        self.assertEqual(values["DJANGO_DEFAULT_FROM_EMAIL"], "sender@qq.com")
        self.assertEqual(values["DJANGO_EMAIL_PORT"], "465")
        self.assertEqual(values["DJANGO_EMAIL_USE_SSL"], "True")
        self.assertEqual(values["DJANGO_NOTIFICATION_EMAIL_ENABLED"], "True")
        self.assertEqual(values["DJANGO_NOTIFICATION_PORTAL_ORIGIN"], "https://campus.example.edu")
        self.assertEqual(values["DJANGO_DEBUG"], "False")
        self.assertIn("# local settings", self.env_path.read_text(encoding="utf8"))
        self.assertNotIn("mock-authorization-code", output.getvalue())
        self.assertEqual(list(self.project.iterdir()), [self.env_path])

    def test_authentication_failure_does_not_touch_existing_settings(self, smtp, getpass, input, tty):
        smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"private response")
        with self.assertRaisesMessage(CommandError, "SMTP 认证被拒绝（535）"):
            call_command("configure_qq_smtp")
        self.assertEqual(self.env_path.read_bytes(), self.original)
        self.assertEqual(list(self.project.iterdir()), [self.env_path])

    def test_registration_only_keeps_business_notifications_opt_in(self, smtp, getpass, input, tty):
        call_command("configure_qq_smtp", stdout=StringIO())
        values = dotenv_values(self.env_path)
        self.assertNotIn("DJANGO_NOTIFICATION_EMAIL_ENABLED", values)
        self.assertNotIn("DJANGO_NOTIFICATION_EMAIL_PROVIDER", values)

    def test_invalid_work_order_origin_does_not_open_smtp(self, smtp, getpass, input, tty):
        with self.assertRaises(CommandError):
            call_command("configure_qq_smtp", "--work-order-origin", "https://campus.example.edu:bad")
        smtp.assert_not_called()
        getpass.assert_not_called()
        self.assertEqual(self.env_path.read_bytes(), self.original)
