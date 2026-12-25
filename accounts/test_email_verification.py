import io
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.core import mail
from django.db import close_old_connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings

from notifications.contracts import DeliveryStatus
from notifications.mail_transport import SimulationStatus
from .email_verification import consume_registration_code, request_registration_code
from .models import RegistrationEmailCode


IDENTITY = {"student_number": "0000123", "name": "模拟学生", "email": "student@example.invalid"}
NOW = datetime(2026, 12, 24, 10, tzinfo=timezone.utc)


def latest_code():
    return re.search(r"[0-9]{6}", mail.outbox[-1].body)[0]


class RegistrationCodeTests(TestCase):
    def setUp(self):
        super().setUp()
        clock = patch("accounts.email_verification.timezone.now", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def test_leading_zero_code_binds_identity_name_and_normalized_address_and_is_single_use(self):
        with patch("accounts.email_verification.secrets.randbelow", return_value=83):
            status = request_registration_code(**IDENTITY)
        code = latest_code()
        self.assertEqual(code, "000083")
        self.assertEqual(status.status, SimulationStatus.SIMULATED)
        self.assertEqual(status.resend_at, NOW + timedelta(seconds=60))
        for override in (
            {"student_number": "123"}, {"name": "其他学生"}, {"email": "other@example.invalid"},
        ):
            self.assertFalse(consume_registration_code(**(IDENTITY | override), code=code))
        self.assertEqual(RegistrationEmailCode.objects.get().failures, 0)
        self.assertTrue(consume_registration_code(**(IDENTITY | {"email": " Student@EXAMPLE.INVALID "}), code=code))
        self.assertFalse(consume_registration_code(**IDENTITY, code=code))
        entry = RegistrationEmailCode.objects.values().get()
        self.assertNotIn(code, repr(entry))
        self.assertNotIn(IDENTITY["email"], repr(entry))

    def test_resend_cooldown_applies_even_if_email_changes_and_rotates_code(self):
        with patch("accounts.email_verification.secrets.randbelow", side_effect=[52, 52, 53]):
            request_registration_code(**IDENTITY)
            old = latest_code()
            self.clock.return_value = NOW + timedelta(seconds=59)
            outcome = request_registration_code(**(IDENTITY | {"email": "other@example.invalid"}))
            self.assertIsNone(outcome.status)
            self.assertEqual(len(mail.outbox), 1)

            self.clock.return_value = NOW + timedelta(seconds=60)
            self.assertEqual(request_registration_code(**IDENTITY).status, SimulationStatus.SIMULATED)
        self.assertNotEqual(old, latest_code())
        self.assertFalse(consume_registration_code(**IDENTITY, code=old))
        self.assertTrue(consume_registration_code(**IDENTITY, code=latest_code()))

    def test_exact_expiry_and_five_failed_attempts(self):
        request_registration_code(**IDENTITY)
        code = latest_code()
        self.clock.return_value = NOW + timedelta(minutes=5)
        self.assertFalse(consume_registration_code(**IDENTITY, code=code))
        request_registration_code(**IDENTITY)
        for _ in range(5):
            self.assertFalse(consume_registration_code(**IDENTITY, code="invalid"))
        self.assertEqual(RegistrationEmailCode.objects.get().failures, 5)
        self.assertFalse(consume_registration_code(**IDENTITY, code=latest_code()))

    def test_sender_failure_disables_code_but_preserves_cooldown(self):
        with patch("accounts.email_verification.send_message", return_value=DeliveryStatus.RETRYABLE_FAILURE) as send:
            self.assertEqual(request_registration_code(**IDENTITY).status, DeliveryStatus.RETRYABLE_FAILURE)
            code = re.search(r"[0-9]{6}", send.call_args.args[0].body)[0]
            self.assertFalse(consume_registration_code(**IDENTITY, code=code))
            self.assertIsNone(request_registration_code(**IDENTITY).status)
            send.assert_called_once()

    def test_unknown_outcome_can_be_used_if_the_mail_arrives_and_is_not_retried(self):
        with patch("accounts.email_verification.send_message", return_value=DeliveryStatus.UNKNOWN) as send:
            self.assertEqual(request_registration_code(**IDENTITY).status, DeliveryStatus.UNKNOWN)
            code = re.search(r"[0-9]{6}", send.call_args.args[0].body)[0]
            self.assertIsNone(request_registration_code(**IDENTITY).status)
            send.assert_called_once()
        self.assertTrue(consume_registration_code(**IDENTITY, code=code))

    def test_failed_account_creation_rolls_back_consumption(self):
        request_registration_code(**IDENTITY)
        code = latest_code()
        with transaction.atomic():
            self.assertTrue(consume_registration_code(**IDENTITY, code=code))
            transaction.set_rollback(True)
        self.assertTrue(consume_registration_code(**IDENTITY, code=code))

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_development_uses_mock_mailbox_without_printing_code(self):
        output = io.StringIO()
        with redirect_stdout(output):
            result = request_registration_code(**IDENTITY)
        self.assertEqual(result.status, SimulationStatus.SIMULATED)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(mail.outbox[0].to, [IDENTITY["email"]])


class ConcurrentRegistrationCodeTests(TransactionTestCase):
    def test_same_identity_gets_one_send_under_concurrent_requests(self):
        def request(_):
            close_old_connections()
            try:
                return request_registration_code(**IDENTITY).status
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcome = list(pool.map(request, range(2)))
        self.assertCountEqual(outcome, [SimulationStatus.SIMULATED, None])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(RegistrationEmailCode.objects.count(), 1)
