from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as utc
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from tickets.cancellations import submit_cancellation
from tickets.models import Ticket
from tickets.repair_services import confirm_repair_result, start_repair, submit_repair_result
from tickets.services import accept_and_assign_ticket
from tickets.tests import TicketFixtureMixin
from .confirmation_reminders import run_due_reminders, send_if_due
from .models import ConfirmationReminder, Notification, NotificationEvent


START = datetime(2026, 12, 1, 0, tzinfo=utc.utc)
FAST_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


def at_hours(hours):
    return patch("django.utils.timezone.now", return_value=START + timedelta(hours=hours))


class ReminderFixture(TicketFixtureMixin):
    def awaiting_confirmation(self, hours=0):
        with at_hours(hours):
            ticket = accept_and_assign_ticket(
                ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance,
            )
            ticket = start_repair(ticket_id=ticket.pk, actor=self.maintenance, version=ticket.repair_version)
            return submit_repair_result(ticket_id=ticket.pk, actor=self.maintenance,
                                        version=ticket.repair_version, content="第一轮已检修")

    def confirm(self, ticket, decision, hours):
        with at_hours(hours):
            return confirm_repair_result(
                ticket_id=ticket.pk, actor=self.student, version=ticket.repair_version,
                result_id=ticket.repair_results.latest("round_number").pk,
                decision=decision, reason="故障仍存在" if decision == "unresolved" else "",
            )

    def run_at(self, hours):
        with at_hours(hours):
            return run_due_reminders()


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class ConfirmationReminderTests(ReminderFixture, TestCase):
    def test_48_hour_boundaries_and_maximum_three_preserve_ticket_state(self):
        ticket = self.awaiting_confirmation()
        initial_version, initial_update = ticket.repair_version, ticket.updated_at
        result = ticket.repair_results.get()
        for hour, expected in ((47.99, 0), (48, 1), (48, 0), (95.99, 0), (96, 1), (143.99, 0), (144, 1), (400, 0)):
            with self.subTest(hour=hour):
                self.assertEqual(self.run_at(hour), (expected, 0))

        reminders = list(result.reminders.order_by("sequence"))
        self.assertEqual([item.sequence for item in reminders], [1, 2, 3])
        self.assertEqual([item.sent_at for item in reminders], [START + timedelta(hours=h) for h in (48, 96, 144)])
        self.assertEqual(set(Notification.objects.filter(event__kind="confirmation_reminder")
                             .values_list("recipient_id", flat=True)), {self.student.pk})
        self.assertEqual(Notification.objects.filter(event__kind="confirmation_reminder").count(), 3)
        self.client.force_login(self.student)
        self.assertContains(self.client.get(reverse("notifications:list")), "请确认维修结果", count=3)
        notice = reminders[0].event.deliveries.get()
        self.assertRedirects(self.client.get(reverse("notifications:open", args=[notice.pk])),
                             reverse("tickets:detail", args=[ticket.pk]))
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.PENDING_CONFIRMATION)
        self.assertEqual((ticket.repair_version, ticket.updated_at), (initial_version, initial_update))

    def test_late_run_sends_one_and_spaces_later_reminders_from_actual_send(self):
        self.awaiting_confirmation()
        for hour, expected in ((151, 1), (151, 0), (198.99, 0), (199, 1), (247, 1), (430, 0)):
            self.assertEqual(self.run_at(hour), (expected, 0))

    def test_returned_round_stops_and_new_result_starts_own_clock(self):
        ticket = self.awaiting_confirmation()
        old_result = ticket.repair_results.get()
        self.assertEqual(self.run_at(48), (1, 0))
        ticket = self.confirm(ticket, "unresolved", hours=49)
        self.assertEqual(self.run_at(96), (0, 0))
        with at_hours(100):
            ticket = submit_repair_result(ticket_id=ticket.pk, actor=self.maintenance,
                                         version=ticket.repair_version, content="第二轮已检修")
        with at_hours(148):
            self.assertFalse(send_if_due(ticket.pk, old_result.pk))
        self.assertEqual(self.run_at(147.99), (0, 0))
        self.assertEqual(self.run_at(148), (1, 0))
        self.confirm(ticket, "resolved", hours=149)
        self.assertEqual(self.run_at(196), (0, 0))
        self.assertEqual(list(ConfirmationReminder.objects.order_by("pk")
                              .values_list("result__round_number", "sequence")), [(1, 1), (2, 1)])

    def test_cancelled_and_missing_rounds_are_never_reminded(self):
        ticket = self.awaiting_confirmation()
        old_result = ticket.repair_results.get()
        ticket = self.confirm(ticket, "unresolved", hours=1)
        from tickets.cancellations import review_cancellation
        application = submit_cancellation(ticket=ticket, actor=self.student)
        review_cancellation(application=application, actor=self.admin, decision="approved")
        missing_round = self.awaiting_confirmation()
        # Represent an incomplete historical record without deleting protected history.
        other = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance)
        Ticket.objects.filter(pk=other.pk).update(status=Ticket.Status.PENDING_CONFIRMATION)
        with at_hours(150):
            self.assertFalse(send_if_due(ticket.pk, old_result.pk))
            self.assertEqual(run_due_reminders(), (1, 0))
        self.assertEqual(ConfirmationReminder.objects.get().result.ticket_id, missing_round.pk)

    def test_admin_overdue_filter_is_strict_combines_filters_and_cannot_confirm(self):
        old = self.awaiting_confirmation(hours=-1)
        boundary = self.awaiting_confirmation(hours=0)
        fresh = self.awaiting_confirmation(hours=3)
        old_without_pending = self.awaiting_confirmation(hours=-2)
        self.confirm(old_without_pending, "resolved", hours=1)
        self.client.force_login(self.admin)
        with at_hours(48):
            response = self.client.get(reverse("tickets:manage"), {"overdue_confirmation": "on", "status": "pending_confirmation"})
        self.assertEqual([row.pk for row in response.context["tickets"]], [old.pk])
        self.assertContains(response, "本轮待确认起点：2026-12-01 07:00")
        confirm_url = reverse("tickets:repair_action", args=[old.pk, "confirm"])
        self.assertEqual(self.client.post(confirm_url, {}).status_code, 403)
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get(reverse("tickets:list")), "overdue_confirmation")
        self.assertEqual(self.client.get(reverse("tickets:manage"), {"overdue_confirmation": "on"}).status_code, 403)
        for ticket in (old, boundary, fresh):
            ticket.refresh_from_db()
            self.assertEqual(ticket.status, Ticket.Status.PENDING_CONFIRMATION)

    def test_command_logs_failure_rolls_back_and_retries_only_missing_reminder(self):
        first = self.awaiting_confirmation()
        second = self.awaiting_confirmation()
        manager = ConfirmationReminder.objects
        create = manager.create

        def fail_first(**kwargs):
            if kwargs["result"].ticket_id == first.pk:
                raise DatabaseError("notification receipt unavailable")
            return create(**kwargs)

        with at_hours(48), patch.object(manager, "create", side_effect=fail_first):
            with self.assertLogs("operations", level="ERROR") as logs, self.assertRaises(CommandError):
                call_command("send_confirmation_reminders", stdout=StringIO())
        self.assertEqual(logs.records[0].event, "confirmation_reminder_failed")
        self.assertFalse(NotificationEvent.objects.filter(kind="confirmation_reminder", ticket=first).exists())
        self.assertTrue(NotificationEvent.objects.filter(kind="confirmation_reminder", ticket=second).exists())
        out = StringIO()
        with at_hours(48):
            call_command("send_confirmation_reminders", stdout=out)
        self.assertIn("已发送 1 条，失败 0 项", out.getvalue())
        self.assertEqual(NotificationEvent.objects.filter(kind="confirmation_reminder").count(), 2)


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class ConcurrentReminderTests(ReminderFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        TicketFixtureMixin.setUpTestData.__func__(type(self))

    def race(self, left, right):
        barrier = Barrier(2, timeout=5)

        def call(operation):
            close_old_connections()
            try:
                barrier.wait()
                return operation()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(call, (left, right)))

    def test_parallel_dispatch_emits_only_one_notice(self):
        ticket = self.awaiting_confirmation()
        result_id = ticket.repair_results.get().pk
        with at_hours(48):
            outcomes = self.race(lambda: send_if_due(ticket.pk, result_id), lambda: send_if_due(ticket.pk, result_id))
        self.assertEqual(sorted(outcomes), [False, True])
        self.assertEqual(Notification.objects.filter(event__kind="confirmation_reminder").count(), 1)

    def test_dispatch_and_confirmation_follow_commit_order(self):
        for decision in ("resolved", "unresolved"):
            with self.subTest(decision=decision):
                ticket = self.awaiting_confirmation()
                result_id = ticket.repair_results.get().pk

                def confirm():
                    return confirm_repair_result(
                        ticket_id=ticket.pk, actor=self.student, version=ticket.repair_version,
                        result_id=result_id, decision=decision, reason="仍有故障" if decision == "unresolved" else "",
                    )

                with at_hours(48):
                    sent, committed = self.race(lambda: send_if_due(ticket.pk, result_id), confirm)
                expected_status = Ticket.Status.COMPLETED if decision == "resolved" else Ticket.Status.IN_PROGRESS
                self.assertEqual(committed.status, expected_status)
                self.assertEqual(ConfirmationReminder.objects.filter(result_id=result_id).count(), int(sent))
                self.assertEqual(self.run_at(150), (0, 0))
