from datetime import date, timedelta
from pathlib import Path

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from locations.models import MaintenanceDepartment

from .material_forms import MAX_FILE_SIZE
from .material_services import private_storage, review_application, submit_application
from .models import MaintenanceApplication, MaintenanceMaterial, MaterialRevocation, User
from .test_maintenance_qualifications import PrivateMaterialSetup, image_upload


class MaintenanceSkillsTests(PrivateMaterialSetup, TestCase):
    def structured_material(self, **overrides):
        return self.material("qualification", **{
            "skills": "低压线路检测",
            "qualification_code": MaintenanceMaterial.Code.ELECTRICAL,
            "issuer": "模拟发证机构",
            "certificate_number": "DEMO-001",
            "issued_on": "2026-01-01",
            "expires_on": "2026-12-31",
            **overrides,
        })

    def test_recommendation_requires_current_approval_and_valid_structured_material(self):
        self.material()
        bounded = self.structured_material()
        permanent = self.structured_material(permanent="on")
        legacy = self.material("qualification")
        end = date(2026, 12, 31)

        def eligible(day=end):
            return set(MaintenanceMaterial.objects.eligible_for_recommendation(day))

        self.assertEqual(eligible(), set())
        submit_application(self.app.pk, self.worker)
        self.assertEqual(eligible(), set())
        review_application(self.app.pk, self.admin, "rejected", "模拟拒绝", 1)
        self.assertEqual(eligible(), set())
        url = reverse("accounts:maintenance_review", args=[self.app.pk])
        self.client.force_login(self.admin)
        result = self.client.post(url, {
            "action": "reopen", "result": "needs_more", "reason": "模拟补录", "version": 1,
        })
        self.assertRedirects(result, url)
        submit_application(self.app.pk, self.worker)
        review_application(self.app.pk, self.admin, "approved", "", 2)
        self.assertEqual(eligible(date(2025, 12, 31)), set())
        self.assertEqual(eligible(date(2026, 1, 1)), {bounded, permanent})
        self.assertEqual(eligible(), {bounded, permanent})
        self.assertEqual(eligible(end + timedelta(days=1)), {permanent})
        self.assertNotIn(legacy, eligible())

        revoke_url = reverse("accounts:material_revoke", args=[self.app.pk, permanent.pk])
        for version, reason in [(1, "旧审核页面"), (2, " ")]:
            self.client.post(revoke_url, {"version": version, "reason": reason})
            self.assertFalse(MaterialRevocation.objects.exists())
        self.client.post(revoke_url, {"version": 2, "reason": "模拟证书撤销"})
        self.client.post(revoke_url, {"version": 2, "reason": "重复提交"})
        record = MaterialRevocation.objects.get()
        self.assertEqual((record.version, record.reason, record.reviewer), (2, "模拟证书撤销", self.admin))
        self.assertEqual(eligible(), {bounded})
        self.assertContains(self.client.get(url), "模拟证书撤销")
        self.assertTrue(private_storage().exists(permanent.storage_name))
        MaintenanceApplication.objects.filter(pk=self.app.pk).update(version=3)
        self.assertEqual(eligible(), set())

    def test_department_edit_preserves_history_and_attachment_access(self):
        self.material()
        qualification = self.structured_material()
        review_url = reverse("accounts:maintenance_review", args=[self.app.pk])
        download_url = reverse("accounts:material_download", args=[qualification.pk])
        self.client.force_login(self.worker)
        self.assertContains(self.client.get(reverse("accounts:qualifications")), "尚未绑定")
        self.client.post(reverse("accounts:qualification_submit"))
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.post(review_url, {"result": "approved", "version": 1}), review_url)
        review = self.app.reviews.get()

        old = MaintenanceDepartment.objects.create(name="旧维修部门")
        old.members.add(self.worker)
        new = MaintenanceDepartment.objects.create(name="新维修部门")
        for department, members in [(old, []), (new, [self.worker.pk, self.other.pk])]:
            response = self.client.post(reverse("locations:department_edit", args=[department.pk]), {
                "name": department.name, "is_active": "on", "members": members,
            })
            self.assertRedirects(response, reverse("locations:manage"))

        page = self.client.get(review_url)
        self.assertContains(page, new.name)
        self.assertNotContains(page, old.name)
        self.assertContains(page, qualification.skills)
        self.assertEqual(list(self.worker.maintenance_departments.all()), [new])
        self.assertEqual(MaintenanceApplication.objects.get(worker=self.worker), self.app)
        self.assertEqual(self.app.reviews.get(), review)
        self.assertIn(qualification, review.materials.all())
        unassigned_admin = User.objects.create_user(username="general-admin", role="admin", approval_status="approved")
        for actor in (self.other, unassigned_admin):
            self.client.force_login(actor)
            self.assertEqual(self.client.get(download_url).status_code, 403)
            self.assertEqual(self.client.get(review_url).status_code, 403)
        for actor in (self.worker, self.admin):
            self.client.force_login(actor)
            response = self.client.get(download_url)
            self.assertEqual(response.status_code, 200)
            response.close()
        permission = Permission.objects.get(codename="review_maintenance_material")
        self.admin.user_permissions.remove(permission)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(download_url).status_code, 403)

    def test_private_metadata_is_absent_from_operational_logs(self):
        log_root = Path(self.directory.name) / "logs"
        with override_settings(LOG_ROOT=log_root):
            self.client.force_login(self.worker)
            upload_url = reverse("accounts:qualification_upload")
            rejected = self.client.post(upload_url, {
                "category": "employment",
                "attachment": image_upload("private-over-limit.png", tail=b"x" * MAX_FILE_SIZE),
            })
            self.assertContains(rejected, "单文件不得超过5MB")
            self.assertFalse(self.app.materials.exists())

            self.material()
            accepted = self.client.post(upload_url, {
                "category": "qualification", "name": "模拟证书", "direction": "电气",
                "skills": "private-skill", "qualification_code": MaintenanceMaterial.Code.ELECTRICAL,
                "issuer": "private-issuer", "certificate_number": "private-serial",
                "issued_on": "2026-01-01", "permanent": "on",
                "attachment": image_upload("private-proof.png"),
            })
            self.assertRedirects(accepted, reverse("accounts:qualifications"))
            material = self.app.materials.get(category="qualification")
            self.client.post(reverse("accounts:qualification_submit"))
            self.client.force_login(self.admin)
            review_url = reverse("accounts:maintenance_review", args=[self.app.pk])
            self.client.post(review_url, {"result": "approved", "version": 1, "reason": "private-review-reason"})
            self.client.post(reverse("accounts:maintenance_deactivate", args=[self.worker.pk]), {
                "reason": "private-deactivation-reason",
            })
            download_url = reverse("accounts:material_download", args=[material.pk])
            self.client.force_login(self.worker)
            self.assertEqual(self.client.get(download_url).status_code, 403)
            self.assertTrue(private_storage().exists(material.storage_name))
            self.client.force_login(self.admin)
            self.client.get(download_url).close()

        logs = "\n".join(path.read_text(encoding="utf8") for path in log_root.glob("*.jsonl"))
        self.assertIn('"event": "access_denied"', logs)
        self.assertIn('"route": "accounts:qualification_upload"', logs)
        for value in (
            material.storage_name, material.original_name, material.skills, material.issuer,
            material.certificate_number, "private-over-limit.png", "private-review-reason",
            "private-deactivation-reason",
        ):
            self.assertNotIn(value, logs)
