from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from locations.models import MaintenanceDepartment
from notifications.models import Notification, NotificationEvent

from .auto_dispatch import configure_dispatch, queue_state, run_dispatch, set_takeover
from .edit_forms import TicketEditForm
from .edit_services import update_report_details
from .models import DispatchRule, Ticket, TicketHistory
from .repair_services import start_repair
from .services import accept_and_assign_ticket
from .test_recommendations import RecommendationFixtureMixin
from .transfer_services import transfer_ticket


class EditDispatchFixture(RecommendationFixtureMixin):
    slot = "2099-01-02 14:00"
    new_slot = "2099-01-02 15:00"

    def setUp(self):
        super().setUp()
        self.switch = configure_dispatch(
            category_id=self.category.pk, actor=self.admin, enabled=True, expected=0,
        )
        self.ticket = self.create_valid_ticket(reporter=self.teacher, preferred_visit_time=self.slot)
        self.url = reverse("tickets:edit", args=[self.ticket.pk])
        self.detail = reverse("tickets:detail", args=[self.ticket.pk])
        self.client.force_login(self.teacher)

    def data(self, **overrides):
        return {
            "title": self.ticket.title, "description": self.ticket.description,
            "building": self.ticket.building_id, "fault_category": self.ticket.fault_category_id,
            "location_kind": "room", "room_number": self.ticket.location_detail,
            "version": self.ticket.repair_version, **overrides,
        }

    def block(self, worker, slot):
        with patch("tickets.auto_dispatch.dispatch_new_submission", side_effect=lambda ticket: ticket):
            ticket = self.create_valid_ticket(preferred_visit_time=slot)
        return accept_and_assign_ticket(
            ticket=ticket, actor=self.admin, worker=worker, selection_reason="测试预约占用",
        )

    def edit(self, **overrides):
        response = self.client.post(self.url, self.data(**overrides), follow=True)
        self.assertRedirects(response, self.detail)
        self.assertContains(response, "工单已更新，并重新校验派单及预约时段")
        self.ticket.refresh_from_db()
        return response

    def new_category(self, *, skill=None):
        department = MaintenanceDepartment.objects.create(name="设备维修")
        department.members.add(self.other_maintenance)
        self.teacher_category.suggested_department = department
        self.teacher_category.save()
        DispatchRule.objects.create(
            category=self.teacher_category, code=self.rule.code, skill=skill or self.rule.skill,
        )
        configure_dispatch(category_id=self.teacher_category.pk, actor=self.admin, enabled=True, expected=0)
        return department


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class EditDispatchTests(EditDispatchFixture, TestCase):
    def test_assigned_report_is_editable_and_valid_worker_is_retained_and_notified(self):
        self.assertContains(self.client.get(self.detail), self.url)
        self.assertContains(self.client.get(self.url), "维修开始前可以更正")
        worker = self.ticket.current_assignee
        self.edit(title="更正标题", room_number="A302")
        self.assertEqual(self.ticket.title, "更正标题")
        self.assertEqual(self.ticket.location_detail, "A302")
        self.assertEqual(self.ticket.current_assignee, worker)
        self.assertEqual(self.ticket.scheduled_visit_time, self.slot)
        self.assertEqual(self.ticket.history.filter(event_type="assigned").count(), 1)
        event = self.ticket.history.get(event_type="details_edited")
        notification = Notification.objects.get(event__event_key=f"ticket_history:{event.pk}")
        self.assertEqual(notification.recipient, worker)

    def test_new_slot_conflict_reassigns_and_notifies_old_and_new_workers(self):
        old_worker = self.ticket.current_assignee
        self.block(old_worker, self.new_slot)
        self.edit(visit_date="2099-01-02", preferred_visit_time="15:00")
        self.assertEqual(self.ticket.current_assignee, self.other_maintenance)
        self.assertEqual(self.ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(self.ticket.preferred_visit_time, self.new_slot)
        transfer = self.ticket.history.get(event_type="transferred")
        self.assertEqual(transfer.metadata["previous_assignee_id"], old_worker.pk)
        self.assertTrue(Notification.objects.filter(
            event__event_key=f"ticket_history:{transfer.pk}", recipient=old_worker,
        ).exists())
        latest_assignment = self.ticket.history.filter(event_type="assigned").last()
        self.assertTrue(Notification.objects.filter(
            event__event_key=f"ticket_history:{latest_assignment.pk}", recipient=self.other_maintenance,
        ).exists())

    def test_full_slot_preserves_edit_and_moves_to_manual_queue_then_can_edit_again(self):
        self.block(self.maintenance, self.new_slot)
        self.block(self.other_maintenance, self.new_slot)
        response = self.edit(visit_date="2099-01-02", preferred_visit_time="15:00")
        self.assertTrue(self.ticket.awaiting_assignment)
        self.assertContains(response, "均已约满")
        self.assertEqual(run_dispatch(), [])
        eligible, hold = queue_state(self.ticket)
        self.assertTrue(eligible)
        self.assertEqual(hold.outcome, "manual")
        self.edit(visit_date="2099-01-02", preferred_visit_time="15:30")
        self.assertIsNotNone(self.ticket.current_assignee_id)
        self.assertEqual(self.ticket.scheduled_visit_time, "2099-01-02 15:30")

    def test_category_change_reselects_department_and_qualified_worker(self):
        department = self.new_category()
        self.edit(fault_category=self.teacher_category.pk)
        self.assertEqual(self.ticket.department, department)
        self.assertEqual(self.ticket.current_assignee, self.other_maintenance)
        self.assertEqual(self.ticket.category_name_snapshot, self.teacher_category.name)

    def test_category_without_qualified_worker_does_not_keep_old_assignment(self):
        self.new_category(skill="未持有技能")
        self.edit(fault_category=self.teacher_category.pk)
        self.assertTrue(self.ticket.awaiting_assignment)
        self.assertEqual(self.ticket.dispatch_records.last().outcome, "manual")

    def test_expired_qualification_is_rechecked_even_on_description_edit(self):
        material = self.materials[self.ticket.current_assignee_id]
        material.expires_on = timezone.localdate() - timedelta(days=1)
        material.save()
        self.edit(description="补充现场现象")
        self.assertEqual(self.ticket.current_assignee, self.other_maintenance)

    def test_disabled_switch_removes_conflicting_assignment_without_auto_replacement(self):
        self.block(self.ticket.current_assignee, self.new_slot)
        configure_dispatch(category_id=self.category.pk, actor=self.admin, enabled=False, expected=self.switch.pk)
        response = self.edit(visit_date="2099-01-02", preferred_visit_time="15:00")
        self.assertTrue(self.ticket.awaiting_assignment)
        self.assertContains(response, "尚未启用自动派单")
        self.assertEqual(queue_state(self.ticket), (True, None))

    def test_missing_target_department_returns_to_acceptance_and_clears_worker(self):
        self.teacher_category.suggested_department = None
        self.teacher_category.save()
        response = self.edit(fault_category=self.teacher_category.pk)
        self.assertEqual(self.ticket.status, Ticket.Status.PENDING_ACCEPTANCE)
        self.assertIsNone(self.ticket.current_assignee_id)
        self.assertIsNone(self.ticket.department_id)
        self.assertContains(response, "未找到可用的承办部门")

    def test_pending_acceptance_edit_can_trigger_enabled_auto_dispatch(self):
        with patch("tickets.auto_dispatch.dispatch_new_submission", side_effect=lambda ticket: ticket):
            self.ticket = self.create_valid_ticket(reporter=self.teacher, preferred_visit_time=self.new_slot)
        self.url = reverse("tickets:edit", args=[self.ticket.pk])
        self.detail = reverse("tickets:detail", args=[self.ticket.pk])
        self.edit(title="待受理工单更正")
        self.assertEqual(self.ticket.status, Ticket.Status.PENDING_WORK)
        self.assertIsNotNone(self.ticket.current_assignee_id)

    def test_student_can_edit_assigned_report_without_overriding_workflow_fields(self):
        self.ticket = self.create_valid_ticket(preferred_visit_time=self.new_slot)
        self.url = reverse("tickets:edit", args=[self.ticket.pk])
        self.detail = reverse("tickets:detail", args=[self.ticket.pk])
        self.client.force_login(self.student)
        worker = self.ticket.current_assignee
        self.edit(title="学生更正", status="completed", current_assignee=self.admin.pk,
                  department=999999, reporter=self.teacher.pk)
        self.assertEqual(self.ticket.current_assignee, worker)
        self.assertEqual(self.ticket.status, Ticket.Status.PENDING_WORK)
        self.assertEqual(self.ticket.reporter, self.student)
        self.assertEqual(self.ticket.department, self.department)

    def test_revoked_dispatch_authorization_preserves_edit_for_manual_handling(self):
        self.block(self.ticket.current_assignee, self.new_slot)
        self.admin.is_active = False
        self.admin.save()
        self.edit(visit_date="2099-01-02", preferred_visit_time="15:00")
        self.assertTrue(self.ticket.awaiting_assignment)
        self.assertIn("权限", self.ticket.dispatch_records.last().reason)

    def test_manual_takeover_survives_category_and_time_edit_until_admin_releases(self):
        self.block(self.maintenance, self.new_slot)
        self.block(self.other_maintenance, self.new_slot)
        self.edit(visit_date="2099-01-02", preferred_visit_time="15:00")
        set_takeover(ticket_id=self.ticket.pk, actor=self.admin, version=self.ticket.repair_version, takeover=False)
        self.ticket.refresh_from_db()
        set_takeover(ticket_id=self.ticket.pk, actor=self.admin, version=self.ticket.repair_version, takeover=True)
        self.ticket.refresh_from_db()
        self.new_category()
        self.edit(fault_category=self.teacher_category.pk, visit_date="2099-01-02", preferred_visit_time="16:00")
        self.assertTrue(self.ticket.awaiting_assignment)
        self.assertEqual(queue_state(self.ticket)[1].outcome, "takeover")
        self.assertEqual(run_dispatch(), [])
        set_takeover(ticket_id=self.ticket.pk, actor=self.admin, version=self.ticket.repair_version, takeover=False)
        run_dispatch()
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.current_assignee, self.other_maintenance)

    def test_manual_worker_removal_stays_manual_after_category_change(self):
        self.ticket = transfer_ticket(
            ticket_id=self.ticket.pk, actor=self.admin, worker=None,
            version=self.ticket.repair_version, reason="人工安排",
        )
        self.new_category()
        self.edit(fault_category=self.teacher_category.pk)
        self.assertEqual(queue_state(self.ticket), (False, None))
        self.assertEqual(run_dispatch(), [])
        self.assertTrue(self.ticket.awaiting_assignment)

    def test_missing_department_does_not_let_later_edits_bypass_manual_routing(self):
        self.ticket = transfer_ticket(
            ticket_id=self.ticket.pk, actor=self.admin, worker=None,
            version=self.ticket.repair_version, reason="人工安排",
        )
        self.teacher_category.suggested_department = None
        self.teacher_category.save()
        self.edit(fault_category=self.teacher_category.pk)
        self.assertTrue(self.ticket.awaiting_assignment)
        self.edit(fault_category=self.category.pk)
        self.assertTrue(self.ticket.awaiting_assignment)
        self.assertEqual(queue_state(self.ticket), (False, None))
        self.assertEqual(run_dispatch(), [])

    def test_title_edit_preserves_reschedule_and_explicit_selection_can_replace_it(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(scheduled_visit_time=self.new_slot)
        self.ticket.refresh_from_db()
        self.edit(title="只更正标题")
        self.assertEqual(self.ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(self.ticket.preferred_visit_time, self.slot)
        self.edit(visit_date="2099-01-02", preferred_visit_time="14:00")
        self.assertEqual(self.ticket.scheduled_visit_time, self.slot)
        self.edit(clear_visit_time="on")
        self.assertEqual(self.ticket.scheduled_visit_time, "")
        self.assertEqual(self.ticket.preferred_visit_time, "")

    def test_invalid_appointment_and_cancellation_leave_ticket_unchanged(self):
        version = self.ticket.repair_version
        for time in ("07:30", "14:15", "21:30"):
            with self.subTest(time=time):
                response = self.client.post(self.url, self.data(visit_date="2099-01-02", preferred_visit_time=time))
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"].errors)
        response = self.client.post(self.url, self.data(visit_date="2000-01-01", preferred_visit_time="14:00"))
        self.assertTrue(response.context["form"].errors)
        Ticket.objects.filter(pk=self.ticket.pk).update(cancellation_pending=True)
        self.assertNotContains(self.client.get(self.detail), self.url)
        self.assertRedirects(self.client.post(self.url, self.data(title="不可保存")), self.detail)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.repair_version, version)
        self.assertEqual(self.ticket.scheduled_visit_time, self.slot)

    def test_started_and_terminal_states_and_nonowners_cannot_edit(self):
        for user, status in ((self.student, 404), (self.admin, 403), (self.maintenance, 403)):
            self.client.force_login(user)
            self.assertEqual(self.client.post(self.url, self.data(title="越权修改")).status_code, status)
        self.client.force_login(self.teacher)
        for status in ("in_progress", "pending_confirmation", "completed", "cancelled", "rejected"):
            with self.subTest(status=status):
                fields = {"status": status}
                if status == "rejected":
                    fields["current_assignee"] = None
                Ticket.objects.filter(pk=self.ticket.pk).update(**fields)
                self.assertNotContains(self.client.get(self.detail), self.url)
                self.assertRedirects(self.client.post(self.url, self.data(title="不可保存")), self.detail)

    def test_notification_failure_rolls_back_edit_assignment_and_history(self):
        version = self.ticket.repair_version
        histories = self.ticket.history.count()
        events = NotificationEvent.objects.count()
        with patch("notifications.events.deliver", side_effect=DatabaseError):
            response = self.client.post(self.url, self.data(title="不会保存"))
        self.assertContains(response, "数据未发生变化")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.repair_version, version)
        self.assertEqual(self.ticket.title, "走廊灯具损坏")
        self.assertEqual(self.ticket.history.count(), histories)
        self.assertEqual(NotificationEvent.objects.count(), events)

    def test_dispatch_failure_keeps_edit_without_invalid_assignment(self):
        self.block(self.ticket.current_assignee, self.new_slot)
        with self.assertLogs("tickets.auto_dispatch", "ERROR"), patch(
            "tickets.auto_dispatch.record_recommendation", side_effect=RuntimeError,
        ):
            self.edit(visit_date="2099-01-02", preferred_visit_time="15:00")
        self.assertTrue(self.ticket.awaiting_assignment)
        self.assertEqual(self.ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(self.ticket.dispatch_records.last().outcome, "manual")


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class EditDispatchConcurrencyTests(EditDispatchFixture, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def clean_data(self, ticket, **overrides):
        form = TicketEditForm(
            self.data(version=ticket.repair_version, **overrides), ticket=ticket, reporter=ticket.reporter,
        )
        self.assertTrue(form.is_valid(), form.errors)
        return form.cleaned_data

    def race(self, *actions):
        barrier = Barrier(len(actions))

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

        with ThreadPoolExecutor(max_workers=len(actions)) as pool:
            return list(pool.map(run, actions))

    def test_edit_racing_start_commits_only_one_action(self):
        data = self.clean_data(self.ticket, title="并发更正")
        results = self.race(
            lambda: update_report_details(ticket_id=self.ticket.pk, actor=self.teacher, details=data),
            lambda: start_repair(ticket_id=self.ticket.pk, actor=self.ticket.current_assignee,
                                 version=self.ticket.repair_version),
        )
        self.assertEqual(sorted(results), [False, True])
        self.ticket.refresh_from_db()
        if self.ticket.status == "in_progress":
            self.assertEqual(self.ticket.title, "走廊灯具损坏")
        else:
            self.assertEqual(self.ticket.title, "并发更正")

    def test_two_edits_cannot_book_same_worker_in_same_slot(self):
        second = self.create_valid_ticket(reporter=self.student, preferred_visit_time="2099-01-02 16:00")
        # Both reports initially belong to this worker at distinct valid slots.
        Ticket.objects.filter(pk=second.pk).update(current_assignee=self.maintenance)
        second.refresh_from_db()
        payloads = [self.clean_data(ticket, visit_date="2099-01-02", preferred_visit_time="15:00")
                    for ticket in (self.ticket, second)]
        self.assertEqual(self.race(*[
            lambda ticket=ticket, data=data: update_report_details(
                ticket_id=ticket.pk, actor=ticket.reporter, details=data,
            ) for ticket, data in zip((self.ticket, second), payloads)
        ]), [True, True])
        workers = list(Ticket.objects.filter(pk__in=[self.ticket.pk, second.pk]).values_list("current_assignee_id", flat=True))
        self.assertNotIn(None, workers)
        self.assertEqual(len(set(workers)), 2)
