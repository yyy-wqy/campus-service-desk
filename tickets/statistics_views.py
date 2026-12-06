from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .permissions import can_manage_ticket
from .statistics import StatisticsForm, ticket_statistics


@login_required
@require_GET
@never_cache
def overview(request):
    if not can_manage_ticket(request.user):
        raise PermissionDenied("仅管理员可以查看统计概览。")
    form = StatisticsForm(request.GET)
    statistics = ticket_statistics(**form.cleaned_data) if form.is_valid() else None
    return render(request, "tickets/statistics.html", {"form": form, "statistics": statistics},
                  status=200 if statistics is not None else 400)
