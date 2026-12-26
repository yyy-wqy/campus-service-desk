import csv
import io
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from .models import ExportAudit, StatisticsExport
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
        self.assertEqual(rows[2][2], '\'=测试,"北楼"\n第二层')
        job = StatisticsExport.objects.get()
        link = reverse("core:statistics_download", args=[job.pk])
        self.assertTrue(ExportAudit.objects.filter(action="download", result="ok").exists())
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(link).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.params).status_code, 403)
        self.client.force_login(self.admin)
        User.objects.filter(pk=self.admin.pk).update(role="teacher")
        self.assertEqual(self.client.get(link).status_code, 403)

    def test_limits_expiry_and_retry(self):
        self.assertEqual(self.client.post(self.url, {"start_date":"2026-01-01", "end_date":"2026-02-01"}).status_code, 400)
        now = timezone.now()
        job = StatisticsExport.objects.create(owner=self.admin, expires_at=now, filters={})
        self.assertEqual(self.client.post(self.url, self.params).status_code, 409)
        StatisticsExport.objects.filter(pk=job.pk).update(created_at=now-timedelta(hours=1))
        with patch("tickets.statistics_exports.csv_payload", side_effect=ValueError("超限")):
            self.assertEqual(self.client.post(self.url, self.params).status_code, 400)
        self.assertEqual(self.client.post(self.url, self.params).status_code, 302)
        ready = StatisticsExport.objects.get(state="ready")
        StatisticsExport.objects.filter(pk=ready.pk).update(expires_at=now)
        self.assertEqual(self.client.get(reverse("core:statistics_download", args=[ready.pk])).status_code, 410)
        call_command("cleanup_statistics_exports")
        ready.refresh_from_db()
        self.assertIsNone(ready.payload)
        job.refresh_from_db()
        self.assertEqual(job.state, "interrupted")

    def test_baseline_metrics(self):
        metric = Metrics()
        start = timezone.now()
        for status in ["completed"] * 6 + ["cancelled"] * 2 + ["in_progress"] * 2:
            metric.add({"status":status, "cancellation_pending":False, "first_start":start,
                        "last_result":start+timedelta(hours=1), "rating__stars":None})
        self.assertEqual(metric.summary()["completion"], "75.00%")
        self.assertEqual(metric.summary()["hours"], "1.00")
        self.assertEqual(metric.summary()["satisfaction"], "暂无评价")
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
