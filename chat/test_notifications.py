from unittest.mock import patch
from uuid import uuid4

from django.db import DatabaseError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from notifications.events import notify_chat_message
from notifications.models import Notification, NotificationEvent
from tickets.services import accept_and_assign_ticket
from tickets.tests import TicketFixtureMixin
from tickets.transfer_services import transfer_ticket
from .models import ChatMessage, LegacyChatNotificationEvent


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ChatNotificationIntegrationTests(TicketFixtureMixin, TestCase):
    def setUp(self):
        self.ticket = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance)
        self.url = reverse("chat:messages", args=[self.ticket.pk])

    def post(self, actor, **kwargs):
        self.client.force_login(actor)
        payload = {"content": "private chat body", "client_id": str(uuid4())}
        payload.update(kwargs)
        return self.client.post(self.url, payload)

    def delivery(self, response):
        message = ChatMessage.objects.get(pk=response.json()["message"]["id"])
        return Notification.objects.get(event__event_key=f"chat.chatmessage:{message.pk}")

    def test_real_http_both_directions_notify_other_party_without_private_body(self):
        for sender, recipient in ((self.student, self.maintenance), (self.maintenance, self.student)):
            response = self.post(sender)
            self.assertEqual(response.status_code, 201)
            notice = self.delivery(response)
            self.assertEqual(notice.recipient_id, recipient.pk)
            self.client.force_login(recipient)
            self.assertContains(self.client.get(reverse("notifications:list")), "收到新的工单消息")
            self.assertNotContains(self.client.get(reverse("notifications:list")), "private chat body")
            self.assertEqual(self.client.get(reverse("notifications:detail", args=[notice.pk])).status_code, 200)
            self.assertRedirects(self.client.get(reverse("notifications:open", args=[notice.pk])),
                                 reverse("tickets:detail", args=[self.ticket.pk]))
        self.assertEqual(Notification.objects.filter(event__kind="chat").count(), 2)
        self.assertFalse(LegacyChatNotificationEvent.objects.exists())

    def test_request_retries_and_repeated_adapter_do_not_duplicate_or_expand_recipient(self):
        key = str(uuid4())
        response = self.post(self.student, client_id=key)
        notice = self.delivery(response)
        repeat = self.post(self.student, client_id=key)
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(response.json(), repeat.json())
        transfer_ticket(ticket_id=self.ticket.pk, actor=self.admin, worker=self.other_maintenance,
                        reason="换班", version=self.ticket.repair_version)
        with transaction.atomic():
            notify_chat_message(ChatMessage.objects.get(pk=response.json()["message"]["id"]))
        self.assertEqual(ChatMessage.objects.count(), 1)
        self.assertEqual(NotificationEvent.objects.filter(kind="chat").count(), 1)
        self.assertEqual(Notification.objects.filter(event__kind="chat").count(), 1)
        notice.refresh_from_db()
        self.assertEqual(notice.recipient_id, self.maintenance.pk)

    def test_actual_notification_database_failure_rolls_back_http_message_and_retry_recovers(self):
        key = str(uuid4())
        with patch("notifications.services.Notification.objects.bulk_create", side_effect=DatabaseError("test failure")):
            response = self.post(self.student, client_id=key)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ChatMessage.objects.exists())
        self.assertFalse(NotificationEvent.objects.filter(kind="chat").exists())
        self.assertFalse(Notification.objects.filter(event__kind="chat").exists())
        self.assertEqual(self.post(self.student, client_id=key).status_code, 201)
        self.assertEqual(Notification.objects.filter(event__kind="chat").count(), 1)

    def test_old_worker_notification_cannot_open_chat_after_real_transfer(self):
        notice = self.delivery(self.post(self.student))
        transfer_ticket(ticket_id=self.ticket.pk, actor=self.admin, worker=self.other_maintenance,
                        reason="换班", version=self.ticket.repair_version)
        self.client.force_login(self.maintenance)
        for endpoint in ("detail", "open"):
            self.assertEqual(self.client.get(reverse(f"notifications:{endpoint}", args=[notice.pk])).status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.post(self.maintenance).status_code, 403)
        self.assertEqual(self.post(self.student).status_code, 201)
        latest = Notification.objects.filter(event__kind="chat").first()
        self.assertEqual(latest.recipient_id, self.other_maintenance.pk)
        self.client.force_login(self.other_maintenance)
        self.assertEqual(self.client.get(self.url).status_code, 200)
