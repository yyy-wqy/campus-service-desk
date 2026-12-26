from datetime import date, datetime, timezone as utc
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from locations.models import Building, FaultCategory
from .models import Ticket
from .statistics import StatisticsForm, ticket_statistics
from .tests import TicketFixtureMixin


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class StatisticsTests(TicketFixtureMixin, TestCase):
    def setUp(self):
        self.url = reverse("core:statistics")

    def test_all_seven_states_total_includes_cancel_pending_only_once(self):
        for code in Ticket.Status.values:
            ticket = self.create_valid_ticket()
            assigned = code in {"pending_work", "in_progress", "pending_confirmation", "completed"}
            Ticket.objects.filter(pk=ticket.pk).update(status=code,
                current_assignee=self.maintenance if assigned else None,
                cancellation_pending=code == "pending_work")
        with self.assertNumQueries(1):
            result = ticket_statistics()
        self.assertEqual(result["total"], 7)
        self.assertEqual([item["count"] for item in result["statuses"]], [1] * 7)
        self.assertEqual(result["buildings"], [{"name": self.teaching_building.name, "count": 7}])
        self.assertEqual(sum(x["count"] for x in result["categories"]), 7)

    def test_shanghai_creation_date_boundaries_and_one_sided_ranges(self):
        instants = ["2026-12-04T15:59:59.999999+00:00", "2026-12-04T16:00:00+00:00",
                    "2026-12-05T15:59:59.999999+00:00", "2026-12-05T16:00:00+00:00"]
        for instant in instants:
            with patch("django.utils.timezone.now", return_value=datetime.fromisoformat(instant)):
                self.create_valid_ticket()
        target = date(2026, 12, 5)
        self.assertEqual(ticket_statistics(start_date=target, end_date=target)["total"], 2)
        self.assertEqual(ticket_statistics(start_date=target)["total"], 3)
        self.assertEqual(ticket_statistics(end_date=target)["total"], 3)
        # Later workflow activity never moves a ticket into another creation cohort.
        Ticket.objects.all().update(updated_at=datetime(2027, 1, 1, tzinfo=utc.utc))
        self.assertEqual(ticket_statistics(start_date=target, end_date=target)["total"], 2)

    def test_renamed_disabled_catalogs_preserve_old_and_new_snapshots(self):
        self.create_valid_ticket()
        Building.objects.filter(pk=self.teaching_building.pk).update(name="新教学楼")
        FaultCategory.objects.filter(pk=self.category.pk).update(name="新类别")
        self.teaching_building.refresh_from_db(); self.category.refresh_from_db()
        self.create_valid_ticket()
        Building.objects.filter(pk=self.teaching_building.pk).update(is_active=False)
        FaultCategory.objects.filter(pk=self.category.pk).update(is_active=False)
        result = ticket_statistics()
        self.assertEqual(result["total"], 2)
        self.assertEqual({x["name"] for x in result["buildings"]}, {"第一教学楼", "新教学楼"})
        self.assertEqual({x["name"] for x in result["categories"]}, {"水电设施", "新类别"})

    def test_empty_page_and_invalid_dates_do_not_show_unfiltered_counts(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.url)
        self.assertEqual(response.context["statistics"]["total"], 0)
        self.assertContains(response, "暂无工单（0）", count=3)
        self.create_valid_ticket()
        for params in ({"start_date": "bad"}, {"start_date": "2026-12-06", "end_date": "2026-12-05"},
                       {"end_date": "9999-12-31"}, {"start_date": "2026-02-30"}):
            response = self.client.get(self.url, params)
            self.assertEqual(response.status_code, 400)
            self.assertIsNone(response.context["statistics"])
        self.assertTrue(StatisticsForm({}).is_valid())

    def test_permission_checks_anonymous_roles_disabled_and_existing_session(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        for user in (self.student, self.teacher, self.maintenance, self.pending_student):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.url), "工作概览")
        User.objects.filter(pk=self.admin.pk).update(role="teacher")
        self.assertEqual(self.client.get(self.url).status_code, 403)
        User.objects.filter(pk=self.admin.pk).update(role="admin", is_active=False)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_page_escapes_snapshot_names_is_not_shared_cached_and_rejects_post(self):
        Building.objects.filter(pk=self.teaching_building.pk).update(name="<script>alert(1)</script>")
        self.teaching_building.refresh_from_db()
        self.create_valid_ticket()
        self.client.force_login(self.admin)
        response = self.client.get(self.url)
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.client.post(self.url).status_code, 405)

    def test_all_dimensions_are_materialized_before_later_state_changes(self):
        ticket = self.create_valid_ticket()
        with CaptureQueriesContext(connection) as queries:
            result = ticket_statistics()
        self.assertEqual(len(queries), 1)
        Ticket.objects.filter(pk=ticket.pk).update(status="cancelled")
        self.assertEqual(result["total"], sum(x["count"] for x in result["statuses"]))
        self.assertEqual(result["statuses"][0]["count"], 1)
        newer = ticket_statistics()
        self.assertEqual(next(x["count"] for x in newer["statuses"] if x["code"] == "cancelled"), 1)

    def test_partial_duration_history_discloses_missing_count_without_a_false_average(self):
        self.create_valid_ticket()
        completed_without_events = self.create_valid_ticket()
        Ticket.objects.filter(pk=completed_without_events.pk).update(
            status="completed", current_assignee=self.maintenance)
        result = ticket_statistics()
        self.assertEqual(result["completion"], "50.00%")
        self.assertEqual(result["hours"], "暂无数据")
        self.assertEqual(result["duration_missing"], 1)
        self.client.force_login(self.admin)
        response = self.client.get(self.url, {"start_date": timezone.localdate().isoformat(),
                                              "end_date": timezone.localdate().isoformat()})
        self.assertContains(response, "1 单已完成工单缺少首次开始或最后维修结果记录，暂无法计算平均维修时长。")

    def test_worker_groups_include_name_and_identifier_and_keep_unassigned_separate(self):
        named = self.create_valid_ticket()
        same_name = self.create_valid_ticket()
        unassigned = Ticket.objects.get(pk=self.create_valid_ticket().pk)
        User.objects.filter(pk__in=[self.maintenance.pk, self.other_maintenance.pk]).update(real_name="同名维修员")
        Ticket.objects.filter(pk=named.pk).update(
            status="pending_work", current_assignee=self.maintenance, department=self.department)
        Ticket.objects.filter(pk=same_name.pk).update(
            status="pending_work", current_assignee=self.other_maintenance, department=self.department)
        workers = ticket_statistics()["workers"]
        self.assertCountEqual(workers, [
            {"name": f"同名维修员（#{self.maintenance.pk}）", "count": 1},
            {"name": f"同名维修员（#{self.other_maintenance.pk}）", "count": 1},
            {"name": "未分派", "count": 1},
        ])
        User.objects.filter(pk=self.maintenance.pk).update(real_name="")
        renamed = ticket_statistics()["workers"]
        self.assertIn({"name": f"{self.maintenance.username}（#{self.maintenance.pk}）", "count": 1}, renamed)
        self.assertEqual(unassigned.status, "pending_acceptance")

    def test_page_export_control_matches_missing_and_length_range_rules(self):
        self.client.force_login(self.admin)
        export_url = reverse("core:statistics_export")
        for params in ({"start_date": "2026-01-01", "end_date": "2026-01-01"},
                       {"start_date": "2026-01-01", "end_date": "2026-01-31"}):
            with self.subTest(params=params):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.context["export_error"])
                self.assertContains(response, f'<form method="post" action="{export_url}">')
                self.assertNotContains(response, "statistics-export-reason")
        for params, reason in (
            ({}, "缺少开始日期或结束日期，导出需同时选择起止日期。"),
            ({"start_date": "2026-01-01"}, "缺少开始日期或结束日期，导出需同时选择起止日期。"),
            ({"end_date": "2026-01-31"}, "缺少开始日期或结束日期，导出需同时选择起止日期。"),
            ({"start_date": "2026-01-01", "end_date": "2026-02-01"},
             "所选范围超过 31 个自然日，无法导出，请缩小范围后重新查询。"),
        ):
            with self.subTest(params=params):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["export_error"], reason)
                self.assertContains(response, "statistics-export-actions")
                self.assertContains(response, 'type="button" disabled aria-describedby="statistics-export-reason">导出当前范围 CSV</button>')
                self.assertContains(response, reason)
                self.assertNotContains(response, f'<form method="post" action="{export_url}">')
