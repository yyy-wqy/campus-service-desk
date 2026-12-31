from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from .edit_forms import TicketEditForm
from .edit_services import update_report_details
from .permissions import can_confirm_ticket, report_details_editable, visible_tickets
from .repair_services import RepairConflict


@login_required
@require_http_methods(["GET", "POST"])
def edit_ticket(request, pk):
    ticket = get_object_or_404(visible_tickets(request.user), pk=pk)
    if not can_confirm_ticket(request.user, ticket):
        raise PermissionDenied("仅原报修人可以修改该工单。")
    if not report_details_editable(ticket):
        messages.error(request, "仅维修开始前且没有待审核取消申请的工单可以编辑。")
        return redirect("tickets:detail", pk=pk)

    form = TicketEditForm(
        request.POST if request.method == "POST" else None,
        ticket=ticket,
        reporter=request.user,
    )
    if request.method == "POST" and form.is_valid():
        try:
            changed = update_report_details(ticket_id=pk, actor=request.user, details=form.cleaned_data)
        except RepairConflict as error:
            messages.error(request, error.messages[0])
            return redirect("tickets:detail", pk=pk)
        except ValidationError as error:
            form.add_service_error(error)
        else:
            messages.success(request, "工单已更新，并重新校验派单及预约时段。" if changed else "工单信息没有变化。")
            return redirect("tickets:detail", pk=pk)
    return render(request, "tickets/ticket_form.html", {"form": form, "ticket": ticket})
