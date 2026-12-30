from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from locations.models import MaintenanceDepartment

from .auto_dispatch import (
    configure_dispatch, queue_state, run_dispatch, set_takeover,
)
from .models import DispatchRecord, Ticket, TicketHistory
from .repair_services import RepairConflict
from .services import accept_and_assign_ticket
from .test_recommendations import RecommendationFixtureMixin
from .transfer_services import assign_queued_ticket, transfer_ticket
from .visit_services import reschedule_ticket_visit


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class VisitRescheduleServiceTests(RecommendationFixtureMixin, TestCase):
    slot = "2099-01-02 14:00"
    new_slot = "2099-01-02 15:00"

    def enable(self):
        configure_dispatch(category_id=self.category.pk, actor=self.admin, enabled=True, expected=0)

    def create_full_slot_queue(self):
        self.enable()
        first = self.create_valid_ticket(preferred_visit_time=self.slot)
        second = self.create_valid_ticket(
            reporter=self.teacher, preferred_visit_time=self.slot,
        )
        self.assertIsNotNone(first.current_assignee_id)
        self.assertIsNotNone(second.current_assignee_id)
        queued = self.create_valid_ticket(
            reporter=self.teacher, preferred_visit_time=self.slot,
        )
        self.assertIsNone(queued.current_assignee_id)
        queued.refresh_from_db()
        eligible, hold = queue_state(queued)
        self.assertTrue(eligible)
        self.assertEqual(hold.outcome, DispatchRecord.Outcome.MANUAL)
        return first, second, queued

    def test_full_slot_manual_hold_can_be_rescheduled_requeued_and_dispatched(self):
        first, second, ticket = self.create_full_slot_queue()
        old_version = ticket.repair_version

        updated = reschedule_ticket_visit(
            ticket_id=ticket.pk,
            actor=self.admin,
            visit_time=self.new_slot,
            reason="原时段约满，与报修人协商改约",
            version=old_version,
        )

        ticket.refresh_from_db()
        self.assertEqual(updated.pk, ticket.pk)
        self.assertEqual(ticket.preferred_visit_time, self.slot)
        self.assertEqual(ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(ticket.repair_version, old_version + 1)
        self.assertEqual(ticket.department_id, self.department.pk)
        self.assertTrue(ticket.awaiting_assignment)

        eligible, hold = queue_state(ticket)
        self.assertTrue(eligible)
        self.assertIsNone(hold)
        release = ticket.dispatch_records.order_by("-version").first()
        self.assertEqual(release.outcome, DispatchRecord.Outcome.RELEASE)
        self.assertEqual(release.version, old_version)
        self.assertEqual(release.actor, self.admin)

        event = ticket.history.get(event_type=TicketHistory.EventType.VISIT_RESCHEDULED)
        self.assertEqual(event.actor, self.admin)
        self.assertEqual(event.from_status, Ticket.Status.PENDING_WORK)
        self.assertEqual(event.to_status, Ticket.Status.PENDING_WORK)
        self.assertIn(self.slot, event.description)
        self.assertIn(self.new_slot, event.description)
        self.assertIn("原时段约满", event.description)
        self.assertEqual(event.metadata["previous_visit_time"], self.slot)
        self.assertEqual(event.metadata["visit_time"], self.new_slot)
        self.assertTrue(event.metadata["released_manual_hold"])
        self.assertEqual(event.metadata["version"], ticket.repair_version)

        new_version = ticket.repair_version
        records = run_dispatch(category_id=self.category.pk)
        ticket.refresh_from_db()
        self.assertIsNotNone(ticket.current_assignee_id)
        self.assertEqual(ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(len(records), 1)
        assigned = ticket.dispatch_records.order_by("-version").first()
        self.assertEqual(assigned.outcome, DispatchRecord.Outcome.ASSIGNED)
        self.assertEqual(assigned.version, new_version)
        self.assertEqual(
            Ticket.objects.get(pk=first.pk).current_assignee_id,
            first.current_assignee_id,
        )
        self.assertIn(
            ticket.current_assignee_id,
            (first.current_assignee_id, second.current_assignee_id),
        )

    def test_rescheduling_expired_full_slot_releases_old_completed_assignments(self):
        self.enable()
        old_slot = "2000-01-02 14:00"
        first = self.create_valid_ticket(preferred_visit_time=old_slot)
        second = self.create_valid_ticket(
            reporter=self.teacher, preferred_visit_time=old_slot,
        )
        Ticket.objects.filter(pk__in=[first.pk, second.pk]).update(
            status=Ticket.Status.COMPLETED,
        )
        ticket = self.create_valid_ticket(
            reporter=self.teacher, preferred_visit_time=old_slot,
        )
        self.assertIsNone(ticket.current_assignee_id)
        eligible, hold = queue_state(ticket)
        self.assertTrue(eligible)
        self.assertEqual(hold.outcome, DispatchRecord.Outcome.MANUAL)

        reschedule_ticket_visit(
            ticket_id=ticket.pk,
            actor=self.admin,
            visit_time=self.new_slot,
            reason="原时段已过期，与报修人确认新的上门时间",
            version=ticket.repair_version,
        )
        records = run_dispatch(category_id=self.category.pk)

        ticket.refresh_from_db()
        self.assertEqual(ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(ticket.preferred_visit_time, old_slot)
        self.assertEqual(len(records), 1)
        self.assertIsNotNone(ticket.current_assignee_id)
        self.assertIn(
            ticket.current_assignee_id,
            (first.current_assignee_id, second.current_assignee_id),
        )

    def test_reporter_corrected_slot_is_used_for_capacity_after_acceptance(self):
        ticket = self.create_valid_ticket(
            reporter=self.teacher, preferred_visit_time=self.slot,
        )
        self.client.force_login(self.teacher)
        edit_url = reverse("tickets:edit", args=[ticket.pk])
        response = self.client.post(edit_url, {
            "title": ticket.title,
            "description": ticket.description,
            "building": ticket.building_id,
            "fault_category": ticket.fault_category_id,
            "location_kind": ticket.location_kind,
            "room_number": ticket.location_detail,
            "visit_date": "2099-01-02",
            "preferred_visit_time": "15:00",
            "version": ticket.repair_version,
        })
        self.assertRedirects(response, reverse("tickets:detail", args=[ticket.pk]))
        ticket.refresh_from_db()
        self.assertEqual(ticket.preferred_visit_time, self.new_slot)
        self.assertEqual(ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(ticket.repair_version, 1)

        self.enable()
        first = self.create_valid_ticket(preferred_visit_time=self.new_slot)
        second = self.create_valid_ticket(
            reporter=self.teacher, preferred_visit_time=self.new_slot,
        )
        self.assertIsNotNone(first.current_assignee_id)
        self.assertIsNotNone(second.current_assignee_id)

        accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=None)
        records = run_dispatch(category_id=self.category.pk)

        ticket.refresh_from_db()
        self.assertIsNone(ticket.current_assignee_id)
        self.assertEqual(len(records), 1)
        manual = records[0]
        self.assertEqual(manual.outcome, DispatchRecord.Outcome.MANUAL)
        self.assertIn(self.new_slot, manual.reason)
        self.assertIn("均已约满", manual.reason)

    def test_reschedule_keeps_manual_hold_unrelated_to_slot_capacity(self):
        empty_department = MaintenanceDepartment.objects.create(name="无维修人员部门")
        self.category.suggested_department = empty_department
        self.category.save(update_fields=["suggested_department"])
        self.enable()
        ticket = self.create_valid_ticket(preferred_visit_time=self.slot)
        ticket.refresh_from_db()
        eligible, hold = queue_state(ticket)
        self.assertTrue(eligible)
        self.assertEqual(hold.outcome, DispatchRecord.Outcome.MANUAL)
        original_reason = hold.reason
        self.assertIn("该部门尚无维修人员", original_reason)
        self.assertNotIn("均已约满", original_reason)
        record_count = ticket.dispatch_records.count()
        old_version = ticket.repair_version

        reschedule_ticket_visit(
            ticket_id=ticket.pk,
            actor=self.admin,
            visit_time=self.new_slot,
            reason="与报修人确认调整上门时段",
            version=old_version,
        )

        ticket.refresh_from_db()
        self.assertEqual(ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(ticket.preferred_visit_time, self.slot)
        self.assertEqual(ticket.repair_version, old_version + 1)
        eligible, hold = queue_state(ticket)
        self.assertTrue(eligible)
        self.assertEqual(hold.outcome, DispatchRecord.Outcome.MANUAL)
        self.assertEqual(hold.reason, original_reason)
        self.assertEqual(ticket.dispatch_records.count(), record_count)
        self.assertFalse(
            ticket.dispatch_records.filter(outcome=DispatchRecord.Outcome.RELEASE).exists()
        )
        event = ticket.history.get(event_type=TicketHistory.EventType.VISIT_RESCHEDULED)
        self.assertFalse(event.metadata["released_manual_hold"])
        self.assertEqual(run_dispatch(category_id=self.category.pk), [])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.current_assignee_id)

    def test_takeover_hold_is_kept_when_appointment_changes(self):
        ticket = accept_and_assign_ticket(
            ticket=self.create_valid_ticket(preferred_visit_time=self.slot),
            actor=self.admin,
            worker=None,
            department=self.department,
        )
        ticket.refresh_from_db()
        self.enable()
        set_takeover(
            ticket_id=ticket.pk, actor=self.admin,
            version=ticket.repair_version, takeover=True,
        )
        ticket.refresh_from_db()
        _, hold = queue_state(ticket)
        self.assertEqual(hold.outcome, DispatchRecord.Outcome.TAKEOVER)

        reschedule_ticket_visit(
            ticket_id=ticket.pk,
            actor=self.admin,
            visit_time=self.new_slot,
            reason="报修人申请改约",
            version=ticket.repair_version,
        )

        ticket.refresh_from_db()
        eligible, hold = queue_state(ticket)
        self.assertTrue(eligible)
        self.assertEqual(hold.outcome, DispatchRecord.Outcome.TAKEOVER)
        self.assertEqual(hold.reason, "管理员已暂停本单自动派单。")
        self.assertEqual(ticket.dispatch_records.count(), 1)
        event = ticket.history.get(event_type=TicketHistory.EventType.VISIT_RESCHEDULED)
        self.assertFalse(event.metadata["released_manual_hold"])
        self.assertEqual(run_dispatch(category_id=self.category.pk), [])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.current_assignee_id)

    def test_reschedule_rejects_invalid_slots_reasons_and_stale_versions(self):
        first, _, ticket = self.create_full_slot_queue()
        version = ticket.repair_version
        cases = [
            ("2000-01-01 14:00", "晚于当前时间"),
            ("2099-01-02 14:15", "整点或半点"),
            (self.slot, "当前预约时段相同"),
        ]
        for visit_time, message in cases:
            with self.subTest(visit_time=visit_time):
                with self.assertRaisesMessage(ValidationError, message):
                    reschedule_ticket_visit(
                        ticket_id=ticket.pk, actor=self.admin,
                        visit_time=visit_time, reason="需要改约", version=version,
                    )
        with self.assertRaisesMessage(ValidationError, "改约原因"):
            reschedule_ticket_visit(
                ticket_id=ticket.pk, actor=self.admin,
                visit_time=self.new_slot, reason="   ", version=version,
            )
        with self.assertRaisesMessage(RepairConflict, "工单已更新"):
            reschedule_ticket_visit(
                ticket_id=ticket.pk, actor=self.admin,
                visit_time=self.new_slot, reason="旧页面提交", version=version - 1,
            )
        with self.assertRaisesMessage(RepairConflict, "只有待分派队列中的工单可以改约"):
            reschedule_ticket_visit(
                ticket_id=first.pk, actor=self.admin,
                visit_time=self.new_slot, reason="已分派工单", version=first.repair_version,
            )
        ticket.refresh_from_db()
        self.assertEqual(ticket.scheduled_visit_time, self.slot)
        self.assertEqual(ticket.repair_version, version)
        self.assertFalse(
            ticket.history.filter(event_type=TicketHistory.EventType.VISIT_RESCHEDULED).exists()
        )
        self.assertFalse(ticket.dispatch_records.filter(outcome=DispatchRecord.Outcome.RELEASE).exists())

    def test_transfer_to_new_department_uses_current_queue_state_for_reporter_reason(self):
        _, _, ticket = self.create_full_slot_queue()
        old_reason = ticket.dispatch_records.order_by("-pk").first().reason
        self.assertIn("均已约满", old_reason)
        new_department = MaintenanceDepartment.objects.create(name="网络维修")
        transfer_ticket(
            ticket_id=ticket.pk,
            actor=self.admin,
            worker=None,
            department=new_department,
            reason="改由网络维修承办",
            version=ticket.repair_version,
        )
        ticket.refresh_from_db()
        eligible, hold = queue_state(ticket)
        self.assertTrue(eligible)
        self.assertIsNone(hold)
        self.client.force_login(self.teacher)
        response = self.client.get(reverse("tickets:detail", args=[ticket.pk]))
        self.assertContains(response, "工单正在待分派队列中")
        self.assertNotContains(response, "均已约满")

    def test_reporter_detail_does_not_render_reschedule_form(self):
        _, _, ticket = self.create_full_slot_queue()
        self.client.force_login(self.teacher)
        response = self.client.get(reverse("tickets:detail", args=[ticket.pk]))
        self.assertNotContains(response, reverse("tickets:reschedule_visit", args=[ticket.pk]))
        self.assertNotContains(response, "确认改约")
        self.client.force_login(self.admin)
        response = self.client.get(reverse("tickets:detail", args=[ticket.pk]))
        self.assertContains(response, "改约上门时段")
        self.assertContains(response, reverse("tickets:reschedule_visit", args=[ticket.pk]))


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class VisitRescheduleViewTests(RecommendationFixtureMixin, TestCase):
    slot = "2099-01-02 14:00"
    new_slot = "2099-01-02 15:00"

    def create_queued_ticket(self):
        configure_dispatch(category_id=self.category.pk, actor=self.admin, enabled=True, expected=0)
        self.create_valid_ticket(preferred_visit_time=self.slot)
        self.create_valid_ticket(reporter=self.teacher, preferred_visit_time=self.slot)
        ticket = self.create_valid_ticket(reporter=self.teacher, preferred_visit_time=self.slot)
        ticket.refresh_from_db()
        self.assertIsNone(ticket.current_assignee_id)
        return ticket

    def payload(self, ticket, **overrides):
        data = {
            "visit_date": "2099-01-02",
            "visit_time": "15:00",
            "reason": "原时段约满，协调改约",
            "version": ticket.repair_version,
        }
        data.update(overrides)
        return data

    def test_admin_can_reschedule_from_detail_page_and_history_is_traceable(self):
        ticket = self.create_queued_ticket()
        self.client.force_login(self.admin)
        detail = reverse("tickets:detail", args=[ticket.pk])
        action = reverse("tickets:reschedule_visit", args=[ticket.pk])
        page = self.client.get(detail)
        self.assertContains(page, "改约上门时段")
        self.assertEqual(page.context["reschedule_form"]["visit_date"].value(), "2099-01-02")
        self.assertEqual(page.context["reschedule_form"]["visit_time"].value(), "14:00")
        self.assertEqual(page.context["reschedule_form"]["version"].value(), ticket.repair_version)

        response = self.client.post(action, self.payload(ticket))
        self.assertRedirects(response, detail)
        ticket.refresh_from_db()
        self.assertEqual(ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(ticket.preferred_visit_time, self.slot)
        self.assertEqual(
            ticket.history.get(event_type=TicketHistory.EventType.VISIT_RESCHEDULED).actor,
            self.admin,
        )
        self.assertContains(self.client.get(detail), self.new_slot)

    def test_non_admin_invalid_form_extra_fields_and_get_are_rejected(self):
        ticket = self.create_queued_ticket()
        action = reverse("tickets:reschedule_visit", args=[ticket.pk])
        data = self.payload(ticket)

        self.client.force_login(self.teacher)
        self.assertEqual(self.client.post(action, data).status_code, 403)
        ticket.refresh_from_db()
        self.assertEqual(ticket.scheduled_visit_time, self.slot)

        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(action).status_code, 405)
        response = self.client.post(action, self.payload(ticket, visit_time="14:00"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "新的预约时段与当前预约时段相同")
        response = self.client.post(action, {**data, "status": "cancelled"})
        self.assertEqual(response.status_code, 403)
        ticket.refresh_from_db()
        self.assertEqual(ticket.scheduled_visit_time, self.slot)
        self.assertEqual(ticket.repair_version, data["version"])
        self.assertFalse(
            ticket.history.filter(event_type=TicketHistory.EventType.VISIT_RESCHEDULED).exists()
        )

    def test_conflict_returns_409_and_keeps_reschedule_form(self):
        ticket = self.create_queued_ticket()
        self.client.force_login(self.admin)
        action = reverse("tickets:reschedule_visit", args=[ticket.pk])
        response = self.client.post(action, self.payload(ticket, version=ticket.repair_version - 1))
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "工单已更新", status_code=409)
        ticket.refresh_from_db()
        self.assertEqual(ticket.scheduled_visit_time, self.slot)

    def test_removed_worker_manual_queue_can_reschedule_without_automatic_dispatch(self):
        configure_dispatch(category_id=self.category.pk, actor=self.admin, enabled=True, expected=0)
        ticket = self.create_valid_ticket(preferred_visit_time=self.slot)
        ticket = transfer_ticket(
            ticket_id=ticket.pk, actor=self.admin, worker=None,
            department=self.department, version=ticket.repair_version,
            reason="管理员撤下原维修人员，等待人工安排",
        )
        self.assertTrue(ticket.awaiting_assignment)
        self.assertEqual(queue_state(ticket), (False, None))
        self.create_valid_ticket(preferred_visit_time=self.slot)
        self.create_valid_ticket(preferred_visit_time=self.slot)
        with self.assertRaisesMessage(ValidationError, "每个半小时时段只能分配一单"):
            assign_queued_ticket(
                ticket_id=ticket.pk, actor=self.admin, worker=self.maintenance,
                version=ticket.repair_version,
            )

        self.client.force_login(self.admin)
        detail = reverse("tickets:detail", args=[ticket.pk])
        action = reverse("tickets:reschedule_visit", args=[ticket.pk])
        page = self.client.get(detail)
        self.assertContains(page, action)
        self.assertContains(page, "确认改约")
        old_version = ticket.repair_version
        records = ticket.dispatch_records.count()
        response = self.client.post(action, self.payload(ticket))
        self.assertRedirects(response, detail)
        ticket.refresh_from_db()
        self.assertEqual(ticket.scheduled_visit_time, self.new_slot)
        self.assertEqual(ticket.preferred_visit_time, self.slot)
        self.assertEqual(ticket.repair_version, old_version + 1)
        self.assertEqual(ticket.dispatch_records.count(), records)
        self.assertEqual(queue_state(ticket), (False, None))
        event = ticket.history.get(event_type=TicketHistory.EventType.VISIT_RESCHEDULED)
        self.assertEqual(event.actor, self.admin)
        self.assertFalse(event.metadata["released_manual_hold"])
        self.assertEqual(run_dispatch(category_id=self.category.pk), [])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.current_assignee_id)

        assigned = assign_queued_ticket(
            ticket_id=ticket.pk, actor=self.admin, worker=self.maintenance,
            version=ticket.repair_version, selection_reason="已协调新时段，人工分派",
        )
        self.assertEqual(assigned.current_assignee_id, self.maintenance.pk)
        self.assertEqual(assigned.scheduled_visit_time, self.new_slot)
        self.assertNotContains(self.client.get(detail), action)

    def test_manual_queue_cancellation_freeze_still_blocks_rescheduling(self):
        ticket = accept_and_assign_ticket(
            ticket=self.create_valid_ticket(preferred_visit_time=self.slot),
            actor=self.admin, worker=self.maintenance,
        )
        ticket = transfer_ticket(
            ticket_id=ticket.pk, actor=self.admin, worker=None,
            department=self.department, version=ticket.repair_version,
            reason="等待管理员重新安排",
        )
        Ticket.objects.filter(pk=ticket.pk).update(cancellation_pending=True)
        self.client.force_login(self.admin)
        action = reverse("tickets:reschedule_visit", args=[ticket.pk])
        self.assertNotContains(self.client.get(reverse("tickets:detail", args=[ticket.pk])), action)
        response = self.client.post(action, self.payload(ticket))
        self.assertContains(response, "取消申请待审核", status_code=409)
        ticket.refresh_from_db()
        self.assertEqual(ticket.scheduled_visit_time, self.slot)
        self.assertEqual(queue_state(ticket), (False, None))
        self.assertFalse(ticket.history.filter(event_type=TicketHistory.EventType.VISIT_RESCHEDULED).exists())
