from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, close_old_connections, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from accounts.models import MaintenanceApplication
from tickets.cancellations import submit_cancellation, review_cancellation
from tickets.models import Ticket
from tickets.services import accept_and_assign_ticket
from tickets.tests import TicketFixtureMixin
from tickets.transfer_services import transfer_ticket
from .models import ChatMessage
from notifications.models import Notification, NotificationEvent
from .services import read_messages, send_message


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ChatTests(TicketFixtureMixin, TestCase):
    def assigned(self):
        return accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance)

    def send(self, ticket, **kwargs):
        values = dict(ticket_id=ticket.pk, actor=self.student, content="你好，请检查灯具。", client_id=uuid4())
        values.update(kwargs)
        return send_message(**values)

    def test_real_sender_time_notification_and_status_unchanged(self):
        ticket = self.assigned()
        message, created = self.send(ticket)
        self.assertTrue(created)
        self.assertEqual(message["sender_id"], self.student.pk)
        self.assertTrue(message["created_at"])
        event = NotificationEvent.objects.filter(kind='chat').get()
        self.assertEqual(event.deliveries.get().recipient, self.maintenance)
        self.assertEqual(event.event_key, f"chat.chatmessage:{message['id']}")
        self.send(ticket, actor=self.maintenance)
        self.assertEqual(NotificationEvent.objects.filter(kind='chat').last().deliveries.get().recipient, self.student)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "pending_work")
        self.assertEqual(ticket.repair_version, 1)

    def test_input_limits_and_idempotency(self):
        ticket = self.assigned()
        for content in (None, "", " \n ", "x" * 2001):
            with self.subTest(content=content), self.assertRaises(ValidationError): self.send(ticket, content=content)
        for key in (None, "invalid", 123):
            with self.assertRaises(ValidationError): self.send(ticket, client_id=key)
        key = uuid4()
        first, created = self.send(ticket, client_id=key, content=" x ")
        second, created = self.send(ticket, client_id=key, content="x")
        self.assertFalse(created)
        self.assertEqual(first["id"], second["id"])
        with self.assertRaises(ValidationError): self.send(ticket, client_id=key, content="不同内容")
        self.assertEqual(ChatMessage.objects.count(), 1)
        self.assertEqual(NotificationEvent.objects.filter(kind='chat').count(), 1)
        self.send(ticket, content="😀" * 2000)

    def test_database_unique_and_append_only(self):
        ticket = self.assigned()
        key = uuid4()
        self.send(ticket, client_id=key)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ChatMessage.objects.create(ticket=ticket, sender=self.student, content="duplicate", client_id=key)
        message = ChatMessage.objects.get()
        for action in (message.save, message.delete, lambda: ChatMessage.objects.update(content="change"), ChatMessage.objects.all().delete):
            with self.assertRaises(ValidationError): action()

    def test_unassigned_unrelated_admin_and_qualification_denied(self):
        unassigned = self.create_valid_ticket()
        with self.assertRaises(PermissionDenied): self.send(unassigned)
        with self.assertRaises(PermissionDenied): read_messages(ticket_id=unassigned.pk, actor=self.student)
        ticket = self.assigned()
        for actor in (self.teacher, self.admin, self.other_maintenance, self.pending_student):
            with self.subTest(actor=actor.pk), self.assertRaises(PermissionDenied): self.send(ticket, actor=actor)
            with self.assertRaises(PermissionDenied): read_messages(ticket_id=ticket.pk, actor=actor)
        MaintenanceApplication.objects.filter(worker=self.maintenance).update(status="pending")
        with self.assertRaises(PermissionDenied): self.send(ticket, actor=self.maintenance)
        with self.assertRaises(PermissionDenied): read_messages(ticket_id=ticket.pk, actor=self.maintenance)

    def test_same_actor_object_rechecks_disabled_and_role_changes(self):
        ticket = self.assigned()
        self.send(ticket)
        type(self.student).objects.filter(pk=self.student.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied): read_messages(ticket_id=ticket.pk, actor=self.student)
        with self.assertRaises(PermissionDenied): self.send(ticket)
        type(self.student).objects.filter(pk=self.student.pk).update(is_active=True, role="admin")
        with self.assertRaises(PermissionDenied): read_messages(ticket_id=ticket.pk, actor=self.student)

    def test_transfer_removes_old_worker_and_exposes_history_to_new_worker(self):
        ticket = self.assigned()
        self.send(ticket)
        self.assertEqual(read_messages(ticket_id=ticket.pk, actor=self.student)["peer"], {
            "id": self.maintenance.pk, "name": self.maintenance.username, "role": "维修员",
        })
        self.assertEqual(read_messages(ticket_id=ticket.pk, actor=self.maintenance)["peer"], {
            "id": self.student.pk, "name": self.student.real_name, "role": "报修人",
        })
        transfer_ticket(ticket_id=ticket.pk, actor=self.admin, worker=self.other_maintenance,
                        reason="换班", version=ticket.repair_version)
        with self.assertRaises(PermissionDenied): read_messages(ticket_id=ticket.pk, actor=self.maintenance)
        with self.assertRaises(PermissionDenied): self.send(ticket, actor=self.maintenance)
        self.assertEqual(len(read_messages(ticket_id=ticket.pk, actor=self.other_maintenance)["messages"]), 1)
        self.assertEqual(read_messages(ticket_id=ticket.pk, actor=self.student)["peer"]["id"], self.other_maintenance.pk)
        self.send(ticket, actor=self.other_maintenance)

    def test_reporter_keeps_history_without_stale_peer_after_worker_removed(self):
        ticket = self.assigned()
        self.send(ticket)
        transfer_ticket(ticket_id=ticket.pk, actor=self.admin, worker=None,
                        reason="等待重新分派", version=ticket.repair_version)
        history = read_messages(ticket_id=ticket.pk, actor=self.student)
        self.assertIsNone(history["peer"])
        self.assertFalse(history["can_send"])
        self.assertEqual(len(history["messages"]), 1)

    def test_terminal_read_only_and_cancellation_freeze(self):
        ticket = self.assigned()
        self.send(ticket)
        application = submit_cancellation(ticket=ticket, actor=self.student)
        self.assertFalse(read_messages(ticket_id=ticket.pk, actor=self.student)["can_send"])
        with self.assertRaises(ValidationError): self.send(ticket)
        review_cancellation(application=application, actor=self.admin, decision="rejected", reason="继续维修")
        self.send(ticket)
        for state in ("pending_confirmation", "completed", "cancelled"):
            Ticket.objects.filter(pk=ticket.pk).update(status=state)
            data = read_messages(ticket_id=ticket.pk, actor=self.maintenance)
            self.assertEqual(data["can_send"], state == "pending_confirmation")
            if state != "pending_confirmation":
                with self.assertRaises(ValidationError): self.send(ticket)
        # Rejected tickets cannot have an assignee under the existing state constraint.
        Ticket.objects.filter(pk=ticket.pk).update(status="rejected", current_assignee=None)
        with self.assertRaises(PermissionDenied): read_messages(ticket_id=ticket.pk, actor=self.student)

    def test_cursor_pagination_history_and_no_shared_cache(self):
        ticket = self.assigned()
        ChatMessage.objects.bulk_create([ChatMessage(ticket=ticket, sender=self.student, content=str(i), client_id=uuid4()) for i in range(105)])
        first = read_messages(ticket_id=ticket.pk, actor=self.student)
        self.assertEqual(len(first["messages"]), 100)
        self.assertTrue(first["has_more"])
        second = read_messages(ticket_id=ticket.pk, actor=self.student, after=first["messages"][-1]["id"])
        self.assertEqual(len(second["messages"]), 5)
        self.assertFalse(second["has_more"])

    def test_event_failure_rolls_back_message(self):
        ticket = self.assigned()
        with patch("chat.services.notify_chat_message", side_effect=RuntimeError):
            with self.assertRaises(ValidationError): self.send(ticket)
        self.assertFalse(ChatMessage.objects.exists())
        self.assertFalse(NotificationEvent.objects.filter(kind='chat').exists())

    def test_http_identity_csrf_methods_and_visibility(self):
        ticket = self.assigned()
        url = reverse("chat:messages", args=[ticket.pk])
        self.client.force_login(self.student)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        for cursor in ("-1", "bad", "1" * 20):
            self.assertEqual(self.client.get(url, {"after": cursor}).status_code, 400)
        payload = {"content": "<script>window.chatXss=1</script>", "client_id": str(uuid4())}
        for field in ("sender", "ticket", "status"):
            self.assertEqual(self.client.post(url, {**payload, field: "completed"}).status_code, 403)
        self.assertEqual(self.client.post(url, payload).status_code, 201)
        self.assertEqual(self.client.post(url, payload).status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.student)
        self.assertEqual(csrf.post(url, payload).status_code, 403)
        self.assertContains(self.client.get(reverse("tickets:detail", args=[ticket.pk])), 'id="ticket-chat"')
        self.assertContains(self.client.get(reverse("tickets:detail", args=[ticket.pk])), 'id="chat-dialog"')
        for actor in (self.admin, self.teacher):
            self.client.force_login(actor)
            self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admin)
        self.assertNotContains(self.client.get(reverse("tickets:detail", args=[ticket.pk])), 'id="ticket-chat"')


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ChatConcurrencyTests(TransactionTestCase, TicketFixtureMixin):
    def setUp(self):
        super().setUp()
        TicketFixtureMixin.setUpTestData.__func__(type(self))
        self.ticket = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance)

    def race(self, first, second):
        barrier = Barrier(2)
        def run(action):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                action()
                return True
            except (ValidationError, PermissionDenied):
                return False
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, (first, second)))

    def test_duplicate_concurrent_send_has_one_message_and_event(self):
        key = uuid4()
        action = lambda: send_message(ticket_id=self.ticket.pk, actor=self.student, content="hello", client_id=key)
        self.assertEqual(self.race(action, action), [True, True])
        self.assertEqual(ChatMessage.objects.count(), 1)
        self.assertEqual(NotificationEvent.objects.filter(kind='chat').count(), 1)

    def test_transfer_and_send_serialize_on_same_ticket(self):
        send = lambda: send_message(ticket_id=self.ticket.pk, actor=self.maintenance, content="hello", client_id=uuid4())
        transfer = lambda: transfer_ticket(ticket_id=self.ticket.pk, actor=self.admin, worker=self.other_maintenance,
                                          reason="换班", version=self.ticket.repair_version)
        result = self.race(send, transfer)
        self.assertTrue(result[1])
        self.assertEqual(ChatMessage.objects.count(), int(result[0]))
        with self.assertRaises(PermissionDenied): send()
