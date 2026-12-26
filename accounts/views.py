from django.contrib import messages
from django.contrib.auth.views import LoginView, LogoutView
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from .forms import PortalAuthenticationForm, RegistrationForm, StudentCodeRequestForm
from .models import User
from .contact_validation import EMAIL_IN_USE, add_contact_conflict_errors
from .database_retry import retry_sqlite_lock
from .student_registration import create_student_account, request_student_code

GENERIC_CODE_MESSAGE = (
    "如学号、姓名与有效名单匹配，验证码将发送至预留邮箱或您填写的邮箱。"
    "验证码 5 分钟内有效；如未收到，请稍后重试或联系管理员人工复核。"
)
STUDENT_REGISTRATION_ERRORS = {
    "roster_unavailable": ("username", "学号、姓名与当前有效名单不匹配，或名单已停用/待复核，请联系管理员。"),
    "account_exists": ("username", "该学号已有账号，不能重复注册或自动重绑，请联系管理员。"),
    "email_missing": ("email", "名单未预留邮箱，请填写可接收验证码的邮箱。"),
    "email_invalid": ("email", "邮箱格式无效。"),
    "email_conflict": ("email", EMAIL_IN_USE),
    "code_invalid": ("verification_code", "验证码无效、已过期或尝试次数过多，请重新获取。"),
}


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
        form = RegistrationForm(initial=request.POST)
        code_form = StudentCodeRequestForm(request.POST)
        if code_form.is_valid():
            request_student_code(
                student_number=code_form.cleaned_data["username"],
                name=code_form.cleaned_data["real_name"],
                email=code_form.cleaned_data.get("email") or "",
            )
            messages.info(request, GENERIC_CODE_MESSAGE)
        else:
            labels = {"username": "学号", "real_name": "姓名", "email": "邮箱"}
            for field, errors in code_form.errors.items():
                for error in errors:
                    messages.error(request, f"{labels.get(field, field)}：{error}")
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
                conflict = add_contact_conflict_errors(form)
                username = form.cleaned_data.get("username")
                if username and User.objects.filter(username__iexact=username).exists():
                    form.add_error("username", "该学号已有账号，不能重复注册或自动重绑，请联系管理员。")
                    conflict = True
                target = getattr(form, "student_target_email", "")
                if target and User.objects.filter(email__iexact=target).exists():
                    form.add_error("email", EMAIL_IN_USE)
                    conflict = True
                if not conflict:
                    raise
            else:
                if user is None:
                    field, message = STUDENT_REGISTRATION_ERRORS.get(
                        error, ("username", "注册失败，请核对信息后重试。"),
                    )
                    form.add_error(field, message)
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
