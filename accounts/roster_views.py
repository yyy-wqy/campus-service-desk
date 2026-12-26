from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .models import RosterImportBatch, StudentRosterEntry, User
from .roster_forms import StudentRosterEntryForm
from .roster_services import (
    ROSTER_FIELDS,
    build_roster_template,
    import_roster_workbook,
    linked_user,
    registration_state,
    report_roster_anomaly,
    resolve_roster_anomaly,
    save_manual_roster_entry,
    set_roster_active,
)


def _require_admin(request):
    if request.user.role != User.Role.ADMIN:
        raise PermissionDenied


def _entry_values(entry):
    values = {field: getattr(entry, field) for field in ROSTER_FIELDS}
    values["active"] = entry.active
    return values


@login_required
@require_GET
def roster_list(request):
    _require_admin(request)
    entries = StudentRosterEntry.objects.all()
    query = (request.GET.get("q") or "").strip()
    if query:
        entries = entries.filter(
            Q(student_number__icontains=query)
            | Q(name__icontains=query)
            | Q(college__icontains=query)
            | Q(major__icontains=query)
            | Q(class_name__icontains=query)
            | Q(reserved_email__icontains=query)
        )
    status = request.GET.get("status") or ""
    student_numbers = User.objects.filter(role=User.Role.STUDENT).values_list("username", flat=True)
    all_usernames = User.objects.values_list("username", flat=True)
    if status == "active":
        entries = entries.filter(active=True, review_required=False)
    elif status == "inactive":
        entries = entries.filter(active=False)
    elif status == "review":
        entries = entries.filter(review_required=True)
    elif status == "registered":
        entries = entries.filter(student_number__in=student_numbers)
    elif status == "unregistered":
        entries = entries.exclude(student_number__in=all_usernames)
    elif status == "conflict":
        entries = entries.filter(
            student_number__in=User.objects.exclude(role=User.Role.STUDENT).values_list("username", flat=True),
        )
    page = Paginator(entries, 50).get_page(request.GET.get("page"))
    users = {
        user.username: user
        for user in User.objects.filter(username__in=[entry.student_number for entry in page.object_list])
    }
    for entry in page.object_list:
        entry.linked_user = users.get(entry.student_number)
        entry.registration_state, entry.registration_label = registration_state(entry, entry.linked_user)
    batches = RosterImportBatch.objects.select_related("actor")[:5]
    return render(request, "accounts/student_roster_list.html", {
        "page_obj": page,
        "query": query,
        "status": status,
        "batches": batches,
        "total_count": StudentRosterEntry.objects.count(),
    })


@login_required
@require_GET
def roster_template(request):
    _require_admin(request)
    response = HttpResponse(
        build_roster_template(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="student-roster-template.xlsx"'
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
def roster_import(request):
    _require_admin(request)
    uploaded = request.FILES.get("file")
    if uploaded is None:
        messages.error(request, "请选择要导入的 Excel 文件。")
        return redirect("accounts:student_roster")
    if not (uploaded.name or "").lower().endswith(".xlsx"):
        messages.error(request, "仅支持 .xlsx 格式的学院名单模板。")
        return redirect("accounts:student_roster")
    batch = import_roster_workbook(request.user, uploaded)
    successful = batch.created_count + batch.updated_count + batch.unchanged_count
    if successful and batch.error_count:
        messages.warning(
            request,
            f"名单导入部分完成：成功 {successful} 行，{batch.error_count} 行有错误，请查看逐行结果。",
        )
    elif successful:
        messages.success(request, "名单导入已完成，请查看逐行结果。")
    elif batch.error_count:
        messages.error(request, "名单导入失败，没有可用的名单行，请查看逐行错误。")
    else:
        messages.error(request, "名单文件未能导入，请查看错误说明。")
    return redirect("accounts:student_roster_import_detail", batch.pk)


@login_required
@require_GET
def roster_import_detail(request, pk):
    _require_admin(request)
    batch = get_object_or_404(RosterImportBatch.objects.select_related("actor"), pk=pk)
    audits = batch.audits.select_related("entry").order_by("pk")
    return render(request, "accounts/student_roster_import_detail.html", {
        "batch": batch,
        "audits": audits,
    })


@login_required
@require_http_methods(["GET", "POST"])
def roster_create(request):
    _require_admin(request)
    form = StudentRosterEntryForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        entry = form.save(commit=False)
        save_manual_roster_entry(entry, form.cleaned_data, request.user, creating=True)
        messages.success(request, "名单条目已新增。")
        return redirect("accounts:student_roster_detail", entry.pk)
    return render(request, "accounts/student_roster_form.html", {
        "form": form,
        "entry": None,
        "page_title": "新增名单条目",
    })


@login_required
@require_http_methods(["GET", "POST"])
def roster_edit(request, pk):
    _require_admin(request)
    entry = get_object_or_404(StudentRosterEntry, pk=pk)
    old_values = _entry_values(entry)
    form = StudentRosterEntryForm(request.POST or None, instance=entry)
    if request.method == "POST" and form.is_valid():
        posted_version = form.cleaned_data.get("version") or ""
        try:
            posted_updated_at = parse_datetime(posted_version)
        except (TypeError, ValueError):
            posted_updated_at = None
        saved = False
        with transaction.atomic():
            current = StudentRosterEntry.objects.select_for_update().get(pk=pk)
            if (
                posted_updated_at is None
                or timezone.is_naive(posted_updated_at)
                or current.updated_at != posted_updated_at
            ):
                # Compare with the version the edit page was rendered from,
                # not with a timestamp read just now inside this POST.
                form.add_error(None, "名单条目已被其他操作修改，请刷新后重试。")
            elif (
                form.cleaned_data["student_number"] != current.student_number
                and User.objects.filter(
                    username=current.student_number, role=User.Role.STUDENT,
                ).exists()
            ):
                # Registration locks this roster row too, so a student who
                # registered after form validation but before this save is
                # visible here. Renumbering now would orphan that account;
                # the version check cannot see it because registration does
                # not touch the roster entry.
                form.add_error(
                    "student_number",
                    "已关联学生账号的名单不能更改学号，以免账号失联；请先处理关联账号。",
                )
            elif (
                form.cleaned_data["student_number"] != current.student_number
                and User.objects.filter(
                    username=form.cleaned_data["student_number"],
                ).exists()
            ):
                form.add_error(
                    "student_number", "该学号已被其他账号使用，请先核实。",
                )
            else:
                save_manual_roster_entry(
                    current, form.cleaned_data, request.user, creating=False, old_values=old_values,
                )
                saved = True
        if saved:
            messages.success(request, "名单条目已更新。")
            return redirect("accounts:student_roster_detail", current.pk)
    return render(request, "accounts/student_roster_form.html", {
        "form": form,
        "entry": entry,
        "page_title": "编辑名单条目",
    })


@login_required
@require_GET
def roster_detail(request, pk):
    _require_admin(request)
    entry = get_object_or_404(StudentRosterEntry, pk=pk)
    student = linked_user(entry)
    state, label = registration_state(entry, student)
    return render(request, "accounts/student_roster_detail.html", {
        "entry": entry,
        "student": student,
        "registration_state": state,
        "registration_label": label,
        "audits": entry.audit_logs.select_related("actor", "batch")[:100],
    })


@login_required
@require_POST
def roster_toggle(request, pk):
    _require_admin(request)
    entry = get_object_or_404(StudentRosterEntry, pk=pk)
    set_roster_active(
        entry, request.user, active=not entry.active, reason=request.POST.get("reason", ""),
    )
    messages.success(request, "名单状态已更新。")
    return redirect("accounts:student_roster_detail", entry.pk)


@login_required
@require_POST
def roster_review(request, pk):
    _require_admin(request)
    entry = get_object_or_404(StudentRosterEntry, pk=pk)
    action = request.POST.get("action")
    try:
        if action == "open":
            report_roster_anomaly(
                entry, request.user,
                reason=request.POST.get("reason", ""),
                disable_account=request.POST.get("disable_account") == "1",
            )
            message = "已登记异常并暂停该名单注册。"
        elif action == "resolve":
            resolve_roster_anomaly(
                entry, request.user,
                reason=request.POST.get("reason", ""),
                enable_account=request.POST.get("enable_account") == "1",
            )
            message = "已解除异常标记。"
        else:
            raise ValidationError("未知的异常处理操作。")
    except ValidationError as error:
        messages.error(request, error.messages[0])
    else:
        messages.success(request, message)
    return redirect("accounts:student_roster_detail", entry.pk)
