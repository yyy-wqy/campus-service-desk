from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .cancellation_http import retry_cancellation_request
from .models import Ticket
from .permissions import can_manage_ticket
from .repair_services import RepairConflict
from .views import ticket_detail_context
from .visit_forms import VisitRescheduleForm
from .visit_services import reschedule_ticket_visit


@login_required
@require_POST
@retry_cancellation_request
def reschedule_visit(request, pk):
    if not can_manage_ticket(request.user):
        raise PermissionDenied("只有管理员可以改约上门时段。")
    ticket = get_object_or_404(Ticket, pk=pk)
    form = VisitRescheduleForm(request.POST, ticket=ticket, auto_id="reschedule_%s")
    if request.FILES or set(request.POST) - (set(form.fields) | {"csrfmiddlewaretoken"}):
        raise PermissionDenied("请求包含不允许修改的字段。")
    status = 200
    if form.is_valid():
        try:
            reschedule_ticket_visit(
                ticket_id=pk,
                actor=request.user,
                visit_time=form.cleaned_data["scheduled_visit_time"],
                reason=form.cleaned_data["reason"],
                version=form.cleaned_data["version"],
            )
        except ValidationError as exc:
            status = 409 if isinstance(exc, RepairConflict) else 200
            if hasattr(exc, "message_dict"):
                for field, errors in exc.message_dict.items():
                    form.add_error(field if field in form.fields else None, errors)
            else:
                form.add_error(None, exc)
        else:
            messages.success(request, "预约时段已更新。")
            return redirect("tickets:detail", pk=pk)
    ticket = get_object_or_404(Ticket, pk=pk)
    context = ticket_detail_context(request.user, ticket)
    context.update(
        reschedule_form=form,
        reschedule_conflict=status == 409,
        show_reschedule_form=True,
    )
    return render(request, "tickets/ticket_detail.html", context, status=status)
