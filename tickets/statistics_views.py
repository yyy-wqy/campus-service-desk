from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .permissions import can_manage_ticket
from .statistics import StatisticsForm, export_range_error, ticket_statistics


@login_required
@require_GET
@never_cache
def overview(request):
    if not can_manage_ticket(request.user):
        raise PermissionDenied("仅管理员可以查看统计概览。")
    form = StatisticsForm(request.GET)
    if form.is_valid():
        data = form.cleaned_data
        statistics = ticket_statistics(**data)
        export_error = export_range_error(data["start_date"], data["end_date"])
    else:
        statistics = export_error = None
    return render(request, "tickets/statistics.html",
                  {"form": form, "statistics": statistics, "export_error": export_error},
                  status=200 if statistics is not None else 400)
