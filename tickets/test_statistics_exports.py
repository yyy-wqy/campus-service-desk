import csv
import io
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from .cancellations import submit_cancellation
from .models import ExportAudit, StatisticsExport
from .rating_services import hide_comment, submit_rating
from .repair_services import confirm_repair_result, start_repair, submit_repair_result
from .services import accept_and_assign_ticket
from .statistics import Metrics
from .tests import TicketFixtureMixin


class ExportTests(TicketFixtureMixin, TestCase):
    def setUp(self):
        self.client.force_login(self.admin)
        day = timezone.localdate().isoformat()
        self.params = {"start_date": day, "end_date": day}
        self.url = reverse("core:statistics_export")

    def test_shared_snapshot_serialization_and_download_permissions(self):
        self.teaching_building.name = '=测试,"北楼"\n第二层'
        self.teaching_building.save()
        self.create_valid_ticket()
        page = self.client.get(reverse("core:statistics"), self.params)
        self.assertEqual(page.context["statistics"]["completion"], "0.00%")
        result = self.client.post(self.url, self.params, follow=True)
        self.assertEqual(result.status_code, 200)
        rows = list(csv.reader(io.StringIO(result.content.decode("utf-8-sig"))))
        self.assertEqual(rows[1][16], "0.00%")
        self.assertEqual(rows[1][18], "")
        self.assertEqual(rows[1][19], "0")
        self.assertEqual(rows[2][2], '\'=测试,"北楼"\n第二层')
        job = StatisticsExport.objects.get()
        link = reverse("core:statistics_download", args=[job.pk])
        self.assertTrue(ExportAudit.objects.filter(action="download", result="ok").exists())
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(link).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.params).status_code, 403)
        self.assertTrue(ExportAudit.objects.filter(actor=self.student, action="generate", result="forbidden").exists())
        self.client.force_login(self.admin)
        User.objects.filter(pk=self.admin.pk).update(role="teacher")
        self.assertEqual(self.client.get(link).status_code, 403)

    def test_download_identifies_workers_only_by_id_even_without_real_name(self):
        for worker, name in ((self.maintenance, ""), (self.other_maintenance, "示例维修员")):
            User.objects.filter(pk=worker.pk).update(real_name=name)
            accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=worker)
        self.create_valid_ticket()
        page = self.client.get(reverse("core:statistics"), self.params)
        self.assertContains(page, f"示例维修员（#{self.other_maintenance.pk}）")
        response = self.client.post(self.url, self.params, follow=True)
        self.assertEqual(response.status_code, 200)
        data = response.content.decode("utf-8-sig")
        for private_text in (self.maintenance.username, self.other_maintenance.username, "示例维修员"):
            self.assertNotIn(private_text, data)
        rows = csv.reader(io.StringIO(data))
        self.assertCountEqual(
            [(row[5], row[6]) for row in rows if row[0] == "维修人员"],
            [(f"维修员 #{self.maintenance.pk}", "1"),
             (f"维修员 #{self.other_maintenance.pk}", "1"), ("未分派", "1")],
        )

    def test_limits_expiry_and_retry(self):
        self.assertEqual(self.client.post(self.url, {"start_date": "bad"}).status_code, 400)
        self.assertTrue(ExportAudit.objects.filter(action="generate", result="invalid_filters").exists())
        self.assertEqual(self.client.post(self.url, {"start_date":"2026-01-01", "end_date":"2026-02-01"}).status_code, 400)
        self.assertTrue(ExportAudit.objects.filter(action="generate", result="range_limit").exists())
        now = timezone.now()
        job = StatisticsExport.objects.create(owner=self.admin, expires_at=now, filters={})
        self.assertEqual(self.client.post(self.url, self.params).status_code, 409)
        self.assertTrue(ExportAudit.objects.filter(action="generate", result="busy").exists())
        StatisticsExport.objects.filter(pk=job.pk).update(created_at=now-timedelta(hours=1))
        with patch("tickets.statistics_exports.csv_payload", side_effect=ValueError("超限")):
            self.assertContains(self.client.post(self.url, self.params), "超限", status_code=400)
        self.assertTrue(ExportAudit.objects.filter(action="generate", result="超限").exists())
        self.assertTrue(ExportAudit.objects.filter(
            action="generate", result="interrupted", export_id_requested=job.pk).exists())
        self.assertEqual(self.client.post(self.url, self.params).status_code, 302)
        ready = StatisticsExport.objects.get(state="ready")
        ready_audit = ExportAudit.objects.get(action="generate", result="ready")
        self.assertEqual(ready_audit.export_id_requested, ready.pk)
        self.assertIn("snapshot_at", ready_audit.filters)
        self.assertEqual(ExportAudit.objects.filter(action="generate", result="started").count(), 2)
        StatisticsExport.objects.filter(pk=ready.pk).update(expires_at=now)
        self.assertEqual(self.client.get(reverse("core:statistics_download", args=[ready.pk])).status_code, 410)
        self.assertTrue(ExportAudit.objects.filter(
            action="download", result="unavailable", export_id_requested=ready.pk).exists())
        call_command("cleanup_statistics_exports")
        ready.refresh_from_db()
        self.assertIsNone(ready.payload)
        job.refresh_from_db()
        self.assertEqual(job.state, "interrupted")

    def test_real_workflow_exports_numeric_rating_without_comment(self):
        ticket = self.create_valid_ticket()
        accepted = accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=self.maintenance)
        started_at = accepted.created_at
        with patch("django.utils.timezone.now", return_value=started_at):
            in_progress = start_repair(
                ticket_id=accepted.pk, actor=self.maintenance, version=accepted.repair_version)
        with patch("django.utils.timezone.now", return_value=started_at + timedelta(hours=2)):
            pending = submit_repair_result(
                ticket_id=in_progress.pk, actor=self.maintenance,
                version=in_progress.repair_version, content="更换损坏部件并测试正常。",
            )
        result = pending.repair_results.order_by("-round_number").first()
        completed = confirm_repair_result(
            ticket_id=pending.pk, actor=self.student, version=pending.repair_version,
            result_id=result.pk, decision="resolved",
        )
        submit_rating(ticket_id=completed.pk, actor=self.student, stars=5, comment="包含私人信息的评语")
        hide_comment(ticket_id=completed.pk, actor=self.admin, reason="保护隐私")

        page = self.client.get(reverse("core:statistics"), self.params)
        self.assertEqual(page.context["statistics"]["hours"], "2.00")
        self.assertEqual(page.context["statistics"]["satisfaction"], "5.0 / 5，来自 1 条评价")
        self.assertEqual(page.context["statistics"]["duration_missing"], 0)
        response = self.client.post(self.url, self.params, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "包含私人信息的评语")
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        overall = dict(zip(rows[0], rows[1]))
        self.assertEqual(overall["平均维修时长（小时）"], "2.00")
        self.assertEqual(overall["满意度"], "5.0")
        self.assertEqual(overall["评价数"], "1")
        self.assertEqual(overall["完成率"], "100.00%")

    def test_daily_group_includes_rework_wait_and_pending_cancellation(self):
        ticket = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin,
                                          worker=self.maintenance)
        start = timezone.now()
        with patch("django.utils.timezone.now", return_value=start):
            ticket = start_repair(ticket_id=ticket.pk, actor=self.maintenance, version=ticket.repair_version)
        for hour, decision in ((1, "unresolved"), (4, "resolved")):
            with patch("django.utils.timezone.now", return_value=start + timedelta(hours=hour)):
                ticket = submit_repair_result(ticket_id=ticket.pk, actor=self.maintenance,
                                              version=ticket.repair_version, content="维修记录")
            result = ticket.repair_results.order_by("-round_number").first()
            with patch("django.utils.timezone.now", return_value=start + timedelta(hours=hour + 1)):
                ticket = confirm_repair_result(ticket_id=ticket.pk, actor=self.student, result_id=result.pk,
                                               version=ticket.repair_version, decision=decision, reason="复核结果")
        queued = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=None)
        submit_cancellation(ticket=queued, actor=self.student)
        response = self.client.post(self.url, self.params, follow=True)
        rows = csv.DictReader(io.StringIO(response.content.decode("utf-8-sig")))
        group, = [row for row in rows if row["汇总维度"] == "创建日分组"]
        self.assertEqual(group["工单数"], "2")
        self.assertEqual(group["取消待审"], "1")
        self.assertEqual(group["完成率"], "50.00%")
        self.assertEqual(group["平均维修时长（小时）"], "4.00")

    def test_baseline_metrics(self):
        metric = Metrics()
        start = timezone.now()
        for status in ["completed"] * 6 + ["cancelled"] * 2 + ["in_progress"] * 2:
            metric.add({"status":status, "cancellation_pending":False, "first_start":start,
                        "last_result":start+timedelta(hours=1), "rating__stars":None})
        self.assertEqual(metric.summary()["completion"], "75.00%")
        self.assertEqual(metric.summary()["hours"], "1.00")
        self.assertEqual(metric.summary()["satisfaction"], "暂无评价")
        self.assertEqual(metric.summary()["satisfaction_score"], "")
        for score in [5]*12+[4]*8:
            metric.add({"status":"completed", "cancellation_pending":False, "first_start":start,
                        "last_result":start+timedelta(hours=1), "rating__stars":score})
        self.assertEqual(metric.summary()["satisfaction"], "4.6 / 5，来自 20 条评价")

    def test_csv_limits_and_private_owner(self):
        from .statistics import ticket_statistics
        from .statistics_exports import csv_payload

        report = ticket_statistics(export=True)
        report["workers"] = [{"name": "维修人员", "count": 1}] * 9999
        with self.assertRaisesMessage(ValueError, "10000 行"):
            csv_payload(report)
        report["workers"] = [{"name": "甲" * (4 * 1024 * 1024), "count": 1}]
        with self.assertRaisesMessage(ValueError, "10 MiB"):
            csv_payload(report)
        self.client.post(self.url, self.params)
        job = StatisticsExport.objects.get()
        User.objects.filter(pk=self.teacher.pk).update(role="admin", approval_status="approved")
        self.client.force_login(self.teacher)
        link = reverse("core:statistics_download", args=[job.pk])
        self.assertEqual(self.client.get(link).status_code, 403)
        self.assertTrue(ExportAudit.objects.filter(actor=self.teacher, result="forbidden", export_id_requested=job.pk).exists())
