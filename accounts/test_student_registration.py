from concurrent.futures import ThreadPoolExecutor
import re

from django.core import mail
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from .models import RegistrationEmailCode, StudentRosterEntry, User
from .student_registration import STUDENT_REGISTRATION_GENERIC_ERROR
from .test_registration_support import (
    add_roster_entry,
    request_student_code,
    student_payload,
)


PASSWORD = "Campus!Repair-2026"
GENERIC_CODE_MESSAGE = "请核对学号和姓名是否与学院学生名单一致。"


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class StudentRegistrationTests(TestCase):
    def test_async_code_request_keeps_roster_and_delivery_status_private(self):
        add_roster_entry("000000000121", "模拟甲", reserved_email="test121@example.invalid")
        url = reverse("accounts:register")
        payload = {"action": "send_code", "username": "000000000121", "real_name": "模拟甲"}
        result = self.client.post(url, payload, HTTP_ACCEPT="application/json")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(GENERIC_CODE_MESSAGE, result.json()["message"])
        self.assertNotIn("test121@example.invalid", str(result.json()))
        for name in ("模拟甲", "不匹配"):
            repeated = self.client.post(url, {**payload, "real_name": name}, HTTP_ACCEPT="application/json")
            self.assertEqual(repeated.json(), result.json())
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotContains(self.client.get(url), GENERIC_CODE_MESSAGE)

    def test_async_code_request_returns_input_errors_without_sending_mail(self):
        result = self.client.post(reverse("accounts:register"), {
            "action": "send_code", "username": "123", "real_name": "",
        }, HTTP_ACCEPT="application/json")
        self.assertEqual(result.status_code, 400)
        self.assertIn("学号", result.json()["message"])
        self.assertIn("姓名", result.json()["message"])
        self.assertEqual(len(mail.outbox), 0)

    def test_send_code_keeps_scalar_values_and_does_not_echo_secrets(self):
        add_roster_entry("000000000121", "模拟甲", reserved_email="test121@example.invalid")
        identity = {"role": "student", "username": "000000000121", "real_name": "模拟甲",
                    "phone": "13800138121", "email": ""}
        response = self.client.post(reverse("accounts:register"), {
            **identity, "action": "send_code", "password1": PASSWORD, "verification_code": "012345",
        })
        form = response.context["form"]
        for name, value in identity.items():
            self.assertEqual(form[name].value(), value)
        self.assertNotIn("password1", form.initial)
        self.assertNotIn("verification_code", form.initial)
        self.assertNotContains(response, "test121@example.invalid")
        self.assertNotContains(response, PASSWORD)

    def request_code(self, student_number, name, email=""):
        return request_student_code(
            self.client, student_number=student_number, name=name, email=email,
        )

    def test_code_uses_self_provided_email_without_a_reserved_address(self):
        add_roster_entry("000000000101", "虚构甲")
        response = self.client.post(reverse("accounts:register"), {
            "action": "send_code", "role": "student",
            "username": "000000000101", "real_name": "虚构甲",
            "email": "self@example.invalid",
        })
        self.assertContains(response, GENERIC_CODE_MESSAGE)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["self@example.invalid"])
        self.assertEqual(RegistrationEmailCode.objects.count(), 1)

    def test_reserved_email_is_the_only_target_and_is_not_disclosed(self):
        add_roster_entry("000000000102", "虚构乙", reserved_email="reserved@example.invalid")
        response = self.client.post(reverse("accounts:register"), {
            "action": "send_code", "role": "student",
            "username": "000000000102", "real_name": "虚构乙",
            "email": "not-an-email",
        })
        self.assertContains(response, GENERIC_CODE_MESSAGE)
        self.assertNotContains(response, "reserved@example.invalid")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["reserved@example.invalid"])
        code = re.search(r"[0-9]{6}", mail.outbox[0].body)[0]
        response = self.client.post(reverse("accounts:register"), student_payload(
            "000000000102", "虚构乙", "13800138102", PASSWORD, code, email="attacker@example.invalid",
        ))
        self.assertRedirects(response, reverse("accounts:login"))
        self.assertEqual(
            User.objects.get(username="000000000102").email, "reserved@example.invalid",
        )

    def test_self_email_format_is_validated_as_user_input(self):
        add_roster_entry("000000000108", "虚构辛")
        response = self.client.post(reverse("accounts:register"), {
            "action": "send_code", "role": "student",
            "username": "000000000108", "real_name": "虚构辛",
            "email": "not-an-email",
        })
        self.assertContains(response, GENERIC_CODE_MESSAGE)
        self.assertEqual(len(mail.outbox), 0)
        add_roster_entry("000000000109", "虚构壬")
        code = self.request_code("000000000109", "虚构壬", "student109@example.invalid")
        response = self.client.post(reverse("accounts:register"), student_payload(
            "000000000109", "虚构壬", "13800138109", PASSWORD, code,
            email="not-an-email",
        ))
        self.assertEqual(response.status_code, 200)
        self.assertIn("email", response.context["form"].errors)
        self.assertFalse(User.objects.filter(username="000000000109").exists())

    def test_mismatch_inactive_review_registered_and_email_conflict_send_no_code(self):
        add_roster_entry("000000000103", "虚构丙")
        add_roster_entry("000000000104", "虚构丁", active=False)
        add_roster_entry("000000000105", "虚构戊", review_required=True)
        add_roster_entry("000000000106", "虚构己")
        User.objects.create_user(
            username="000000000106", password=PASSWORD, role="student", approval_status="approved",
        )
        add_roster_entry("000000000107", "虚构庚")
        User.objects.create_user(
            username="existing-email-owner", password=PASSWORD, email="used@example.invalid",
        )
        cases = (
            ("000000000103", "错误姓名", "self@example.invalid"),
            ("000000000104", "虚构丁", "self@example.invalid"),
            ("000000000105", "虚构戊", "self@example.invalid"),
            ("000000000106", "虚构己", "self@example.invalid"),
            ("000000000107", "虚构庚", "used@example.invalid"),
        )
        for student_number, name, email in cases:
            with self.subTest(student_number=student_number):
                self.assertIsNone(self.request_code(student_number, name, email))
                self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(RegistrationEmailCode.objects.count(), 0)

    def test_self_provided_email_cannot_use_another_rosters_reserved_email(self):
        add_roster_entry("000000000131", "虚构甲")
        add_roster_entry("000000000132", "虚构乙", reserved_email="taken@example.invalid")
        self.assertIsNone(self.request_code("000000000131", "虚构甲", "taken@example.invalid"))
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(RegistrationEmailCode.objects.count(), 0)

    def test_final_registration_failures_are_indistinguishable(self):
        add_roster_entry("000000000134", "正确姓名")
        add_roster_entry("000000000135", "停用学生", active=False)
        add_roster_entry("000000000136", "复核学生", review_required=True)
        add_roster_entry("000000000137", "已注册学生")
        User.objects.create_user(
            username="000000000137", password=PASSWORD, role="student",
            approval_status="approved", phone="13900139001", email="existing-account@example.invalid",
        )
        add_roster_entry("000000000138", "邮箱冲突")
        User.objects.create_user(
            username="existing-email-user", password=PASSWORD,
            phone="13900139002", email="used@example.invalid",
        )
        add_roster_entry("000000000139", "预留冲突")
        add_roster_entry("000000000140", "他人预留", reserved_email="held@example.invalid")
        add_roster_entry("000000000141", "无邮箱")
        add_roster_entry("000000000142", "有效名单学生")
        cases = (
            ("000000000133", "名单外学生", "case@example.invalid"),
            ("000000000134", "错误姓名", "case@example.invalid"),
            ("000000000135", "停用学生", "case@example.invalid"),
            ("000000000136", "复核学生", "case@example.invalid"),
            ("000000000137", "已注册学生", "case@example.invalid"),
            ("000000000138", "邮箱冲突", "used@example.invalid"),
            ("000000000139", "预留冲突", "held@example.invalid"),
            ("000000000141", "无邮箱", ""),
            ("000000000142", "有效名单学生", "case@example.invalid"),
        )
        for number, name, email in cases:
            with self.subTest(number=number):
                response = self.client.post(reverse("accounts:register"), student_payload(
                    number, name, "13800138131", PASSWORD, "123456", email=email,
                ))
                self.assertEqual(response.status_code, 200)
                errors = response.context["form"].errors
                self.assertEqual(set(errors), {"__all__"})
                self.assertEqual(errors["__all__"], [STUDENT_REGISTRATION_GENERIC_ERROR])
                expected_count = 1 if number == "000000000137" else 0
                self.assertEqual(User.objects.filter(username=number).count(), expected_count)

    def test_malformed_code_format_is_reported_independently_of_roster_match(self):
        add_roster_entry("000000000143", "有效名单")
        for number, name in (("000000000143", "有效名单"), ("000000000144", "名单外")):
            with self.subTest(number=number):
                response = self.client.post(reverse("accounts:register"), student_payload(
                    number, name, "13800138143", PASSWORD, "12", email="case@example.invalid",
                ))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(set(response.context["form"].errors), {"verification_code"})
                self.assertEqual(
                    response.context["form"].errors["verification_code"],
                    ["请输入 6 位数字验证码。"],
                )

    def test_valid_code_creates_student_from_roster_fields_and_code_is_single_use(self):
        add_roster_entry(
            "000000000111", "虚构学生",
            college="计算机学院", major="软件工程", class_name="2026级1班", grade="2026",
        )
        code = self.request_code("000000000111", "虚构学生", "student@example.invalid")
        self.assertIsNotNone(code)
        response = self.client.post(reverse("accounts:register"), student_payload(
            "000000000111", "虚构学生", "13800138011", PASSWORD, code,
            email="student@example.invalid",
            department="伪造学院", organization_number="FORGED", approval_status="rejected",
            is_staff="true", is_superuser="true",
        ))
        self.assertRedirects(response, reverse("accounts:login"))
        user = User.objects.get(username="000000000111")
        self.assertEqual(
            (user.role, user.approval_status, user.real_name, user.department,
             user.phone, user.email),
            ("student", "approved", "虚构学生", "计算机学院", "13800138011", "student@example.invalid"),
        )
        self.assertTrue(user.check_password(PASSWORD))
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        code_record = RegistrationEmailCode.objects.get()
        self.assertFalse(code_record.usable)
        self.assertNotIn(code, repr(RegistrationEmailCode.objects.values().get()))

        replay = self.client.post(reverse("accounts:register"), student_payload(
            "000000000111", "虚构学生", "13800138012", PASSWORD, code,
            email="student@example.invalid",
        ))
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(
            replay.context["form"].errors["__all__"], [STUDENT_REGISTRATION_GENERIC_ERROR],
        )
        self.assertEqual(User.objects.filter(username="000000000111").count(), 1)

    def test_wrong_code_commits_failure_count_and_correct_code_still_works(self):
        add_roster_entry("000000000112", "虚构学生二")
        code = self.request_code("000000000112", "虚构学生二", "student2@example.invalid")
        wrong = "000000" if code != "000000" else "111111"
        response = self.client.post(reverse("accounts:register"), student_payload(
            "000000000112", "虚构学生二", "13800138012", PASSWORD, wrong,
            email="student2@example.invalid",
        ))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].errors["__all__"], [STUDENT_REGISTRATION_GENERIC_ERROR],
        )
        self.assertNotIn("verification_code", response.context["form"].errors)
        self.assertFalse(User.objects.filter(username="000000000112").exists())
        self.assertEqual(RegistrationEmailCode.objects.get().failures, 1)

        response = self.client.post(reverse("accounts:register"), student_payload(
            "000000000112", "虚构学生二", "13800138012", PASSWORD, code,
            email="student2@example.invalid",
        ))
        self.assertRedirects(response, reverse("accounts:login"))
        self.assertTrue(User.objects.filter(username="000000000112").exists())

    def test_roster_change_after_code_issue_blocks_old_code(self):
        add_roster_entry("000000000113", "虚构学生三", reserved_email="old@example.invalid")
        code = self.request_code("000000000113", "虚构学生三", "")
        StudentRosterEntry.objects.filter(student_number="000000000113").update(
            reserved_email="new@example.invalid",
        )
        response = self.client.post(reverse("accounts:register"), student_payload(
            "000000000113", "虚构学生三", "13800138013", PASSWORD, code,
        ))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].errors["__all__"], [STUDENT_REGISTRATION_GENERIC_ERROR],
        )
        self.assertFalse(User.objects.filter(username="000000000113").exists())

        add_roster_entry("000000000114", "虚构学生四")
        code = self.request_code("000000000114", "虚构学生四", "student4@example.invalid")
        StudentRosterEntry.objects.filter(student_number="000000000114").update(name="名单已更正")
        response = self.client.post(reverse("accounts:register"), student_payload(
            "000000000114", "虚构学生四", "13800138014", PASSWORD, code,
            email="student4@example.invalid",
        ))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].errors["__all__"], [STUDENT_REGISTRATION_GENERIC_ERROR],
        )
        self.assertFalse(User.objects.filter(username="000000000114").exists())

    def test_deactivated_or_review_flagged_roster_blocks_registration_after_code(self):
        for number, name, flag in (
            ("000000000115", "虚构学生五", "active"),
            ("000000000116", "虚构学生六", "review"),
        ):
            with self.subTest(flag=flag):
                add_roster_entry(number, name)
                code = self.request_code(number, name, f"{number}@example.invalid")
                if flag == "active":
                    StudentRosterEntry.objects.filter(student_number=number).update(active=False)
                else:
                    StudentRosterEntry.objects.filter(student_number=number).update(
                        review_required=True, review_reason="待核实",
                    )
                response = self.client.post(reverse("accounts:register"), student_payload(
                    number, name, f"13800138{number[-3:]}", PASSWORD, code,
                    email=f"{number}@example.invalid",
                ))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context["form"].errors["__all__"], [STUDENT_REGISTRATION_GENERIC_ERROR],
                )
                self.assertFalse(User.objects.filter(username=number).exists())

    def test_existing_account_is_never_automatically_rebound(self):
        entry = add_roster_entry("000000000117", "原名单姓名")
        user = User.objects.create_user(
            username=entry.student_number, password=PASSWORD, role="student",
            approval_status="approved", real_name="原账号姓名",
            email="original@example.invalid",
        )
        StudentRosterEntry.objects.filter(pk=entry.pk).update(
            name="新名单姓名", reserved_email="new@example.invalid",
        )
        self.assertIsNone(self.request_code("000000000117", "新名单姓名", ""))
        self.assertEqual(len(mail.outbox), 0)
        response = self.client.post(reverse("accounts:register"), student_payload(
            "000000000117", "新名单姓名", "13800138017", PASSWORD, "123456",
            email="new@example.invalid",
        ))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].errors["__all__"], [STUDENT_REGISTRATION_GENERIC_ERROR],
        )
        user.refresh_from_db()
        self.assertEqual((user.real_name, user.email), ("原账号姓名", "original@example.invalid"))
        self.assertEqual(User.objects.filter(username=entry.student_number).count(), 1)

    def test_student_cannot_change_name_or_student_number_through_profile(self):
        add_roster_entry("000000000118", "名单姓名", college="名单学院", major="名单专业")
        user = User.objects.create_user(
            username="000000000118", password=PASSWORD, role="student",
            approval_status="approved", real_name="名单姓名",
        )
        self.client.force_login(user)
        page = self.client.get(reverse("accounts:profile"))
        self.assertContains(page, "名单姓名")
        self.assertContains(page, "名单学院")
        self.assertContains(page, "名单专业")
        response = self.client.post(reverse("accounts:profile"), {
            "real_name": "篡改姓名", "username": "999999999999",
            "role": "admin", "approval_status": "rejected",
            "phone": "13800138018", "email": "forged@example.invalid",
        })
        self.assertRedirects(response, reverse("accounts:profile"))
        user.refresh_from_db()
        self.assertEqual(
            (user.real_name, user.username, user.role, user.approval_status, user.phone, user.email),
            ("名单姓名", "000000000118", "student", "approved", "13800138018", ""),
        )


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class ConcurrentStudentRegistrationTests(TransactionTestCase):
    def test_same_code_only_creates_one_account_under_concurrency(self):
        add_roster_entry("000000000121", "并发学生")
        code = request_student_code(
            self.client, student_number="000000000121", name="并发学生",
            email="concurrent@example.invalid",
        )
        payload = student_payload(
            "000000000121", "并发学生", "13800138021", PASSWORD, code,
            email="concurrent@example.invalid",
        )

        def register(_):
            close_old_connections()
            try:
                return Client().post(
                    reverse("accounts:register"), payload,
                ).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(register, range(2)))
        self.assertEqual(sorted(statuses), [200, 302])
        self.assertEqual(User.objects.filter(username="000000000121").count(), 1)
