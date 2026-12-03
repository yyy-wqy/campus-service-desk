from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import DatabaseError, close_old_connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from accounts.models import MaintenanceApplication, MaintenanceReview, TeacherReview, User
from tickets.cancellations import submit_cancellation, review_cancellation
from tickets.models import Ticket, TicketHistory
from tickets.repair_services import start_repair, add_repair_progress, submit_repair_result, confirm_repair_result
from tickets.services import accept_and_assign_ticket, TicketOperationFailed
from tickets.tests import TicketFixtureMixin
from tickets.transfer_services import transfer_ticket
from .events import publish_history
from .models import Notification, NotificationEvent
from .services import deliver


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class EventIntegrationTests(TicketFixtureMixin, TestCase):
    def assert_recipients(self, kind, expected):
        event = NotificationEvent.objects.filter(kind=kind).latest("pk")
        self.assertEqual(set(event.deliveries.values_list("recipient_id", flat=True)), {user.pk for user in expected})
        return event

    def assigned(self):
        ticket = self.create_valid_ticket()
        return accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=self.maintenance)

    def test_accept_assign_transfer_progress_result_and_unresolved_matrix(self):
        ticket = self.assigned()
        self.assert_recipients("accepted", [self.student])
        self.assert_recipients("assigned", [self.maintenance])
        ticket = transfer_ticket(ticket_id=ticket.pk, actor=self.admin, worker=self.other_maintenance,
                                 reason="private transfer reason", version=ticket.repair_version)
        transfer = self.assert_recipients("transferred", [self.student, self.maintenance, self.other_maintenance])
        ticket = start_repair(ticket_id=ticket.pk, actor=self.other_maintenance, version=ticket.repair_version)
        ticket = add_repair_progress(ticket_id=ticket.pk, actor=self.other_maintenance,
                                    version=ticket.repair_version, content="private repair content")
        self.assert_recipients("progress", [self.student])
        ticket = submit_repair_result(ticket_id=ticket.pk, actor=self.other_maintenance,
                                     version=ticket.repair_version, content="private result")
        self.assert_recipients("result", [self.student])
        ticket = confirm_repair_result(ticket_id=ticket.pk, actor=self.student, version=ticket.repair_version,
                                      result_id=ticket.repair_results.get().pk, decision="unresolved", reason="private reason")
        self.assert_recipients("unresolved", [self.other_maintenance])
        self.client.force_login(self.maintenance)
        old = transfer.deliveries.get(recipient=self.maintenance)
        self.assertEqual(self.client.get(reverse("notifications:open", args=[old.pk])).status_code, 403)
        page = self.client.get(reverse("notifications:list"))
        for secret in ("private transfer reason", "private result", ticket.title, ticket.contact_phone_snapshot):
            self.assertNotContains(page, secret)

    def test_cancellation_matrix_and_duplicate_callback(self):
        ticket = self.assigned()
        application = submit_cancellation(ticket=ticket, actor=self.student)
        event = self.assert_recipients("cancel_pending", [self.admin, self.maintenance])
        history = TicketHistory.objects.get(pk=int(event.event_key.split(":")[1]))
        before = Notification.objects.count()
        publish_history(history)
        self.assertEqual(Notification.objects.count(), before)
        review_cancellation(application=application, actor=self.admin, decision="rejected", reason="继续维修")
        self.assert_recipients("cancel_reviewed", [self.student, self.maintenance])
        application = submit_cancellation(ticket=ticket, actor=self.student)
        review_cancellation(application=application, actor=self.admin, decision="approved")
        self.assert_recipients("cancel_reviewed", [self.student, self.maintenance])

    def test_teacher_real_review_notifies_pending_user_and_login_is_restricted(self):
        User.objects.filter(pk=self.teacher.pk).update(approval_status="pending")
        self.client.force_login(self.admin)
        response = self.client.post(reverse("accounts:teacher_review", args=[self.teacher.pk]),
                                    {"result": "rejected", "reason": "核实工号"})
        self.assertEqual(response.status_code, 302)
        self.assert_recipients("review", [self.teacher])
        self.client.logout()
        response = self.client.post(reverse("accounts:login") + "?next=/tickets/", {"username": self.teacher.username, "password": "test-password"})
        self.assertRedirects(response, reverse("notifications:list"))
        self.assertEqual(self.client.get(reverse("tickets:list")).status_code, 403)
        own = Notification.objects.get(recipient=self.teacher)
        self.assertContains(self.client.get(reverse("notifications:detail", args=[own.pk])), "核实工号")
        self.assertEqual(self.client.get(reverse("accounts:teacher_review", args=[self.teacher.pk])).status_code, 403)

    def test_maintenance_review_callback_is_transactional(self):
        application = MaintenanceApplication.objects.get(worker=self.maintenance)
        with self.assertRaises(ValueError), transaction.atomic():
            MaintenanceReview.objects.create(application=application, reviewer=self.admin,
                                              version=1, result="needs_more", reason="private proof reason")
            raise ValueError("rollback")
        self.assertFalse(NotificationEvent.objects.exists())
        review = MaintenanceReview.objects.create(application=application, reviewer=self.admin,
                                                  version=1, result="needs_more", reason="补件")
        self.assert_recipients("review", [self.maintenance])
        from .events import publish_review
        publish_review(review)
        self.assertEqual(Notification.objects.filter(recipient=self.maintenance).count(), 1)

    def test_notification_failure_rolls_back_real_assignment_and_can_be_retried(self):
        ticket = self.create_valid_ticket()
        with patch.object(Notification.objects, "bulk_create", side_effect=DatabaseError("delivery unavailable")):
            with self.assertRaises(TicketOperationFailed):
                accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=self.maintenance)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "pending_acceptance")
        self.assertIsNone(ticket.current_assignee_id)
        self.assertFalse(NotificationEvent.objects.exists())
        accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=self.maintenance)
        self.assert_recipients("accepted", [self.student])
        self.assert_recipients("assigned", [self.maintenance])

    def test_disabled_admin_is_not_a_cancellation_recipient(self):
        ticket = self.assigned()
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        submit_cancellation(ticket=ticket, actor=self.student)
        self.assert_recipients("cancel_pending", [self.maintenance])


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ConcurrentNotificationTests(TransactionTestCase):
    def test_duplicate_callbacks_persist_one_recipient_delivery(self):
        user = User.objects.create_user(username="notification-owner", role="student", approval_status="approved")
        started = Barrier(2)
        def send(_):
            close_old_connections()
            try:
                started.wait(timeout=5)
                deliver(event_key="concurrent:1", kind="review", recipient_ids=[user.pk], account_id=user.pk)
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(send, range(2)))
        self.assertEqual(NotificationEvent.objects.count(), 1)
        self.assertEqual(Notification.objects.count(), 1)
