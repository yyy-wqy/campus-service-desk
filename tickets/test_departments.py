from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from chat.services import read_messages, send_message
from locations.models import MaintenanceDepartment
from notifications.models import Notification, NotificationEvent

from .cancellations import review_cancellation, submit_cancellation
from .models import Ticket
from .repair_services import RepairConflict, start_repair
from .services import TicketOperationFailed, accept_and_assign_ticket
from .test_photos import image_upload
from .tests import TicketFixtureMixin
from .transfer_services import assign_queued_ticket, transfer_ticket


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DepartmentWorkflowTests(TicketFixtureMixin, TestCase):
    def setUp(self):
        self.second_department = MaintenanceDepartment.objects.create(name="家具维修")
        self.second_department.members.add(self.other_maintenance)

    def accept(self, ticket, worker=None, department=None):
        return accept_and_assign_ticket(
            ticket=ticket, actor=self.admin, worker=worker,
            department=department or self.department, version=ticket.repair_version,
        )

    def transfer(self, ticket, worker=None):
        return transfer_ticket(
            ticket_id=ticket.pk, actor=self.admin, worker=worker,
            department=self.second_department, reason="调整承办安排", version=ticket.repair_version,
        )

    def assign(self, ticket, worker):
        return assign_queued_ticket(
            ticket_id=ticket.pk, actor=self.admin, worker=worker, version=ticket.repair_version,
        )

    def test_management_and_suggestion_through_normal_pages(self):
        create = reverse("locations:department_create")
        edit_category = reverse("locations:category_edit", args=[self.teacher_category.pk])
        self.client.force_login(self.student)
        self.assertEqual(self.client.post(create, {"name": "设备维修"}).status_code, 403)
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.post(create, {
            "name": "设备维修", "is_active": "on", "members": [self.maintenance.pk],
        }), reverse("locations:manage"))
        department = MaintenanceDepartment.objects.get(name="设备维修")
        self.assertEqual(list(department.members.all()), [self.maintenance])
        self.assertRedirects(self.client.post(edit_category, {
            "name": self.teacher_category.name, "is_active": "on", "is_teacher_only": "on",
            "suggested_department": department.pk,
        }), reverse("locations:manage"))
        ticket = self.create_valid_ticket(reporter=self.teacher, fault_category=self.teacher_category)
        detail = self.client.get(reverse("tickets:detail", args=[ticket.pk]))
        self.assertEqual(detail.context["assignment_form"]["department"].value(), department.pk)
        self.assertContains(detail, "data-departments=")
        edit_department = reverse("locations:department_edit", args=[department.pk])
        self.assertRedirects(self.client.post(edit_department, {
            "name": department.name, "members": [self.maintenance.pk, self.other_maintenance.pk],
        }), reverse("locations:manage"))
        department.refresh_from_db()
        self.assertFalse(department.is_active)
        self.assertEqual(department.members.count(), 2)
        self.assertIsNone(self.client.get(reverse("tickets:detail", args=[ticket.pk]))
                          .context["assignment_form"]["department"].value())

    def test_intake_queue_and_manual_assignment_with_cancellation_and_version(self):
        original = self.create_valid_ticket()
        self.client.force_login(self.admin)
        detail_url = reverse("tickets:detail", args=[original.pk])
        response = self.client.post(reverse("tickets:accept", args=[original.pk]), {
            "department": self.department.pk, "worker": "", "version": original.repair_version,
        })
        self.assertRedirects(response, detail_url)
        original.refresh_from_db()
        self.assertTrue(original.awaiting_assignment)
        self.assertEqual(original.department, self.department)
        self.assertEqual(original.repair_version, 1)
        self.assertEqual(original.history.filter(event_type="assigned").count(), 0)
        self.assertEqual(NotificationEvent.objects.filter(ticket=original, kind="accepted").count(), 1)
        with self.assertRaises(PermissionDenied):
            start_repair(ticket_id=original.pk, actor=self.maintenance, version=original.repair_version)
        with self.assertRaises(RepairConflict):
            self.accept(original)

        application = submit_cancellation(ticket=original, actor=self.student)
        original.refresh_from_db()
        with self.assertRaises(RepairConflict):
            self.assign(original, self.maintenance)
        with self.assertRaises(RepairConflict):
            self.transfer(original, self.other_maintenance)
        review_cancellation(application=application, actor=self.admin, decision="rejected", reason="继续维修")
        with self.assertRaises(RepairConflict):
            self.assign(original, self.maintenance)
        original.refresh_from_db()
        self.assertRedirects(self.client.post(reverse("tickets:assign_queued", args=[original.pk]), {
            "worker": self.maintenance.pk, "version": original.repair_version,
        }), detail_url)
        original.refresh_from_db()
        self.assertFalse(original.awaiting_assignment)
        self.assertEqual(original.current_assignee, self.maintenance)
        self.assertEqual(original.history.filter(event_type="assigned").count(), 1)
        self.assertEqual(NotificationEvent.objects.filter(ticket=original, kind="assigned").count(), 1)

    def test_cross_department_transfer_revokes_old_urls_and_preserves_reporter_history(self):
        with TemporaryDirectory() as directory, self.settings(PRIVATE_DOCUMENT_ROOT=Path(directory)):
            ticket = self.accept(self.create_valid_ticket(photos=[image_upload()]), self.maintenance)
            send_message(ticket_id=ticket.pk, actor=self.student, content="原沟通记录", client_id=uuid4())
            notification = Notification.objects.get(recipient=self.maintenance, event__kind="assigned")
            photo = ticket.photos.get()
            detail = reverse("tickets:detail", args=[ticket.pk])
            chat = reverse("chat:messages", args=[ticket.pk])
            image = reverse("tickets:photo_read", args=[photo.pk])
            self.client.force_login(self.other_maintenance)  # Also a member of the original department.
            self.assertEqual(self.client.get(detail).status_code, 404)
            history = read_messages(ticket_id=ticket.pk, actor=self.student)
            self.assertEqual(history["messages"][0]["content"], "原沟通记录")
            self.client.force_login(self.admin)
            self.assertEqual(self.client.get(chat).status_code, 403)
            self.assertRedirects(self.client.post(reverse("tickets:transfer", args=[ticket.pk]), {
                "department": self.second_department.pk, "worker": self.other_maintenance.pk,
                "reason": "家具部门接手", "version": ticket.repair_version,
            }), detail)
            ticket.refresh_from_db()
            self.assertEqual((ticket.department, ticket.current_assignee),
                             (self.second_department, self.other_maintenance))
            event = ticket.history.get(event_type="transferred")
            self.assertEqual(event.actor, self.admin)
            self.assertEqual(
                (event.metadata["previous_department_id"], event.metadata["department_id"],
                 event.metadata["previous_assignee_id"], event.metadata["assignee_id"]),
                (self.department.pk, self.second_department.pk, self.maintenance.pk, self.other_maintenance.pk),
            )
            self.assertEqual(event.metadata["reason"], "家具部门接手")
            self.client.force_login(self.maintenance)
            for url in (detail, image, chat, reverse("notifications:open", args=[notification.pk])):
                self.assertIn(self.client.get(url).status_code, (403, 404), url)
            self.client.force_login(self.student)
            self.assertContains(self.client.get(detail), "家具维修")
            self.assertEqual(self.client.get(chat).status_code, 200)
            self.assertEqual(ticket.building_name_snapshot, self.teaching_building.name)

    def test_transfer_to_queue_keeps_reporter_chat_history_and_approval_can_cancel_without_worker(self):
        ticket = self.accept(self.create_valid_ticket(), self.maintenance)
        send_message(ticket_id=ticket.pk, actor=self.student, content="保留的沟通", client_id=uuid4())
        ticket = self.transfer(ticket)
        self.assertTrue(ticket.awaiting_assignment)
        with self.assertRaises(PermissionDenied):
            read_messages(ticket_id=ticket.pk, actor=self.maintenance)
        messages = read_messages(ticket_id=ticket.pk, actor=self.student)
        self.assertFalse(messages["can_send"])
        self.assertEqual(messages["messages"][0]["content"], "保留的沟通")
        application = submit_cancellation(ticket=ticket, actor=self.student)
        review_cancellation(application=application, actor=self.admin, decision="approved")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.CANCELLED)
        self.assertIsNone(ticket.current_assignee_id)
        self.assertEqual(ticket.department, self.second_department)

    def test_disabled_department_membership_and_in_progress_gates_use_current_data(self):
        queued = self.accept(self.create_valid_ticket(), department=self.second_department)
        with self.assertRaises(ValidationError):
            self.assign(queued, self.maintenance)
        self.second_department.members.remove(self.other_maintenance)
        with self.assertRaises(ValidationError):
            self.assign(queued, self.other_maintenance)
        self.second_department.members.add(self.other_maintenance)
        active = self.accept(self.create_valid_ticket(), self.maintenance)
        active = start_repair(ticket_id=active.pk, actor=self.maintenance, version=active.repair_version)
        with self.assertRaises(ValidationError):
            self.transfer(active)
        MaintenanceDepartment.objects.filter(pk=self.second_department.pk).update(is_active=False)
        with self.assertRaises(ValidationError):
            self.accept(self.create_valid_ticket(), department=self.second_department)
        with self.assertRaises(ValidationError):
            self.assign(queued, self.other_maintenance)
        with self.assertRaises(ValidationError):
            self.transfer(active, self.other_maintenance)
        active.refresh_from_db()
        self.assertEqual((active.status, active.current_assignee),
                         (Ticket.Status.IN_PROGRESS, self.maintenance))

    def test_department_filter_and_statistics_keep_name_snapshots(self):
        first = self.accept(self.create_valid_ticket(title="水电队列"))
        self.accept(self.create_valid_ticket(title="家具队列"), department=self.second_department)
        self.create_valid_ticket(title="尚未受理")
        first.department.name = "电气组"
        first.department.is_active = False
        first.department.save()
        self.client.force_login(self.admin)
        output = self.client.get(reverse("tickets:manage"), {"department": self.department.pk})
        self.assertEqual([ticket.pk for ticket in output.context["tickets"]], [first.pk])
        self.assertContains(output, "水电维修")
        stats = self.client.get(reverse("core:statistics"), {"department": self.department.pk})
        self.assertEqual(stats.context["statistics"]["total"], 1)
        self.assertEqual(stats.context["statistics"]["departments"][0]["name"], "水电维修")
        unassigned = self.client.get(reverse("tickets:manage"), {"department": "unassigned"})
        self.assertEqual([ticket.title for ticket in unassigned.context["tickets"]], ["尚未受理"])

    def test_legacy_worker_can_continue_and_department_backfill_is_audited(self):
        ticket = self.accept(self.create_valid_ticket(), self.maintenance)
        Ticket.objects.filter(pk=ticket.pk).update(department=None, department_name_snapshot="")
        ticket = start_repair(ticket_id=ticket.pk, actor=self.maintenance, version=ticket.repair_version)
        updated = transfer_ticket(
            ticket_id=ticket.pk, actor=self.admin, worker=self.maintenance,
            department=self.department, reason="补录旧工单", version=ticket.repair_version,
        )
        self.assertEqual(updated.status, Ticket.Status.IN_PROGRESS)
        self.assertEqual(updated.department, self.department)
        self.assertIsNone(updated.history.get(event_type="transferred").metadata["previous_department_id"])

    def test_notification_failure_rolls_back_transfer_history_and_allocation(self):
        ticket = self.accept(self.create_valid_ticket(), self.maintenance)
        old_version = ticket.repair_version
        with patch("notifications.events.deliver", side_effect=RuntimeError("写入失败")):
            with self.assertRaises(TicketOperationFailed):
                self.transfer(ticket, self.other_maintenance)
        ticket.refresh_from_db()
        self.assertEqual((ticket.department, ticket.current_assignee, ticket.repair_version),
                         (self.department, self.maintenance, old_version))
        self.assertFalse(ticket.history.filter(event_type="transferred").exists())
        self.assertFalse(NotificationEvent.objects.filter(ticket=ticket, kind="transferred").exists())


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class QueueAssignmentConcurrencyTests(TicketFixtureMixin, TransactionTestCase):
    def test_only_one_assignment_and_notification_commit(self):
        TicketFixtureMixin.setUpTestData.__func__(type(self))
        ticket = accept_and_assign_ticket(
            ticket=self.create_valid_ticket(), actor=self.admin, worker=None, department=self.department,
        )
        barrier = Barrier(2)

        def assign(worker):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                assign_queued_ticket(ticket_id=ticket.pk, actor=self.admin, worker=worker, version=ticket.repair_version)
            except ValidationError:
                return False
            finally:
                close_old_connections()
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcome = list(pool.map(assign, [self.maintenance, self.other_maintenance]))
        self.assertEqual(sorted(outcome), [False, True])
        self.assertEqual(ticket.history.filter(event_type="assigned").count(), 1)
        self.assertEqual(NotificationEvent.objects.filter(ticket=ticket, kind="assigned").count(), 1)
