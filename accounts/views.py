from django.contrib import messages
from django.contrib.auth.views import LoginView, LogoutView
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from .forms import PortalAuthenticationForm, RegistrationForm, StudentCodeRequestForm
from .models import StudentRosterEntry, User
from .contact_validation import add_contact_conflict_errors, validate_contact
from .database_retry import retry_sqlite_lock
from .student_registration import (
    STUDENT_REGISTRATION_GENERIC_ERROR,
    create_student_account,
    request_student_code,
)

GENERIC_CODE_MESSAGE = (
    "如学号、姓名与有效名单匹配，验证码将发送至预留邮箱或您填写的邮箱。"
    "验证码 5 分钟内有效；如未收到，请稍后重试或联系管理员人工复核。"
)


def _welcome_registered_user(request, user):
    if user.role == User.Role.MAINTENANCE:
        messages.success(request, "注册成功。请先登录提交维修资质材料，审核通过后即可处理维修任务。")
    elif user.approval_status == User.ApprovalStatus.APPROVED:
        messages.success(request, "注册成功，请使用账号和密码登录。")
    else:
        messages.success(request, "注册成功，账号待审核。可登录查看本人通知，审核通过后可进入报修业务。")
    if user.role == User.Role.MAINTENANCE:
        messages.success(request, f"你的维修登录账号是：{user.username}，请妥善保存。单位编号不是登录账号。")


@require_http_methods(["GET", "POST"])
@retry_sqlite_lock
def register(request):
    if request.user.is_authenticated:
        return redirect("core:home")
    if request.method == "POST" and request.POST.get("action") == "send_code":
        wants_json = request.get_preferred_type(["text/html", "application/json"]) == "application/json"
        code_form = StudentCodeRequestForm(request.POST)
        if code_form.is_valid():
            request_student_code(
                student_number=code_form.cleaned_data["username"],
                name=code_form.cleaned_data["real_name"],
                email=code_form.cleaned_data.get("email") or "",
            )
            if wants_json:
                return JsonResponse({"message": GENERIC_CODE_MESSAGE})
            messages.info(request, GENERIC_CODE_MESSAGE)
        else:
            errors = [
                f"{code_form[field].label}：{error}"
                for field, field_errors in code_form.errors.items()
                for error in field_errors
            ]
            if wants_json:
                return JsonResponse({"message": " ".join(errors)}, status=400)
            for error in errors:
                messages.error(request, error)
        # Non-JavaScript submissions may only repopulate non-sensitive fields.
        form = RegistrationForm(initial={
            key: request.POST.get(key, "")
            for key in ("role", "username", "real_name", "phone", "email")
        })
        return render(request, "registration/register.html", {"form": form})
    form = RegistrationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data.get("role") == User.Role.STUDENT:
            try:
                user, error = create_student_account(
                    student_number=form.cleaned_data["username"],
                    name=form.cleaned_data["real_name"],
                    email=form.cleaned_data.get("email") or "",
                    phone=form.cleaned_data["phone"],
                    password=form.cleaned_data["password1"],
                    code=form.cleaned_data.get("verification_code") or "",
                )
            except IntegrityError:
                conflict = False
                username = form.cleaned_data.get("username")
                if username and User.objects.filter(username__iexact=username).exists():
                    form.add_error(None, STUDENT_REGISTRATION_GENERIC_ERROR)
                    conflict = True
                target = getattr(form, "student_target_email", "")
                if target and (
                    User.objects.filter(email__iexact=target).exists()
                    or StudentRosterEntry.objects.filter(reserved_email__iexact=target).exclude(
                        student_number=username,
                    ).exists()
                ):
                    form.add_error(None, STUDENT_REGISTRATION_GENERIC_ERROR)
                    conflict = True
                try:
                    validate_contact("phone", form.cleaned_data["phone"])
                except ValidationError as phone_error:
                    form.add_error("phone", phone_error)
                    conflict = True
                if not conflict:
                    raise
            else:
                if user is None:
                    # Keep roster/account availability and a wrong/expired code
                    # indistinguishable. Only input-format errors are surfaced
                    # separately by the form before this service is called.
                    form.add_error(None, STUDENT_REGISTRATION_GENERIC_ERROR)
                else:
                    _welcome_registered_user(request, user)
                    return redirect("accounts:login")
        else:
            try:
                with transaction.atomic():
                    user = form.save()
            except IntegrityError:
                conflict = add_contact_conflict_errors(form)
                username = form.cleaned_data.get("username")
                if username and User.objects.filter(username__iexact=username).exists():
                    form.add_error("username", "该账号已注册，请登录已有账号。")
                    conflict = True
                if not conflict:
                    raise
            else:
                _welcome_registered_user(request, user)
                return redirect("accounts:login")
    return render(request, "registration/register.html", {"form": form})


class AccountLoginView(LoginView):
    authentication_form = PortalAuthenticationForm
    template_name = "registration/login.html"

    def get_success_url(self):
        user = self.request.user
        if user.role == User.Role.MAINTENANCE and not user.can_handle_maintenance:
            if user.approval_status in {User.ApprovalStatus.DRAFT, User.ApprovalStatus.NEEDS_MORE}:
                return reverse("accounts:qualifications")
            return reverse("notifications:list")
        if user.approval_status != User.ApprovalStatus.APPROVED:
            return reverse("notifications:list")
        return super().get_success_url()


class AccountLogoutView(LogoutView):
    next_page = "accounts:login"
