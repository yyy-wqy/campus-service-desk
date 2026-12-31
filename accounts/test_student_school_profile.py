from django.test import Client, TestCase
from django.urls import reverse

from .models import StudentRosterEntry, User


class StudentSchoolProfileTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.student = User.objects.create_user(
            username="000000000101", role=User.Role.STUDENT,
            approval_status=User.ApprovalStatus.APPROVED,
            real_name="本人姓名", department="原院系", phone="13800138001",
        )
        cls.roster = StudentRosterEntry.objects.create(
            student_number=cls.student.username, name="名单姓名", college="名单学院",
            major="名单专业", class_name="名单班级", grade="名单年级",
        )

    def setUp(self):
        self.profile_url = reverse("accounts:profile")
        self.edit_url = reverse("accounts:student_school_profile")
        self.client.force_login(self.student)

    def test_student_can_save_personal_school_info_without_changing_roster_or_identity(self):
        other = User.objects.create_user(username="000000000102", profile_major="其他专业")
        page = self.client.get(self.profile_url)
        self.assertContains(page, "名单学院")
        self.assertContains(page, "编辑在校信息")
        self.assertContains(self.client.get(self.edit_url), "保存在校信息")

        response = self.client.post(self.edit_url, {
            "profile_college": " 个人学院 ", "profile_major": "个人专业",
            "profile_class_name": "个人班级", "profile_grade": "个人年级",
            "pk": other.pk, "username": other.username, "real_name": "改名",
            "department": "改院系", "phone": "13800138002",
        }, follow=True)
        self.assertRedirects(response, f"{self.profile_url}#school-profile")
        for value in ("个人学院", "个人专业", "个人班级", "个人年级"):
            self.assertContains(response, value)
        self.student.refresh_from_db()
        other.refresh_from_db()
        self.roster.refresh_from_db()
        self.assertEqual(
            (self.student.username, self.student.real_name, self.student.department, self.student.phone),
            ("000000000101", "本人姓名", "原院系", "13800138001"),
        )
        self.assertEqual(other.profile_major, "其他专业")
        self.assertEqual(
            (self.roster.name, self.roster.college, self.roster.major, self.roster.class_name, self.roster.grade),
            ("名单姓名", "名单学院", "名单专业", "名单班级", "名单年级"),
        )

    def test_cleared_personal_value_stays_blank_and_old_accounts_can_edit(self):
        self.client.post(self.edit_url, {"profile_major": "个人专业"})
        self.client.post(self.edit_url, {"profile_major": ""})
        StudentRosterEntry.objects.filter(pk=self.roster.pk).update(major="管理员更新的专业")
        page = self.client.get(self.profile_url)
        self.assertNotContains(page, "管理员更新的专业")
        self.assertNotContains(page, "个人专业")

        legacy = User.objects.create_user(
            username="legacy-student", approval_status=User.ApprovalStatus.APPROVED,
        )
        self.client.force_login(legacy)
        self.assertContains(self.client.get(self.profile_url), "编辑在校信息")
        response = self.client.post(self.edit_url, {"profile_grade": "2026 级"}, follow=True)
        self.assertContains(response, "2026 级")

    def test_prefill_and_clear_one_field_while_roster_changes(self):
        self.student.profile_grade = "个人年级"
        self.student.save(update_fields=["profile_grade"])
        form = self.client.get(self.edit_url).context["school_form"]
        values = {name: form[name].value() for name in form.fields}
        self.assertEqual(values, {
            "profile_college": "名单学院", "profile_major": "名单专业",
            "profile_class_name": "名单班级", "profile_grade": "个人年级",
        })
        data = {**values, **{form.add_initial_prefix(k): v for k, v in values.items()}}
        data["profile_class_name"] = ""
        self.roster.major = "新专业"
        self.roster.save(update_fields=["major"])
        self.client.post(self.edit_url, data)
        self.student.refresh_from_db()
        self.assertIsNone(self.student.profile_major)
        self.assertEqual(self.student.profile_class_name, "")
        self.assertEqual(self.student.profile_grade, "个人年级")
        page = self.client.get(self.profile_url)
        self.assertContains(page, "新专业")
        self.assertNotContains(page, "名单班级")

    def test_invalid_school_info_does_not_save_other_fields(self):
        response = self.client.post(self.edit_url, {
            "profile_grade": "级" * 31, "profile_major": "不应保存",
        })
        self.assertContains(response, "保存在校信息")
        self.assertIn("profile_grade", response.context["school_form"].errors)
        self.student.refresh_from_db()
        self.assertIsNone(self.student.profile_major)

    def test_school_profile_requires_student_login_and_csrf(self):
        strict_client = Client(enforce_csrf_checks=True)
        self.assertEqual(strict_client.get(self.edit_url).status_code, 302)
        strict_client.force_login(self.student)
        self.assertEqual(strict_client.post(self.edit_url, {"profile_major": "新专业"}).status_code, 403)

        teacher = User.objects.create_user(
            username="teacher", role=User.Role.TEACHER, approval_status=User.ApprovalStatus.APPROVED,
        )
        self.client.force_login(teacher)
        self.assertNotContains(self.client.get(self.profile_url), "编辑在校信息")
        self.assertEqual(self.client.get(self.edit_url).status_code, 403)
        self.assertEqual(self.client.post(self.edit_url, {"profile_major": "新专业"}).status_code, 403)
