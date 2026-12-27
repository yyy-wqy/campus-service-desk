import math
import time

from django.contrib import messages
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.views import PasswordChangeView
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache

from .models import User


class AccountPasswordChangeForm(PasswordChangeForm):
    error_messages = {
        **PasswordChangeForm.error_messages,
        "password_incorrect": "当前密码错误，请重新输入。",
        "password_mismatch": "两次输入的新密码不一致。",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["old_password"].label = "当前密码"
        self.fields["new_password2"].label = "确认新密码"

    def clean_new_password1(self):
        password = self.cleaned_data["new_password1"]
        if password == self.cleaned_data.get("old_password"):
            raise ValidationError("新密码不能与当前密码相同。", code="password_unchanged")
        return password

    def save(self, commit=True):
        user = super().save(commit=False)
        if commit:
            user.save(update_fields=["password"])
        return user


@method_decorator(never_cache, name="dispatch")
class AccountPasswordChangeView(PasswordChangeView):
    form_class = AccountPasswordChangeForm
    template_name = "accounts/password_change.html"
    success_url = reverse_lazy("accounts:password_change")
    http_method_names = ["get", "post"]
    failure_limit = 5
    window = 15 * 60

    def post(self, request, *args, **kwargs):
        # Separate from login protection so changing a password cannot lock out login.
        self.failures = f"password-change:failures:{request.user.pk}"
        self.blocked = f"password-change:blocked:{request.user.pk}"
        remaining = cache.get(self.blocked, 0) - time.time()
        if remaining > 0:
            return self.throttled(remaining)
        return super().post(request, *args, **kwargs)

    def throttled(self, remaining):
        seconds = math.ceil(remaining)
        form = self.form_class(user=self.request.user)
        response = self.render_to_response(
            self.get_context_data(form=form, retry_minutes=math.ceil(seconds / 60)),
            status=429,
        )
        response["Retry-After"] = str(seconds)
        return response

    def form_invalid(self, form):
        if form.has_error("old_password", "password_incorrect"):
            cache.add(self.failures, 0, timeout=self.window)
            try:
                attempts = cache.incr(self.failures)
            except ValueError:  # The window expired between add() and incr().
                cache.add(self.failures, 1, timeout=self.window)
                attempts = 1
            if attempts >= self.failure_limit:
                cache.set(self.blocked, time.time() + self.window, timeout=self.window)
                cache.delete(self.failures)
                return self.throttled(self.window)
        return super().form_invalid(form)

    def form_valid(self, form):
        with transaction.atomic():
            # SQLite ignores select_for_update(). Obtain the write lock only if
            # the verified credential is still current and the account is active.
            current = User.objects.filter(
                pk=form.user.pk, is_active=True, password=form.user.password,
            ).update(password=F("password"))
            if not current:
                form.add_error(None, "账号状态或密码已变更，请重新登录。")
                return self.form_invalid(form)
            response = super().form_valid(form)
        cache.delete_many([self.failures, self.blocked])
        messages.success(self.request, "密码已修改。当前会话已保留，其他设备需要重新登录。")
        return response
