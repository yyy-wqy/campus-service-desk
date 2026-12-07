from unittest.mock import Mock, patch

from django.test import TestCase, SimpleTestCase, override_settings
from django.db import connection

from chat.services import send_message
from notifications.models import Notification, ConfirmationReminder
from notifications.confirmation_reminders import run_due_reminders
from tickets.tests import TicketFixtureMixin
from tickets.services import accept_and_assign_ticket
from tickets.repair_services import start_repair, submit_repair_result
from tools.validation.p1_assertions import recovery_records, verify_recovery, assert_ticket_page
from datetime import timedelta
from uuid import uuid4


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class RecoveryAssertionTests(TicketFixtureMixin, TestCase):
    def setUp(self):
        self.ticket = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance)
        send_message(ticket_id=self.ticket.pk, actor=self.student, content="必须恢复的正文", client_id=uuid4())
        self.client.force_login(self.student)
        self.expected = {"ticket":self.ticket.pk, "student":self.student.pk, "new_worker":self.maintenance.pk,
                         "chat_response":self.client.get(f"/chat/{self.ticket.pk}/messages/").json(), "records":recovery_records()}

    def test_same_counts_wrong_recipient_is_detected(self):
        notice = Notification.objects.filter(event__kind="chat").get()
        Notification.objects.filter(pk=notice.pk).update(recipient=self.other_maintenance)
        with self.assertRaisesRegex(AssertionError, "ownership"):
            verify_recovery(self.expected, self.client)

    def test_http_200_with_empty_chat_is_detected(self):
        response = Mock(status_code=200)
        response.json.return_value = {**self.expected["chat_response"], "messages":[]}
        with patch.object(self.client, "get", return_value=response):
            with self.assertRaisesRegex(AssertionError, "messages missing"):
                verify_recovery(self.expected, self.client)

    def test_same_counts_wrong_message_content_is_detected(self):
        with connection.cursor() as cursor:
            cursor.execute("UPDATE chat_chatmessage SET content=%s WHERE ticket_id=%s", ["错误正文", self.ticket.pk])
        with self.assertRaisesRegex(AssertionError, "content"):
            verify_recovery(self.expected, self.client)

    def test_same_counts_wrong_reminder_round_is_detected(self):
        ticket = start_repair(ticket_id=self.ticket.pk, actor=self.maintenance, version=self.ticket.repair_version)
        ticket = submit_repair_result(ticket_id=ticket.pk, actor=self.maintenance, version=ticket.repair_version, content="结果")
        first = ticket.repair_results.get()
        from django.utils import timezone
        with patch("django.utils.timezone.now", return_value=first.created_at+timedelta(hours=48)):
            self.assertEqual(run_due_reminders(), (1,0))
        from tickets.models import RepairResult
        other = RepairResult.objects.create(ticket=ticket, worker=self.maintenance, round_number=2, content="另一轮")
        expected = {**self.expected, "records":recovery_records()}
        ConfirmationReminder.objects.update(result=other)
        with self.assertRaisesRegex(AssertionError, "round"):
            verify_recovery(expected, self.client)


class QueryAssertionTests(SimpleTestCase):
    def test_http_200_error_form_is_detected(self):
        with self.assertRaisesRegex(AssertionError, "invalid"):
            assert_ticket_page('<ul class="errorlist"><li>非法参数</li></ul>', expected_ids=[1], total=1)

    def test_wrong_ids_and_wrong_totals_are_detected(self):
        with self.assertRaisesRegex(AssertionError, "IDs"):
            assert_ticket_page('<p>共 1 条工单</p><a class="ticket-row" href="/tickets/2/">错单</a>', expected_ids=[1], total=1)
        with self.assertRaisesRegex(AssertionError, "total"):
            assert_ticket_page('<p>共 200 条工单</p><a class="ticket-row" href="/tickets/1/">工单</a>', expected_ids=[1], total=1)
