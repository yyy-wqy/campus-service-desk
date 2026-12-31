from datetime import timedelta
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from locations.models import Building

from .models import Ticket, TicketHistory
from .tests import TicketFixtureMixin


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class TicketEditTests(TicketFixtureMixin, TestCase):
    def setUp(self):
        self.ticket = self.create_valid_ticket(reporter=self.teacher)
        self.url = reverse("tickets:edit", args=[self.ticket.pk])
        self.detail = reverse("tickets:detail", args=[self.ticket.pk])
        self.client.force_login(self.teacher)

    def data(self, **overrides):
        return {
            "title": self.ticket.title,
            "description": self.ticket.description,
            "building": self.ticket.building_id,
            "fault_category": self.ticket.fault_category_id,
            "location_kind": self.ticket.location_kind,
            "room_number": self.ticket.location_detail,
            "version": self.ticket.repair_version,
            **overrides,
        }

    def test_owner_can_edit_initial_report_and_view_before_and_after(self):
        self.assertContains(self.client.get(self.detail), self.url)
        page = self.client.get(self.url)
        self.assertContains(page, "工作日 14:00 后")
        self.assertEqual(page.context["form"]["room_number"].value(), "A301")
        building = Building.objects.create(name="第二教学楼", building_type="teach")
        day = timezone.localdate() + timedelta(days=1)
        response = self.client.post(self.url, self.data(
            title="更正后的标题", description="走廊灯管损坏", building=building.pk,
            fault_category=self.teacher_category.pk, location_kind=Ticket.LocationKind.PUBLIC_AREA,
            room_number="", public_area=self.corridor.pk,
            visit_date=day.isoformat(), preferred_visit_time="16:00",
        ), follow=True)
        self.assertRedirects(response, self.detail)
        self.assertContains(response, "更正后的标题")
        self.assertContains(response, "查看修改前后内容")
        self.assertContains(response, "走廊灯具损坏")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.reporter, self.teacher)
        self.assertEqual(self.ticket.contact_phone_snapshot, self.teacher.phone)
        self.assertEqual(self.ticket.status, Ticket.Status.PENDING_ACCEPTANCE)
        self.assertEqual(self.ticket.priority, Ticket.Priority.NORMAL)
        self.assertEqual(self.ticket.repair_version, 1)
        self.assertEqual(self.ticket.building, building)
        self.assertEqual(self.ticket.building_name_snapshot, building.name)
        self.assertEqual(self.ticket.fault_category, self.teacher_category)
        self.assertEqual(self.ticket.location_detail, "走廊")
        self.assertEqual(self.ticket.preferred_visit_time, f"{day} 16:00")
        self.assertEqual(self.ticket.scheduled_visit_time, f"{day} 16:00")
        history = self.ticket.history.get(event_type=TicketHistory.EventType.DETAILS_EDITED)
        self.assertEqual(history.actor, self.teacher)
        changes = {item["field"]: item for item in history.metadata["changes"]}
        self.assertEqual(changes["title"]["before"], "走廊灯具损坏")
        self.assertEqual(changes["title"]["after"], "更正后的标题")
        self.assertNotIn("scheduled_visit_time", changes)

    def test_unchanged_submit_preserves_legacy_appointment_and_leaves_no_edit_history(self):
        self.assertRedirects(self.client.post(self.url, self.data()), self.detail)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.preferred_visit_time, "工作日 14:00 后")
        self.assertEqual(self.ticket.scheduled_visit_time, "工作日 14:00 后")
        self.assertEqual(self.ticket.repair_version, 0)
        self.assertEqual(self.ticket.history.count(), 1)
        self.assertRedirects(self.client.post(self.url, self.data(clear_visit_time="on")), self.detail)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.preferred_visit_time, "")
        self.assertEqual(self.ticket.scheduled_visit_time, "")

    def test_other_users_cannot_edit_by_url_or_see_an_edit_link(self):
        for user, status in ((self.student, 404), (self.admin, 403), (self.maintenance, 404)):
            with self.subTest(role=user.role):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.url).status_code, status)
                self.assertEqual(self.client.post(self.url, self.data(title="新标题")).status_code, status)
        self.client.force_login(self.admin)
        self.assertNotContains(self.client.get(self.detail), self.url)

    def test_started_ticket_and_stale_form_cannot_overwrite_details(self):
        first = self.client.post(self.url, self.data(title="最新标题"))
        self.assertRedirects(first, self.detail)
        stale = self.client.post(self.url, self.data(title="过期修改"), follow=True)
        self.assertContains(stale, "工单已更新，请刷新后重试")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.title, "最新标题")
        Ticket.objects.filter(pk=self.ticket.pk).update(
            status=Ticket.Status.IN_PROGRESS, current_assignee=self.maintenance,
        )
        self.assertNotContains(self.client.get(self.detail), self.url)
        self.assertRedirects(self.client.post(self.url, self.data(title="开始维修后的修改")), self.detail)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.title, "最新标题")

    def test_student_can_edit_own_ticket_with_the_same_repair_scope(self):
        ticket = self.create_valid_ticket()
        self.assertEqual(ticket.status, Ticket.Status.PENDING_ACCEPTANCE)
        self.client.force_login(self.student)
        url = reverse("tickets:edit", args=[ticket.pk])
        response = self.client.post(url, self.data(fault_category=self.teacher_category.pk))
        self.assertIn("fault_category", response.context["form"].errors)
        self.assertRedirects(
            self.client.post(url, self.data(title="学生更正")),
            reverse("tickets:detail", args=[ticket.pk]),
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.title, "学生更正")

    def test_history_write_failure_rolls_back_details_and_version(self):
        with patch("tickets.edit_services.TicketHistory.objects.create", side_effect=DatabaseError):
            response = self.client.post(self.url, self.data(title="未保存的标题"))
        self.assertContains(response, "数据未发生变化")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.title, "走廊灯具损坏")
        self.assertEqual(self.ticket.repair_version, 0)
