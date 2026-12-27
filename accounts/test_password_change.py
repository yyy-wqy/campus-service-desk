"""AC-P0-21: self-service password change and credential lifecycle."""
import time
from unittest.mock import patch

from django.contrib.auth import SESSION_KEY
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .models import LoginProtection, User
from .password_change import AccountPasswordChangeForm


class PasswordChangeTests(TestCase):
    old = "Example-Old!91-River"
    new = "Updated!Park-42-Hill"

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="password_test", password=cls.old, role="student",
            approval_status="approved", email="student@example.invalid",
        )
        cls.url = reverse("accounts:password_change")

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_login(self.user)
        self.data = {"old_password": self.old, "new_password1": self.new, "new_password2": self.new}

    def test_login_required_and_method_restriction(self):
        self.assertEqual(self.url, "/accounts/password/")
        for method in ("get", "post"):
            response = getattr(Client(), method)(self.url)
            self.assertRedirects(response, reverse("accounts:login") + "?next=" + self.url)
        self.assertEqual(self.client.put(self.url).status_code, 405)
        self.assertEqual(self.client.delete(self.url).status_code, 405)

    def test_entry_points_private_fields_and_cache(self):
        self.assertContains(self.client.get(reverse("accounts:profile")), self.url, count=2)
        page = self.client.get(self.url)
        self.assertContains(page, 'type="password"', count=3)
        self.assertContains(page, 'autocomplete="current-password"')
        self.assertContains(page, 'autocomplete="new-password"', count=2)
        self.assertIn("no-store", page["Cache-Control"])

    def test_csrf_required(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.user)
        self.assertEqual(browser.post(self.url, self.data).status_code, 403)
        browser.get(self.url)
        response = browser.post(self.url, self.data, HTTP_X_CSRFTOKEN=browser.cookies["csrftoken"].value)
        self.assertRedirects(response, self.url)

    def test_invalid_inputs_keep_password_session_and_hide_values(self):
        original = self.client.session.session_key
        cases = [
            ({"old_password": "Wrong!Example"}, "old_password", "password_incorrect"),
            ({"old_password": ""}, "old_password", "required"),
            ({"new_password1": "abc", "new_password2": "abc"}, "new_password2", "password_too_short"),
            ({"new_password2": "Unmatched!Example"}, "new_password2", "password_mismatch"),
            ({"new_password1": self.old, "new_password2": self.old}, "new_password1", "password_unchanged"),
        ]
        for changes, field, code in cases:
            with self.subTest(code=code):
                response = self.client.post(self.url, {**self.data, **changes})
                self.assertTrue(response.context["form"].has_error(field, code))
                for value in [self.old, self.new, "Wrong!Example", "Unmatched!Example"]:
                    self.assertNotContains(response, value)
                self.user.refresh_from_db()
                self.assertTrue(self.user.check_password(self.old))
                self.assertEqual(self.client.session.session_key, original)

    def test_rotates_current_session_invalidates_other_session_and_reset_link(self):
        other = Client()
        other.force_login(self.user)
        self.user.refresh_from_db()
        link = reverse("accounts:password_reset_confirm", kwargs={
            "uidb64": urlsafe_base64_encode(force_bytes(self.user.pk)),
            "token": default_token_generator.make_token(self.user),
        })
        self.assertTrue(Client().get(link, follow=True).context["validlink"])
        original = self.client.session.session_key
        response = self.client.post(self.url, self.data, follow=True)
        self.assertContains(response, "密码已修改")
        self.assertNotEqual(self.client.session.session_key, original)
        self.assertEqual(self.client.session[SESSION_KEY], str(self.user.pk))
        self.assertEqual(self.client.get(reverse("accounts:profile")).status_code, 200)
        self.assertRedirects(other.get(self.url), reverse("accounts:login") + "?next=" + self.url)
        self.assertNotIn(SESSION_KEY, other.session)
        self.assertFalse(Client().get(link, follow=True).context["validlink"])
        fresh = Client()
        self.assertFalse(fresh.login(username=self.user.username, password=self.old))
        self.assertTrue(fresh.login(username=self.user.username, password=self.new))

    def test_only_current_account_password_changes(self):
        other = User.objects.create_user(username="other", password=self.old, approval_status="approved")
        data = {**self.data, "user_id": other.pk, "username": other.username, "role": "admin"}
        self.assertRedirects(self.client.post(self.url, data), self.url)
        other.refresh_from_db()
        self.user.refresh_from_db()
        self.assertTrue(other.check_password(self.old))
        self.assertTrue(self.user.check_password(self.new))
        self.assertEqual(self.user.role, "student")

    def test_roles_and_restricted_sessions(self):
        for role in User.Role.values:
            with self.subTest(role=role):
                User.objects.filter(pk=self.user.pk).update(role=role)
                self.assertEqual(self.client.get(self.url).status_code, 200)
        for role, status, expected in [
            ("maintenance", "draft", 200), ("maintenance", "needs_more", 403),
            ("teacher", "pending", 403), ("teacher", "rejected", 403),
        ]:
            with self.subTest(role=role, status=status):
                User.objects.filter(pk=self.user.pk).update(role=role, approval_status=status)
                self.assertEqual(self.client.get(self.url).status_code, expected)
                if expected == 403:
                    self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)

    def test_throttle_is_per_account_expires_and_does_not_lock_login(self):
        wrong = {**self.data, "old_password": "Wrong!Example"}
        for _ in range(4):
            self.assertEqual(self.client.post(self.url, wrong).status_code, 200)
        fifth = self.client.post(self.url, wrong)
        self.assertEqual(fifth.status_code, 429)
        self.assertEqual(fifth["Retry-After"], "900")
        self.assertFalse(LoginProtection.objects.exists())
        other = Client()
        self.assertTrue(other.login(username=self.user.username, password=self.old))
        blocked = other.post(self.url, self.data)
        self.assertEqual(blocked.status_code, 429)
        self.assertNotIn(self.new.encode(), blocked.content)
        other.force_login(User.objects.create_user(username="other", password=self.old, approval_status="approved"))
        self.assertRedirects(other.post(self.url, self.data), self.url)
        with patch("time.time", return_value=time.time() + 901):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 302)

    def test_stale_request_cannot_overwrite_a_later_password_change(self):
        validate = AccountPasswordChangeForm.is_valid

        def intervening_change(form):
            valid = validate(form)
            self.user.set_password("Intervening!Update-57")
            self.user.save(update_fields=["password"])
            return valid

        with patch.object(AccountPasswordChangeForm, "is_valid", intervening_change):
            response = self.client.post(self.url, self.data)
        self.assertContains(response, "账号状态或密码已变更")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("Intervening!Update-57"))
