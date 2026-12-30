from unittest.mock import patch

from django.db import DatabaseError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from tickets.models import Ticket
from tickets.tests import TicketFixtureMixin
from .models import Notification, NotificationEvent
from .services import deliver


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class NotificationTests(TicketFixtureMixin, TestCase):
    def test_business_event_only_creates_in_app_notifications(self):
        from django.core import mail
        from django.core.management import get_commands

        self.client.force_login(self.student)
        with patch("django.core.mail.backends.smtp.EmailBackend.send_messages") as smtp:
            event, _ = self.event()
        smtp.assert_not_called()
        self.assertFalse(getattr(mail, "outbox", []))
        self.assertTrue(Notification.objects.filter(event=event, recipient=self.student).exists())
        response = self.client.get(reverse("notifications:list"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "邮件通知设置")
        self.assertEqual(self.client.get("/notifications/preferences/").status_code, 404)
        self.assertEqual(self.client.post("/notifications/preferences/", {}).status_code, 404)
        self.assertNotIn("send_notification_deliveries", get_commands())

    def event(self, recipient=None, key="test:1"):
        ticket = self.create_valid_ticket()
        event = deliver(event_key=key, kind="result", recipient_ids=[(recipient or self.student).pk],
                        actor_id=self.admin.pk, ticket_id=ticket.pk)
        return event, event.deliveries.get()

    def test_idempotent_delivery_freezes_original_recipients(self):
        event, notification = self.event()
        replay = deliver(event_key=event.event_key, kind="result", recipient_ids=[self.teacher.pk])
        self.assertEqual(event.pk, replay.pk)
        self.assertEqual(list(event.deliveries.values_list("recipient_id", flat=True)), [self.student.pk])

    def test_rollback_and_persistence_failure_leave_no_ghost_event(self):
        ticket = self.create_valid_ticket()
        with self.assertRaises(ValueError), transaction.atomic():
            deliver(event_key="rollback", kind="result", recipient_ids=[self.student.pk], ticket_id=ticket.pk)
            raise ValueError("rollback business")
        self.assertFalse(NotificationEvent.objects.exists())
        with patch.object(Notification.objects, "bulk_create", side_effect=DatabaseError("offline")):
            with self.assertLogs("operations", level="ERROR") as logs, self.assertRaises(DatabaseError):
                self.event()
        self.assertIn("notification_persist_failed", str(logs.output))
        self.assertFalse(NotificationEvent.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_owner_only_list_count_read_and_persistence_across_login(self):
        event, notification = self.event()
        self.client.force_login(self.student)
        self.assertContains(self.client.get(reverse("notifications:list")), "维修结果待确认")
        self.assertEqual(self.client.get(reverse("notifications:unread_count")).json(), {"unread_count": 1})
        self.assertEqual(self.client.get(reverse("notifications:read", args=[notification.pk])).status_code, 405)
        self.assertEqual(self.client.get(reverse("notifications:detail", args=[notification.pk])).status_code, 200)
        notification.refresh_from_db()
        self.assertIsNone(notification.read_at)
        before_status = event.ticket.status
        self.client.post(reverse("notifications:read", args=[notification.pk]))
        notification.refresh_from_db()
        first_read = notification.read_at
        self.client.post(reverse("notifications:read", args=[notification.pk]))
        notification.refresh_from_db()
        self.assertEqual(notification.read_at, first_read)
        self.client.logout()
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse("notifications:unread_count")).json(), {"unread_count": 0})
        self.assertContains(self.client.get(reverse("notifications:list")), "已读")
        event.ticket.refresh_from_db()
        self.assertEqual(event.ticket.status, before_status)
        self.client.force_login(self.teacher)
        for endpoint in ("detail", "open", "read"):
            method = self.client.post if endpoint == "read" else self.client.get
            self.assertEqual(method(reverse(f"notifications:{endpoint}", args=[notification.pk])).status_code, 404)

    def test_lost_ticket_access_denies_detail_and_jump_and_keeps_summary_private(self):
        event, notification = self.event(recipient=self.maintenance)
        Ticket.objects.filter(pk=event.ticket_id).update(status="pending_work", current_assignee=self.maintenance)
        self.client.force_login(self.maintenance)
        url = reverse("notifications:open", args=[notification.pk])
        self.assertRedirects(self.client.get(url), reverse("tickets:detail", args=[event.ticket_id]))
        Ticket.objects.filter(pk=event.ticket_id).update(current_assignee=self.other_maintenance)
        for endpoint in ("detail", "open"):
            self.assertEqual(self.client.get(reverse(f"notifications:{endpoint}", args=[notification.pk])).status_code, 403)
        response = self.client.get(reverse("notifications:list"))
        self.assertContains(response, "维修结果待确认")
        self.assertNotContains(response, event.ticket.title)
        self.assertNotContains(response, event.ticket.description)

    def test_inactive_sessions_and_csrf_requests_are_rejected(self):
        event, notification = self.event()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.student)
        self.assertEqual(client.post(reverse("notifications:read", args=[notification.pk])).status_code, 403)
        from accounts.models import User
        User.objects.filter(pk=self.student.pk).update(is_active=False)
        self.assertEqual(client.get(reverse("notifications:list")).status_code, 403)
