from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from .models import RosterImportBatch, StudentRosterAudit, StudentRosterEntry, User
from .roster_services import (
    ROSTER_FIELDS,
    ROSTER_HEADERS,
    save_manual_roster_entry,
    validate_roster_raw,
)


PASSWORD = "Campus!Repair-2026"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def roster_upload(rows, *, headers=ROSTER_HEADERS, sheet_title="名单"):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title
    sheet.append(list(headers))
    for row in rows:
        sheet.append(list(row))
    stream = BytesIO()
    workbook.save(stream)
    return SimpleUploadedFile("synthetic-roster.xlsx", stream.getvalue(), content_type=XLSX_TYPE)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class StudentRosterAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username="roster-admin", password=PASSWORD, role="admin", approval_status="approved",
        )
        cls.student = User.objects.create_user(
            username="roster-student", password=PASSWORD, role="student", approval_status="approved",
        )

    def login_admin(self):
        self.client.force_login(self.admin)

    def test_template_download_is_admin_only_and_has_no_sample_data(self):
        self.assertEqual(self.client.get(reverse("accounts:student_roster_template")).status_code, 302)
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse("accounts:student_roster_template")).status_code, 403)
        self.assertEqual(self.client.get(reverse("accounts:student_roster")).status_code, 403)
        self.login_admin()
        response = self.client.get(reverse("accounts:student_roster_template"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], XLSX_TYPE)
        self.assertIn("attachment", response["Content-Disposition"])
        workbook = load_workbook(BytesIO(response.content), data_only=True)
        self.assertIn("名单", workbook.sheetnames)
        self.assertIn("填写说明", workbook.sheetnames)
        self.assertEqual(tuple(cell.value for cell in workbook["名单"][1]), ROSTER_HEADERS)
        self.assertEqual(workbook["名单"].max_row, 1)
        self.assertEqual(workbook["名单"].column_dimensions["A"].number_format, "@")

    def test_admin_imports_fabricated_roster_preserving_leading_zeroes(self):
        self.login_admin()
        upload = roster_upload([
            ("000000000001", "虚构甲", "计算机学院", "软件工程", "2026级1班", "2026", "Alice@Example.INVALID"),
            ("000000000002", "虚构乙", "", "", "", "", ""),
        ])
        response = self.client.post(reverse("accounts:student_roster_import"), {"file": upload})
        batch = RosterImportBatch.objects.get()
        self.assertRedirects(
            response, reverse("accounts:student_roster_import_detail", args=[batch.pk]),
        )
        self.assertEqual((batch.total_rows, batch.created_count, batch.updated_count, batch.error_count),
                         (2, 2, 0, 0))
        first = StudentRosterEntry.objects.get(student_number="000000000001")
        self.assertEqual((first.name, first.college, first.major, first.class_name, first.grade),
                         ("虚构甲", "计算机学院", "软件工程", "2026级1班", "2026"))
        self.assertEqual(first.reserved_email, "alice@example.invalid")
        self.assertEqual(StudentRosterEntry.objects.get(student_number="000000000002").name, "虚构乙")
        self.assertEqual(StudentRosterAudit.objects.filter(action="import_create").count(), 2)
        detail = self.client.get(reverse("accounts:student_roster_import_detail", args=[batch.pk]))
        self.assertContains(detail, "新增 2")
        self.assertContains(detail, "000000000001")

    def test_error_rows_feedback_and_do_not_overwrite_valid_entries(self):
        StudentRosterEntry.objects.create(
            student_number="000000000010", name="原姓名", college="原学院",
        )
        self.login_admin()
        upload = roster_upload([
            ("000000000010", "被改姓名", "新学院", "", "", "", "not-an-email"),
            ("000000000011", "有效甲", "学院", "专业", "班级", "2026", "same@example.invalid"),
            ("000000000011", "重复乙", "", "", "", "", ""),
            ("000000000012", "", "", "", "", "", ""),
            (13, "数字学号", "", "", "", "", ""),
            ("000000000013", "有效乙", "", "", "", "", "same@example.invalid"),
            ("000000000014", "有效丙", "", "", "", "", "other@example.invalid"),
        ])
        response = self.client.post(reverse("accounts:student_roster_import"), {"file": upload})
        batch = RosterImportBatch.objects.get()
        self.assertRedirects(response, reverse("accounts:student_roster_import_detail", args=[batch.pk]))
        self.assertEqual((batch.total_rows, batch.created_count, batch.error_count), (7, 2, 5))
        self.assertEqual({error["row"] for error in batch.errors}, {2, 4, 5, 6, 7})
        messages = " ".join(error["message"] for error in batch.errors)
        for text in ("学号必须以文本格式填写", "重复", "姓名必填", "预留邮箱格式无效"):
            self.assertIn(text, messages)
        original = StudentRosterEntry.objects.get(student_number="000000000010")
        self.assertEqual((original.name, original.college), ("原姓名", "原学院"))
        self.assertTrue(StudentRosterEntry.objects.filter(student_number="000000000011").exists())
        self.assertTrue(StudentRosterEntry.objects.filter(student_number="000000000014").exists())
        self.assertEqual(StudentRosterEntry.objects.count(), 3)

    def test_import_rejects_wrong_headers_and_non_xlsx_uploads(self):
        self.login_admin()
        upload = roster_upload([("000000000001", "虚构甲")], headers=("学号", "姓名"))
        self.client.post(reverse("accounts:student_roster_import"), {"file": upload})
        batch = RosterImportBatch.objects.get()
        self.assertEqual(batch.error_count, 1)
        self.assertIn("表头", batch.errors[0]["message"])
        self.assertFalse(StudentRosterEntry.objects.exists())
        response = self.client.post(reverse("accounts:student_roster_import"), {
            "file": SimpleUploadedFile("roster.csv", b"not excel", content_type="text/csv"),
        }, follow=True)
        self.assertContains(response, "仅支持 .xlsx")
        self.assertEqual(RosterImportBatch.objects.count(), 1)

    def test_manual_create_edit_and_duplicate_validation(self):
        self.login_admin()
        create_url = reverse("accounts:student_roster_create")
        data = {
            "student_number": "000000000021", "name": "手工甲", "college": "手工学院",
            "major": "手工专业", "class_name": "手工班", "grade": "2026",
            "reserved_email": "", "active": "on",
        }
        response = self.client.post(create_url, data)
        entry = StudentRosterEntry.objects.get(student_number="000000000021")
        self.assertRedirects(response, reverse("accounts:student_roster_detail", args=[entry.pk]))
        self.assertEqual(StudentRosterAudit.objects.filter(entry=entry, action="create").count(), 1)
        duplicate = self.client.post(create_url, data)
        self.assertEqual(duplicate.status_code, 200)
        self.assertIn("student_number", duplicate.context["form"].errors)
        self.assertEqual(StudentRosterEntry.objects.count(), 1)

        edit_url = reverse("accounts:student_roster_edit", args=[entry.pk])
        edit_page = self.client.get(edit_url)
        posted_version = edit_page.context["form"]["version"].value()
        self.assertTrue(posted_version)
        response = self.client.post(edit_url, {
            **data, "name": "手工甲更正", "college": "更正学院",
            "reserved_email": " corrected@example.invalid ",
            "version": posted_version,
        })
        self.assertRedirects(response, reverse("accounts:student_roster_detail", args=[entry.pk]))
        entry.refresh_from_db()
        self.assertEqual((entry.name, entry.college, entry.reserved_email),
                         ("手工甲更正", "更正学院", "corrected@example.invalid"))
        audit = StudentRosterAudit.objects.get(entry=entry, action="update")
        self.assertIn("更正学院", audit.detail)

        reserved_conflict = StudentRosterEntry.objects.create(
            student_number="000000000022", name="已有邮箱", reserved_email="other-existing@example.invalid",
        )
        response = self.client.post(edit_url, {
            **data, "name": "手工甲更正", "college": "更正学院",
            "reserved_email": reserved_conflict.reserved_email,
            "version": entry.updated_at.isoformat(),
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("reserved_email", response.context["form"].errors)

    def test_registered_entry_cannot_change_student_number(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000023", name="已注册学生")
        linked = User.objects.create_user(
            username=entry.student_number, password=PASSWORD,
            role="student", approval_status="approved",
        )
        self.login_admin()
        response = self.client.post(reverse("accounts:student_roster_edit", args=[entry.pk]), {
            "student_number": "000000000024", "name": "已注册学生",
            "active": "on", "version": entry.updated_at.isoformat(),
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("student_number", response.context["form"].errors)
        entry.refresh_from_db()
        self.assertEqual(entry.student_number, "000000000023")
        self.assertEqual(User.objects.get(pk=linked.pk).username, "000000000023")

    def test_toggle_and_impersonation_review_are_audited_and_disable_account(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000031", name="被冒用学生")
        linked = User.objects.create_user(
            username=entry.student_number, password=PASSWORD,
            role="student", approval_status="approved",
        )
        self.login_admin()
        self.client.post(reverse("accounts:student_roster_toggle", args=[entry.pk]), {"reason": "退学"})
        entry.refresh_from_db()
        self.assertFalse(entry.active)
        self.assertTrue(StudentRosterAudit.objects.filter(entry=entry, action="deactivate").exists())
        self.client.post(reverse("accounts:student_roster_toggle", args=[entry.pk]), {})
        entry.refresh_from_db()
        self.assertTrue(entry.active)

        response = self.client.post(reverse("accounts:student_roster_review", args=[entry.pk]), {
            "action": "open", "reason": "疑似他人冒用注册", "disable_account": "1",
        })
        self.assertRedirects(response, reverse("accounts:student_roster_detail", args=[entry.pk]))
        entry.refresh_from_db()
        linked.refresh_from_db()
        self.assertTrue(entry.review_required)
        self.assertEqual(entry.review_reason, "疑似他人冒用注册")
        self.assertFalse(linked.is_active)
        self.assertTrue(StudentRosterAudit.objects.filter(entry=entry, action="review_open").exists())
        self.assertTrue(StudentRosterAudit.objects.filter(entry=entry, action="account_disabled").exists())
        detail = self.client.get(reverse("accounts:student_roster_detail", args=[entry.pk]))
        self.assertContains(detail, "待人工复核")
        self.assertContains(detail, "账号已停用")

        response = self.client.post(reverse("accounts:student_roster_review", args=[entry.pk]), {
            "action": "resolve", "reason": "已核实为本人", "enable_account": "1",
        })
        self.assertRedirects(response, reverse("accounts:student_roster_detail", args=[entry.pk]))
        entry.refresh_from_db()
        linked.refresh_from_db()
        self.assertFalse(entry.review_required)
        self.assertTrue(linked.is_active)
        self.assertTrue(StudentRosterAudit.objects.filter(entry=entry, action="review_resolve").exists())
        self.assertTrue(StudentRosterAudit.objects.filter(entry=entry, action="account_enabled").exists())

    def test_review_requires_reason_and_roster_routes_are_admin_only(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000032", name="待复核学生")
        self.login_admin()
        response = self.client.post(reverse("accounts:student_roster_review", args=[entry.pk]), {
            "action": "open", "reason": "  ",
        }, follow=True)
        self.assertContains(response, "请填写异常或冒用情况说明")
        entry.refresh_from_db()
        self.assertFalse(entry.review_required)

        self.client.force_login(self.student)
        for url in (
            reverse("accounts:student_roster"),
            reverse("accounts:student_roster_template"),
            reverse("accounts:student_roster_detail", args=[entry.pk]),
            reverse("accounts:student_roster_create"),
            reverse("accounts:student_roster_edit", args=[entry.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 403, url)
        for url in (
            reverse("accounts:student_roster_import"),
            reverse("accounts:student_roster_toggle", args=[entry.pk]),
            reverse("accounts:student_roster_review", args=[entry.pk]),
        ):
            self.assertEqual(self.client.post(url, {}).status_code, 403, url)

    def test_list_shows_registration_status_and_filters(self):
        registered = StudentRosterEntry.objects.create(student_number="000000000041", name="已注册学生")
        unregistered = StudentRosterEntry.objects.create(student_number="000000000042", name="未注册学生")
        User.objects.create_user(
            username=registered.student_number, password=PASSWORD,
            role="student", approval_status="approved",
        )
        self.login_admin()
        response = self.client.get(reverse("accounts:student_roster"))
        self.assertContains(response, "已注册")
        self.assertContains(response, "未注册")
        filtered = self.client.get(reverse("accounts:student_roster"), {"status": "registered"})
        self.assertContains(filtered, registered.student_number)
        self.assertNotContains(filtered, unregistered.student_number)
        found = self.client.get(reverse("accounts:student_roster"), {"q": "未注册学生"})
        self.assertContains(found, unregistered.student_number)
        self.assertNotContains(found, registered.student_number)

    def test_manual_edit_rejects_stale_form_after_concurrent_review_or_deactivation(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000071", name="原姓名")
        self.login_admin()
        edit_url = reverse("accounts:student_roster_edit", args=[entry.pk])
        page = self.client.get(edit_url)
        posted_version = page.context["form"]["version"].value()
        self.assertTrue(posted_version)

        # Another administrator deactivates the entry after this page was opened.
        StudentRosterEntry.objects.filter(pk=entry.pk).update(
            active=False, review_required=True, review_reason="并发登记",
            updated_at=entry.updated_at + timedelta(seconds=1),
        )
        response = self.client.post(edit_url, {
            "student_number": entry.student_number, "name": "编辑姓名",
            "active": "on", "version": posted_version,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "已被其他操作修改")
        entry.refresh_from_db()
        self.assertEqual(entry.name, "原姓名")
        self.assertFalse(entry.active)
        self.assertTrue(entry.review_required)
        self.assertEqual(entry.review_reason, "并发登记")

    def test_manual_edit_rechecks_linked_student_inside_save_transaction(self):
        # The student registers after the admin form has validated (so the
        # form-level renumber check saw no account) but before the save
        # transaction runs. Registration does not change the roster version,
        # so only the in-transaction recheck can stop the renumber.
        entry = StudentRosterEntry.objects.create(student_number="000000000074", name="原姓名")
        self.login_admin()
        edit_url = reverse("accounts:student_roster_edit", args=[entry.pk])
        page = self.client.get(edit_url)
        posted_version = page.context["form"]["version"].value()

        from .roster_forms import StudentRosterEntryForm
        original_clean = StudentRosterEntryForm.clean_student_number

        def clean_then_register(form):
            number = original_clean(form)
            User.objects.create_user(
                username=entry.student_number, password=PASSWORD,
                role="student", approval_status="approved",
            )
            return number

        with patch.object(
            StudentRosterEntryForm, "clean_student_number", clean_then_register,
        ):
            response = self.client.post(edit_url, {
                "student_number": "000000000075", "name": "原姓名",
                "active": "on", "version": posted_version,
            })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "已关联学生账号的名单不能更改学号")
        entry.refresh_from_db()
        self.assertEqual(entry.student_number, "000000000074")

    def test_manual_save_does_not_write_review_fields_from_a_stale_object(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000072", name="原姓名")
        stale = StudentRosterEntry.objects.get(pk=entry.pk)
        old_values = {field: getattr(stale, field) for field in ROSTER_FIELDS}
        old_values["active"] = stale.active
        cleaned = dict(old_values)
        cleaned["name"] = "更正姓名"
        StudentRosterEntry.objects.filter(pk=entry.pk).update(
            review_required=True, review_reason="并发标记",
        )
        save_manual_roster_entry(
            stale, cleaned, self.admin, creating=False, old_values=old_values,
        )
        entry.refresh_from_db()
        self.assertEqual(entry.name, "更正姓名")
        self.assertTrue(entry.review_required)
        self.assertEqual(entry.review_reason, "并发标记")

    def test_import_update_preserves_concurrent_review_and_inactive_flags(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000073", name="旧名")
        self.login_admin()
        original_validate = validate_roster_raw

        def validate_and_mark(raw):
            StudentRosterEntry.objects.filter(pk=entry.pk).update(
                active=False, review_required=True, review_reason="导入期间并发标记",
            )
            return original_validate(raw)

        upload = roster_upload([("000000000073", "新名", "", "", "", "", "")])
        with patch("accounts.roster_services.validate_roster_raw", side_effect=validate_and_mark):
            self.client.post(reverse("accounts:student_roster_import"), {"file": upload})
        batch = RosterImportBatch.objects.get()
        self.assertEqual((batch.created_count, batch.updated_count, batch.error_count), (0, 1, 0))
        entry.refresh_from_db()
        self.assertEqual(entry.name, "新名")
        self.assertFalse(entry.active)
        self.assertTrue(entry.review_required)
        self.assertEqual(entry.review_reason, "导入期间并发标记")

    def test_invalid_first_row_does_not_reserve_number_or_email(self):
        self.login_admin()
        upload = roster_upload([
            ("000000000074", "", "", "", "", "", "shared@example.invalid"),
            ("000000000074", "合法甲", "", "", "", "", "shared@example.invalid"),
            ("000000000075", "", "", "", "", "", "second@example.invalid"),
            ("000000000076", "合法乙", "", "", "", "", "second@example.invalid"),
        ])
        self.client.post(reverse("accounts:student_roster_import"), {"file": upload})
        batch = RosterImportBatch.objects.get()
        self.assertEqual((batch.total_rows, batch.created_count, batch.error_count), (4, 2, 2))
        self.assertEqual({error["row"] for error in batch.errors}, {2, 4})
        self.assertEqual(StudentRosterEntry.objects.get(student_number="000000000074").name, "合法甲")
        self.assertEqual(StudentRosterEntry.objects.get(student_number="000000000076").name, "合法乙")
        self.assertEqual(
            StudentRosterEntry.objects.get(student_number="000000000076").reserved_email,
            "second@example.invalid",
        )

    def test_all_error_import_reports_failure_message(self):
        self.login_admin()
        upload = roster_upload([
            ("000000000077", "", "", "", "", "", ""),
            ("bad", "有姓名", "", "", "", "", ""),
        ])
        response = self.client.post(
            reverse("accounts:student_roster_import"), {"file": upload}, follow=True,
        )
        batch = RosterImportBatch.objects.get()
        self.assertEqual((batch.created_count, batch.updated_count, batch.error_count), (0, 0, 2))
        self.assertContains(response, "名单导入失败")
        self.assertNotContains(response, "名单导入已完成")

    def test_account_conflict_entry_can_be_corrected_with_audit(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000078", name="冲突学生")
        User.objects.create_user(
            username=entry.student_number, password=PASSWORD, role="teacher",
            approval_status="approved",
        )
        self.login_admin()
        response = self.client.post(
            reverse("accounts:student_roster_edit", args=[entry.pk]),
            {
                "student_number": "000000000079", "name": "冲突学生", "active": "on",
                "version": entry.updated_at.isoformat(),
            },
        )
        self.assertRedirects(response, reverse("accounts:student_roster_detail", args=[entry.pk]))
        entry.refresh_from_db()
        self.assertEqual(entry.student_number, "000000000079")
        self.assertTrue(User.objects.filter(username="000000000078", role="teacher").exists())
        self.assertTrue(StudentRosterAudit.objects.filter(
            entry=entry, action="update", detail__contains="学号",
        ).exists())

    def test_teacher_with_matching_username_cannot_own_student_reserved_email(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000080", name="冲突学生")
        teacher = User.objects.create_user(
            username=entry.student_number, password=PASSWORD, role="teacher",
            email="teacher-owned@example.invalid", approval_status="approved",
        )
        self.login_admin()
        response = self.client.post(
            reverse("accounts:student_roster_edit", args=[entry.pk]),
            {
                "student_number": entry.student_number, "name": entry.name,
                "reserved_email": teacher.email, "active": "on",
                "version": entry.updated_at.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("reserved_email", response.context["form"].errors)
        entry.refresh_from_db()
        self.assertEqual(entry.reserved_email, "")
        self.assertFalse(StudentRosterAudit.objects.filter(entry=entry, action="update").exists())

    def test_matching_student_account_may_use_own_reserved_email(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000081", name="本人学生")
        student = User.objects.create_user(
            username=entry.student_number, password=PASSWORD, role="student",
            email="own-reserved@example.invalid", approval_status="approved",
        )
        self.login_admin()
        response = self.client.post(
            reverse("accounts:student_roster_edit", args=[entry.pk]),
            {
                "student_number": entry.student_number, "name": entry.name,
                "reserved_email": student.email, "active": "on",
                "version": entry.updated_at.isoformat(),
            },
        )
        self.assertRedirects(response, reverse("accounts:student_roster_detail", args=[entry.pk]))
        entry.refresh_from_db()
        self.assertEqual(entry.reserved_email, "own-reserved@example.invalid")

    def test_import_reserved_email_exception_requires_matching_student_account(self):
        number = "000000000082"
        email = "same-username@example.invalid"
        user = User.objects.create_user(
            username=number, password=PASSWORD, role="teacher",
            email=email, approval_status="approved",
        )
        self.login_admin()
        self.client.post(reverse("accounts:student_roster_import"), {
            "file": roster_upload([(number, "学生甲", "", "", "", "", email)]),
        })
        first = RosterImportBatch.objects.order_by("pk").first()
        self.assertEqual((first.created_count, first.error_count), (0, 1))
        self.assertIn("该预留邮箱已被其他账号使用", first.errors[0]["message"])
        self.assertFalse(StudentRosterEntry.objects.filter(student_number=number).exists())

        User.objects.filter(pk=user.pk).update(role=User.Role.STUDENT)
        self.client.post(reverse("accounts:student_roster_import"), {
            "file": roster_upload([(number, "学生甲", "", "", "", "", email)]),
        })
        second = RosterImportBatch.objects.order_by("-pk").first()
        self.assertEqual((second.created_count, second.error_count), (1, 0))
        self.assertEqual(
            StudentRosterEntry.objects.get(student_number=number).reserved_email, email,
        )

    def test_edit_without_page_version_is_rejected(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000083", name="版本学生")
        self.login_admin()
        for version in (None, "not-a-date", "2026-12-26T00:00:00"):
            with self.subTest(version=version):
                data = {
                    "student_number": entry.student_number, "name": "改名尝试",
                    "active": "on",
                }
                if version is not None:
                    data["version"] = version
                response = self.client.post(
                    reverse("accounts:student_roster_edit", args=[entry.pk]), data,
                )
                self.assertEqual(response.status_code, 200)
                if version is None:
                    self.assertIn("version", response.context["form"].errors)
                else:
                    self.assertContains(response, "已被其他操作修改")
                entry.refresh_from_db()
                self.assertEqual(entry.name, "版本学生")

    def test_roster_admin_actions_require_csrf(self):
        entry = StudentRosterEntry.objects.create(student_number="000000000051", name="CSRF 学生")
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        for url in (
            reverse("accounts:student_roster_toggle", args=[entry.pk]),
            reverse("accounts:student_roster_review", args=[entry.pk]),
            reverse("accounts:student_roster_import"),
        ):
            self.assertEqual(client.post(url, {}).status_code, 403, url)
