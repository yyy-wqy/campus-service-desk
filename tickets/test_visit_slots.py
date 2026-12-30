from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from .auto_dispatch import configure_dispatch
from .models import DispatchRule, Ticket
from .services import accept_and_assign_ticket
from .test_recommendations import RecommendationFixtureMixin
from .transfer_services import transfer_ticket


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class VisitSlotTests(RecommendationFixtureMixin, TestCase):
    slot = "2099-01-02 14:00"

    def enable(self):
        configure_dispatch(category_id=self.category.pk, actor=self.admin, enabled=True, expected=0)

    def test_capacity_is_shared_by_teachers_and_students_with_visible_reason(self):
        self.enable()
        first = self.create_valid_ticket(preferred_visit_time=self.slot)
        second = self.create_valid_ticket(reporter=self.teacher, preferred_visit_time=self.slot)
        third = self.create_valid_ticket(reporter=self.teacher, preferred_visit_time=self.slot)
        self.assertIsNotNone(first.current_assignee_id)
        self.assertIsNotNone(second.current_assignee_id)
        self.assertNotEqual(first.current_assignee_id, second.current_assignee_id)
        self.assertIsNone(third.current_assignee_id)
        self.assertIn("均已约满", third.dispatch_records.get().reason)
        self.client.force_login(self.teacher)
        response = self.client.get(reverse("tickets:detail", args=[third.pk]))
        self.assertContains(response, "未分派原因")
        self.assertContains(response, "均已约满")
        next_slot = self.create_valid_ticket(preferred_visit_time="2099-01-02 14:30")
        self.assertIsNotNone(next_slot.current_assignee_id)
        next_day = self.create_valid_ticket(preferred_visit_time="2099-01-03 14:00")
        self.assertIsNotNone(next_day.current_assignee_id)

    def test_teacher_only_category_uses_same_automatic_routing(self):
        DispatchRule.objects.create(category=self.teacher_category, code=self.rule.code, skill=self.rule.skill)
        configure_dispatch(category_id=self.teacher_category.pk, actor=self.admin, enabled=True, expected=0)
        ticket = self.create_valid_ticket(reporter=self.teacher, fault_category=self.teacher_category,
                                          preferred_visit_time=self.slot)
        self.assertIsNotNone(ticket.current_assignee_id)

    def test_teacher_form_accepts_half_hour_and_reports_automatic_assignment(self):
        self.enable()
        self.client.force_login(self.teacher)
        response = self.client.post(reverse("tickets:create"), {
            "building": self.teaching_building.pk, "fault_category": self.category.pk,
            "title": "教师预约半小时维修", "description": "教室线路故障",
            "location_kind": "room", "room_number": "A301",
            "visit_date": "2099-01-02", "preferred_visit_time": "14:30",
        }, follow=True)
        self.assertContains(response, "已自动分派维修人员")
        ticket = Ticket.objects.get(title="教师预约半小时维修")
        self.assertEqual(ticket.preferred_visit_time, "2099-01-02 14:30")
        self.assertIsNotNone(ticket.current_assignee_id)

    def test_busy_workers_are_removed_from_manual_choices(self):
        from .workflow_forms import DepartmentAssignmentForm
        first = self.create_valid_ticket(preferred_visit_time=self.slot)
        accept_and_assign_ticket(ticket=first, actor=self.admin, worker=self.maintenance)
        second = self.create_valid_ticket(preferred_visit_time=self.slot)
        choices = DepartmentAssignmentForm(ticket=second).fields["worker"].queryset
        self.assertNotIn(self.maintenance, choices)
        self.assertIn(self.other_maintenance, choices)

    def test_manual_assignment_and_transfer_cannot_double_book(self):
        first = self.create_valid_ticket(preferred_visit_time=self.slot)
        accept_and_assign_ticket(ticket=first, actor=self.admin, worker=self.maintenance)
        second = self.create_valid_ticket(preferred_visit_time=self.slot)
        with self.assertRaisesMessage(ValidationError, "每个半小时时段只能分配一单"):
            accept_and_assign_ticket(ticket=second, actor=self.admin, worker=self.maintenance)
        second = accept_and_assign_ticket(ticket=second, actor=self.admin, worker=self.other_maintenance,
                                          selection_reason="另一人已预约")
        with self.assertRaisesMessage(ValidationError, "每个半小时时段只能分配一单"):
            transfer_ticket(ticket_id=second.pk, actor=self.admin, worker=self.maintenance,
                            version=second.repair_version, reason="转派测试")
        Ticket.objects.filter(pk=first.pk).update(status="cancelled")
        second = transfer_ticket(ticket_id=second.pk, actor=self.admin, worker=self.maintenance,
                                  version=second.repair_version, reason="取消后释放预约")
        self.assertEqual(second.current_assignee_id, self.maintenance.pk)

    def test_disabled_dispatch_reason_is_visible_to_reporter(self):
        ticket = self.create_valid_ticket(reporter=self.teacher, preferred_visit_time=self.slot)
        self.client.force_login(self.teacher)
        self.assertContains(self.client.get(reverse("tickets:detail", args=[ticket.pk])), "尚未启用自动派单")

    def test_other_categories_and_completed_jobs_still_reserve_the_slot(self):
        self.enable()
        first = self.create_valid_ticket(preferred_visit_time=self.slot)
        Ticket.objects.filter(pk=first.pk).update(status="completed")
        DispatchRule.objects.create(category=self.teacher_category, code=self.rule.code, skill=self.rule.skill)
        configure_dispatch(category_id=self.teacher_category.pk, actor=self.admin, enabled=True, expected=0)
        second = self.create_valid_ticket(reporter=self.teacher, fault_category=self.teacher_category,
                                          preferred_visit_time=self.slot)
        self.assertIsNotNone(second.current_assignee_id)
        self.assertNotEqual(first.current_assignee_id, second.current_assignee_id)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class VisitSlotConcurrencyTests(RecommendationFixtureMixin, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def test_two_tickets_cannot_claim_one_worker_and_slot(self):
        tickets = [self.create_valid_ticket(preferred_visit_time="2099-01-02 14:30") for _ in range(2)]
        barrier = Barrier(2)

        def assign(ticket):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=self.maintenance)
                return True
            except ValidationError:
                return False
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(assign, tickets))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(Ticket.objects.filter(pk__in=[t.pk for t in tickets],
                                               current_assignee=self.maintenance).count(), 1)
