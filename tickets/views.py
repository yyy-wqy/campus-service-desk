from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import InvalidPage, Paginator
from django.db import DatabaseError
from django.http import HttpResponseForbidden
from django.db.models import OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .ai_assist import ai_configured
from .cancellations import can_request_cancellation, review_cancellation, submit_cancellation
from .cancellation_http import retry_cancellation_request
from .confirmation_queries import overdue_tickets
from .forms import CancellationRequestForm, CancellationReviewForm, TicketCreateForm
from .models import Ticket, TicketCancellation, TicketHistory
from .note_forms import TicketNoteForm
from .note_services import can_add_ticket_note
from .permissions import (
    can_confirm_ticket, can_create_ticket, can_edit_report_details, can_manage_ticket, visible_tickets,
)
from .query_dates import filter_creation_dates
from .query_forms import AdminTicketQueryForm, TicketQueryForm, filter_ticket_department
from .photo_forms import PhotoUploadForm
from .photo_services import can_upload_photos
from .repair_ui import repair_context
from .transfer_forms import TicketTransferForm
from .transfer_services import assign_queued_ticket, can_transfer_ticket
from .visit_forms import VisitRescheduleForm
from .visit_services import visit_reschedulable
from .services import (
    accept_and_assign_ticket,
    reject_ticket,
    set_ticket_priority,
)
from .workflow_forms import (
    DepartmentAssignmentForm,
    QueueAssignmentForm,
    TicketPriorityForm,
    TicketRejectForm,
)


TICKETS_PER_PAGE = 20


@login_required
@require_http_methods(["GET", "POST"])
def ticket_create(request):
    if not can_create_ticket(request.user):
        return HttpResponseForbidden("当前账号无权提交报修工单。")

    form_data = request.POST if request.method == "POST" else None
    form_files = request.FILES if request.method == "POST" else None
    form = TicketCreateForm(form_data, form_files, reporter=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            ticket = form.save()
        except ValidationError as exc:
            form.add_service_error(exc)
        else:
            message = f"报修提交成功，工单编号：{ticket.number}"
            if request.user.role in ("student", "teacher"):
                message += "。已自动分派维修人员。" if ticket.current_assignee_id else "。已转人工处理。"
            messages.success(request, message)
            return redirect("tickets:detail", pk=ticket.pk)
    return render(request, "tickets/ticket_form.html", {"form": form, "ai_enabled": ai_configured()})


@login_required
@require_http_methods(["GET"])
def ticket_list(request):
    is_manager = can_manage_ticket(request.user)
    if not is_manager and {"overdue_confirmation", "department", "awaiting_assignment"} & request.GET.keys():
        raise PermissionDenied("仅管理员可以使用这些管理筛选项。")
    visible = visible_tickets(request.user)
    tickets = visible.select_related(
        "reporter",
        "current_assignee",
        "building",
        "fault_category",
        "department",
    )
    if request.user.role == "maintenance":
        assignment = TicketHistory.objects.filter(
            ticket_id=OuterRef("pk"), event_type__in=(
                TicketHistory.EventType.ASSIGNED, TicketHistory.EventType.TRANSFERRED,
            ),
        ).order_by("-created_at", "-pk")
        tickets = tickets.annotate(
            latest_assigned_at=Subquery(assignment.values("created_at")[:1])
        )
    form_class = AdminTicketQueryForm if is_manager else TicketQueryForm
    form = form_class(request.GET, visible_tickets=visible)
    advanced_fields = [
        "priority", "cancellation", "building", "category", "start_date", "end_date",
    ]
    if is_manager:
        advanced_fields += ["department", "overdue_confirmation", "awaiting_assignment"]
    page = None
    page_error = ""
    query_string = ""
    advanced_filter_count = 0
    if form.is_valid():
        data = form.cleaned_data
        if data["q"]:
            keyword = data["q"]
            tickets = tickets.filter(
                Q(number__icontains=keyword)
                | Q(title__icontains=keyword)
                | Q(building_name_snapshot__icontains=keyword)
                | Q(location_detail__icontains=keyword)
            )
        if data["status"]:
            tickets = tickets.filter(status=data["status"])
        if data["priority"]:
            tickets = tickets.filter(priority=data["priority"])
        if data["cancellation"]:
            tickets = tickets.filter(
                cancellation_pending=data["cancellation"] == "1"
            )
        if data.get("overdue_confirmation"):
            tickets = overdue_tickets(tickets, now=timezone.now())
        tickets = filter_creation_dates(
            tickets, start_date=data["start_date"], end_date=data["end_date"],
        )
        if data["building"]:
            tickets = tickets.filter(building_name_snapshot=data["building"])
        if data["category"]:
            tickets = tickets.filter(category_name_snapshot=data["category"])
        if is_manager:
            tickets = filter_ticket_department(tickets, data["department"])
            if data["awaiting_assignment"]:
                tickets = tickets.filter(status=Ticket.Status.PENDING_WORK, current_assignee__isnull=True)

        params = request.GET.copy()
        params.pop("page", None)
        query_string = params.urlencode()
        paginator = Paginator(tickets.order_by("-created_at", "-pk"), TICKETS_PER_PAGE)
        try:
            page = paginator.page(request.GET.get("page", "1"))
        except InvalidPage:
            page_error = "页码无效或已超出结果范围。"
        advanced_filter_count = sum(1 for name in advanced_fields if data.get(name))

    has_active_filters = any(
        request.GET.get(name, "").strip() for name in form.fields
    )
    advanced_open = bool(
        advanced_filter_count or any(name in form.errors for name in advanced_fields)
    )
    return render(
        request,
        "tickets/ticket_list.html",
        {
            "tickets": page.object_list if page is not None else (),
            "query_form": form,
            "page_obj": page,
            "page_error": page_error,
            "query_string": query_string,
            "advanced_open": advanced_open,
            "advanced_filter_count": advanced_filter_count,
            "has_active_filters": has_active_filters,
        },
    )


@login_required
@require_http_methods(["GET"])
def ticket_detail(request, pk):
    ticket = get_object_or_404(
        visible_tickets(request.user).select_related(
            "reporter",
            "current_assignee",
            "building",
            "fault_category",
            "department",
        ),
        pk=pk,
    )
    return render(
        request,
        "tickets/ticket_detail.html",
        ticket_detail_context(request.user, ticket),
    )


def ticket_detail_context(
    user, ticket, *, note_form=None, repair_form=None, repair_action=None
):
    context = {
        "ticket": ticket,
        "photos": ticket.photos.filter(disposed_at=None),
        "photo_form": PhotoUploadForm(),
        "can_upload_photos": can_upload_photos(user, ticket),
        "can_request_cancellation": can_confirm_ticket(user, ticket) and can_request_cancellation(ticket),
        "can_review_cancellation": can_manage_ticket(user),
        "cancellation_records": ticket.cancellations.select_related("applicant", "reviewer"),
        "history": ticket.history.select_related("actor").order_by("created_at", "pk"),
        "note_form": note_form if note_form is not None else TicketNoteForm(),
        "can_add_note": can_add_ticket_note(user, ticket),
        "can_edit_report_details": can_edit_report_details(user, ticket),
    }
    if can_manage_ticket(user):
        from .auto_dispatch import queue_state
        eligible, hold = queue_state(ticket)
        context.update(
            {
                "dispatch_eligible": eligible,
                "dispatch_hold": hold,
                "dispatch_history": ticket.dispatch_records.select_related("actor").order_by("-pk"),
                "recommendation_history": ticket.recommendations.select_related("department").order_by("-pk"),
                "can_transfer": can_transfer_ticket(user, ticket),
                "transfer_form": TicketTransferForm(ticket=ticket, auto_id="transfer_%s"),
                "can_reschedule_visit": visit_reschedulable(ticket),
                "reschedule_form": VisitRescheduleForm(ticket=ticket, auto_id="reschedule_%s"),
                "priority_form": TicketPriorityForm(
                    initial={"priority": ticket.priority}
                ),
                "reject_form": TicketRejectForm(),
                "assignment_form": DepartmentAssignmentForm(ticket=ticket),
                "queue_form": QueueAssignmentForm(ticket=ticket, auto_id="queue_%s"),
            }
        )
    context.update(
        repair_context(user, ticket, bound_form=repair_form, action=repair_action)
    )
    if not ticket.current_assignee_id and ticket.status in (Ticket.Status.PENDING_ACCEPTANCE, Ticket.Status.PENDING_WORK):
        from .auto_dispatch import queue_state
        from .models import DispatchSwitch
        switch = DispatchSwitch.objects.filter(category_id=ticket.fault_category_id).last()
        if ticket.cancellation_pending:
            reason = "取消申请待审核，暂不分派维修人员。"
        elif ticket.awaiting_assignment:
            eligible, hold = queue_state(ticket)
            if hold:
                reason = hold.reason
            elif not switch or not switch.enabled:
                reason = "此故障类别尚未启用自动派单，等待管理员人工安排。"
            elif eligible:
                reason = "工单正在待分派队列中，尚未分配维修人员，等待系统派单或管理员处理。"
            else:
                reason = "工单已退出自动排队，等待管理员人工安排。"
        else:
            record = ticket.dispatch_records.order_by("-pk").first()
            if (
                record
                and record.version == ticket.repair_version - 1
                and record.outcome in ("manual", "takeover")
            ):
                reason = record.reason
            elif not switch or not switch.enabled:
                reason = "此故障类别尚未启用自动派单，等待管理员人工安排。"
            else:
                reason = "工单待受理，等待管理员受理后安排维修人员。"
        context["assignment_wait_reason"] = reason
    from chat.services import participant, writable
    context["can_read_chat"] = participant(user, ticket) is not None
    context["can_send_chat"] = writable(ticket)
    from .rating_services import rating_context
    from .rating_views import RatingForm, HideForm
    context.update(rating_context(user, ticket))
    context.update(rating_form=RatingForm(), hide_form=HideForm())
    return context


def _form_error_text(form):
    return "；".join(
        str(message)
        for field_errors in form.errors.values()
        for message in field_errors
    )


def _validation_error_text(error):
    if hasattr(error, "message_dict"):
        return "；".join(
            message
            for field_errors in error.message_dict.values()
            for message in field_errors
        )
    return "；".join(error.messages)


def _admin_ticket_or_forbidden(request, pk):
    if not can_manage_ticket(request.user):
        return None, HttpResponseForbidden("当前账号无权管理工单。")
    return get_object_or_404(Ticket, pk=pk), None


@login_required
@require_POST
def ticket_accept(request, pk):
    ticket, denied = _admin_ticket_or_forbidden(request, pk)
    if denied:
        return denied
    form = DepartmentAssignmentForm(request.POST, ticket=ticket)
    if not form.is_valid():
        messages.error(request, _form_error_text(form))
    else:
        try:
            accept_and_assign_ticket(
                ticket=ticket,
                actor=request.user,
                **form.cleaned_data,
            )
        except ValidationError as exc:
            messages.error(request, _validation_error_text(exc))
        else:
            messages.success(request, "工单已受理并完成首次分派。" if form.cleaned_data["worker"]
                             else "工单已受理，已进入待分派队列。")
    return redirect("tickets:detail", pk=pk)


@login_required
@require_POST
def ticket_assign_queued(request, pk):
    ticket, denied = _admin_ticket_or_forbidden(request, pk)
    if denied:
        return denied
    form = QueueAssignmentForm(request.POST, ticket=ticket)
    if not form.is_valid():
        messages.error(request, _form_error_text(form))
    else:
        try:
            assign_queued_ticket(ticket_id=pk, actor=request.user, **form.cleaned_data)
        except ValidationError as exc:
            messages.error(request, _validation_error_text(exc))
        else:
            messages.success(request, "工单已从队列分派。")
    return redirect("tickets:detail", pk=pk)


@login_required
@require_POST
def ticket_reject(request, pk):
    ticket, denied = _admin_ticket_or_forbidden(request, pk)
    if denied:
        return denied
    form = TicketRejectForm(request.POST)
    if not form.is_valid():
        messages.error(request, _form_error_text(form))
    else:
        try:
            reject_ticket(
                ticket=ticket,
                actor=request.user,
                reason=form.cleaned_data["reason"],
            )
        except ValidationError as exc:
            messages.error(request, _validation_error_text(exc))
        else:
            messages.success(request, "工单已设为不予受理，原因已写入历史。")
    return redirect("tickets:detail", pk=pk)


@login_required
@require_POST
def ticket_set_priority(request, pk):
    ticket, denied = _admin_ticket_or_forbidden(request, pk)
    if denied:
        return denied
    form = TicketPriorityForm(request.POST)
    if not form.is_valid():
        messages.error(request, _form_error_text(form))
    else:
        try:
            set_ticket_priority(
                ticket=ticket,
                actor=request.user,
                priority=form.cleaned_data["priority"],
            )
        except ValidationError as exc:
            messages.error(request, _validation_error_text(exc))
        else:
            messages.success(request, "工单优先级已更新。")
    return redirect("tickets:detail", pk=pk)


@login_required
@require_http_methods(["GET", "POST"])
@retry_cancellation_request
def cancellation_request(request, pk):
    ticket = get_object_or_404(visible_tickets(request.user), pk=pk)
    if not can_confirm_ticket(request.user, ticket):
        raise PermissionDenied
    if not can_request_cancellation(ticket):
        messages.error(request, "这张工单已有待审核的取消申请。" if ticket.cancellation_pending else "当前工单状态不可申请取消。")
        return redirect("tickets:detail", pk=pk)
    direct = ticket.status == Ticket.Status.PENDING_ACCEPTANCE
    form = CancellationRequestForm(request.POST if request.method == "POST" else None, direct=direct)
    if request.method == "POST" and form.is_valid():
        try:
            application = submit_cancellation(ticket=ticket, actor=request.user, reason=form.cleaned_data["reason"])
        except ValidationError as exc:
            form.add_error(None, exc)
        except DatabaseError:
            form.add_error(None, "取消提交失败，请稍后重试。")
        else:
            messages.success(request, "工单已取消。" if application.decision == TicketCancellation.Decision.DIRECT else "取消申请已提交，等待管理员审核。")
            return redirect("tickets:detail", pk=pk)
    return render(request, "tickets/cancellation_form.html", {"ticket": ticket, "form": form, "direct": direct})


@login_required
@require_http_methods(["GET"])
@retry_cancellation_request
def cancellation_list(request):
    if not can_manage_ticket(request.user):
        raise PermissionDenied
    applications = TicketCancellation.objects.filter(decision=TicketCancellation.Decision.PENDING).select_related("ticket", "applicant")
    return render(request, "tickets/cancellation_list.html", {"applications": applications})


@login_required
@require_http_methods(["GET", "POST"])
@retry_cancellation_request
def cancellation_review(request, application_id):
    if not can_manage_ticket(request.user):
        raise PermissionDenied
    application = get_object_or_404(TicketCancellation.objects.select_related("ticket", "applicant"), pk=application_id)
    if application.decision != TicketCancellation.Decision.PENDING:
        messages.error(request, "这条取消申请已处理。")
        return redirect("tickets:detail", pk=application.ticket_id)
    form = CancellationReviewForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            review_cancellation(application=application, actor=request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        except DatabaseError:
            form.add_error(None, "审核保存失败，请稍后重试。")
        else:
            messages.success(request, "取消申请审核已保存。")
            return redirect("tickets:cancellations")
    return render(request, "tickets/cancellation_form.html", {"ticket": application.ticket, "application": application, "form": form})


@login_required
@require_POST
def recommend(request, pk):
    from locations.models import MaintenanceDepartment
    from .recommendations import record_recommendation

    ticket, denied = _admin_ticket_or_forbidden(request, pk)
    if denied:
        return denied
    if ticket.cancellation_pending or ticket.status not in {
        Ticket.Status.PENDING_ACCEPTANCE, Ticket.Status.PENDING_WORK, Ticket.Status.IN_PROGRESS,
    }:
        messages.error(request, "此工单当前无法分派。")
    else:
        department_id = request.POST.get("department", "")
        if not department_id.isdecimal() or len(department_id) > 18:
            messages.error(request, "请选择有效部门。")
        else:
            department = get_object_or_404(MaintenanceDepartment, pk=department_id, is_active=True)
            record_recommendation(ticket, department, request.user)
    return redirect("tickets:detail", pk=pk)
