import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError
from django.utils import timezone
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from locations.models import FaultCategory
from tickets.ai_assist import suggest_category
from tickets.models import AiRequestQuota


def fake_response(content):
    class Resp:
        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": json.dumps(content)}}]}
            ).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    return Resp()


@override_settings(AI_API_KEY="test-key", AI_BASE_URL="https://example.invalid",
                   AI_MODEL="test-model", AI_TIMEOUT=5)
class AiAssistTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.student = User.objects.create_user(
            username="ai1", role="student", approval_status="approved",
            phone="13800000011")
        cls.water = FaultCategory.objects.create(name="水电维修")
        cls.teacher_only = FaultCategory.objects.create(
            name="教学专用设备", is_teacher_only=True)
        cls.url = reverse("tickets:ai_suggest")

    def post(self, description="宿舍水管漏水"):
        return self.client.post(
            self.url, data=json.dumps({"description": description}),
            content_type="application/json")

    def test_suggests_category_for_student(self):
        self.client.force_login(self.student)
        with patch("tickets.ai_assist.urllib.request.urlopen",
                   return_value=fake_response(
                       {"category_id": self.water.pk, "urgent": True,
                        "reason": "漏水影响生活"})):
            response = self.post()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["category_id"], self.water.pk)
        self.assertTrue(data["urgent"])

    def test_rejects_category_outside_allowed_list(self):
        # AI 返回教师专用类别时，学生不可用，必须降级为手动选择。
        with patch("tickets.ai_assist.urllib.request.urlopen",
                   return_value=fake_response(
                       {"category_id": self.teacher_only.pk, "urgent": False,
                        "reason": "x"})):
            self.assertIsNone(suggest_category("投影仪坏了", [self.water]))

    def test_api_failure_falls_back(self):
        self.client.force_login(self.student)
        with patch("tickets.ai_assist.urllib.request.urlopen",
                   side_effect=OSError("down")):
            response = self.post()
        self.assertEqual(response.status_code, 502)

    def test_empty_description_and_anonymous(self):
        self.assertEqual(self.post().status_code, 302)
        self.client.force_login(self.student)
        self.assertEqual(self.post("  ").status_code, 400)

    @override_settings(AI_API_KEY="")
    def test_disabled_without_key(self):
        self.client.force_login(self.student)
        self.assertEqual(self.post().status_code, 503)

    def test_description_is_cut_before_trimming(self):
        self.client.force_login(self.student)
        with patch("tickets.ai_assist.urllib.request.urlopen", return_value=fake_response(
            {"category_id": self.water.pk, "urgent": False}
        )) as send:
            self.assertEqual(self.post(" " * 6 + "水" * 494 + "MARKER").status_code, 200)
            prompt = json.loads(send.call_args.args[0].data)["messages"][0]["content"]
            self.assertIn("水" * 494, prompt)
            self.assertNotIn("MARKER", prompt)
            self.assertEqual(self.post(" " * 500 + "MARKER").status_code, 400)
            send.assert_called_once()

    def test_quota_failure_does_not_call_provider(self):
        self.client.force_login(self.student)
        with patch("tickets.ai_views.take_quota", side_effect=DatabaseError), patch(
            "tickets.ai_views.suggest_category"
        ) as suggest:
            self.assertEqual(self.post().status_code, 503)
            suggest.assert_not_called()

    def test_invalid_model_fields_fall_back(self):
        for pk, urgent in [(True, False), (self.water.pk, "false"), (1.5, True)]:
            with self.subTest(pk=pk, urgent=urgent), patch(
                "tickets.ai_assist.urllib.request.urlopen",
                return_value=fake_response({"category_id": pk, "urgent": urgent}),
            ):
                self.assertIsNone(suggest_category("漏水", [self.water]))

    def test_invalid_input_does_not_call_provider(self):
        self.client.force_login(self.student)
        with patch("tickets.ai_views.suggest_category") as suggest:
            for value in (None, 123, {}, []):
                self.assertEqual(self.post(value).status_code, 400)
            suggest.assert_not_called()

    def test_form_notice_and_disabled_state(self):
        self.client.force_login(self.student)
        url = reverse("tickets:create")
        response = self.client.get(url)
        self.assertContains(response, "外部 AI 服务")
        self.assertContains(response, self.url)
        with self.settings(AI_API_KEY=""):
            self.assertNotContains(self.client.get(url), "ai-suggest-btn")

    def test_rate_limit_stops_provider_calls(self):
        self.client.force_login(self.student)
        with patch("tickets.ai_views.suggest_category", return_value=None) as suggest:
            for _ in range(10):
                self.assertEqual(self.post().status_code, 502)
            self.assertEqual(self.post().status_code, 429)
            self.assertEqual(suggest.call_count, 10)
            AiRequestQuota.objects.filter(user=self.student).update(expires_at=timezone.now())
            self.assertEqual(self.post().status_code, 502)
            self.assertEqual(suggest.call_count, 11)
            self.assertEqual(AiRequestQuota.objects.get(user=self.student).attempts, 1)


class AiProcessTests(SimpleTestCase):
    def run_python(self, *args, **env):
        result = subprocess.run(
            [sys.executable, *args], cwd=settings.BASE_DIR,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings", **env},
            capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout.strip()

    def test_timeout_on_startup(self):
        for raw, expected in (("", 10), ("oops", 10), ("0", 10), ("-3", 10), ("7", 7)):
            with self.subTest(raw=raw):
                output = self.run_python(
                    "-c", "import django; django.setup(); from django.conf import settings; "
                    "print(settings.AI_TIMEOUT)", AI_API_KEY="", AI_TIMEOUT=raw,
                )
                self.assertEqual(output, str(expected).encode())

    def test_two_workers_share_quota(self):
        worker = """
import django, json, sys
django.setup()
from django.test import RequestFactory
from unittest.mock import patch
from accounts.models import User
from tickets.ai_views import ai_suggest

user, _ = User.objects.get_or_create(username="quota", defaults={
    "role": "student", "approval_status": "approved", "phone": "13800000012"
})
request = RequestFactory().post("/", {"description": "water"}, content_type="application/json")
request.user = user
with patch("tickets.ai_views.suggest_category", return_value=None) as suggest:
    statuses = [ai_suggest(request).status_code for _ in range(int(sys.argv[1]))]
    print(json.dumps([statuses, suggest.call_count]))
"""
        with TemporaryDirectory() as directory:
            env = {"DJANGO_DATABASE_PATH": os.path.join(directory, "quota.sqlite3"),
                   "AI_API_KEY": "test-key"}
            self.run_python("manage.py", "migrate", "--noinput", **env)
            first = self.run_python("-c", worker, "6", **env)
            second = self.run_python("-c", worker, "5", **env)
            self.assertEqual(json.loads(first), [[502] * 6, 6])
            self.assertEqual(json.loads(second), [[502] * 4 + [429], 4])
