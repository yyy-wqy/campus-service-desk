from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import OuterRef, Subquery
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from locations.models import FaultCategory
from .auto_dispatch import configure_dispatch, latest_switches, preview_dispatch, run_dispatch, set_takeover
from .models import DispatchRecord, DispatchRule, DispatchSwitch, Ticket
from .permissions import can_manage_ticket


@login_required
@require_GET
def dashboard(request):
    if not can_manage_ticket(request.user):
        raise PermissionDenied
    rules = DispatchRule.objects.filter(category_id=OuterRef("pk")).order_by("-pk")
    categories = FaultCategory.objects.annotate(rule_id=Subquery(rules.values("pk")[:1])).order_by("pk")
    switches = latest_switches()
    for category in categories:
        category.switch = switches.get(category.pk)
    selected = None
    rows = []
    if "category" in request.GET:
        selected = next((c for c in categories if str(c.pk) == request.GET["category"]), None)
        if selected is None:
            return HttpResponseBadRequest("无效的故障类别。")
        rows = preview_dispatch([selected.pk], request.user, limit=20)
    return render(request, "tickets/dispatch.html", {
        "categories": categories, "selected": selected, "rows": rows,
        "changes": DispatchSwitch.objects.select_related("actor", "category").order_by("-pk")[:20],
        "results": DispatchRecord.objects.select_related("actor", "ticket").order_by("-pk")[:20],
    })


@login_required
@require_POST
def category_action(request, pk):
    if not can_manage_ticket(request.user):
        raise PermissionDenied
    get_object_or_404(FaultCategory, pk=pk)
    action = request.POST.get("action")
    try:
        expected = int(request.POST.get("expected", ""))
    except ValueError:
        return HttpResponseBadRequest("缺少开关版本。")
    try:
        if action in ("enable", "disable"):
            configure_dispatch(category_id=pk, actor=request.user, enabled=action == "enable",
                               expected=expected)
            messages.success(request, "自动派单已开启。" if action == "enable" else "自动派单已关闭。")
        elif action == "run":
            records = run_dispatch(category_id=pk, expected=expected, limit=20, initiated_by=request.user)
            assigned = sum(r.outcome == DispatchRecord.Outcome.ASSIGNED for r in records)
            messages.success(request, f"已自动分派 {assigned} 单，转人工 {len(records) - assigned} 单。")
        else:
            return HttpResponseBadRequest("无效操作。")
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    return redirect("tickets:dispatch")


@login_required
@require_POST
def takeover(request, pk):
    if not can_manage_ticket(request.user):
        raise PermissionDenied
    get_object_or_404(Ticket, pk=pk)
    action = request.POST.get("action")
    if action not in ("takeover", "release"):
        return HttpResponseBadRequest("无效操作。")
    try:
        version = int(request.POST.get("version", ""))
    except ValueError:
        return HttpResponseBadRequest("缺少工单版本。")
    try:
        record = set_takeover(ticket_id=pk, actor=request.user, version=version, takeover=action == "takeover")
        messages.success(request, record.reason)
    except ValidationError as exc:
        messages.error(request, "；".join(exc.messages))
    return redirect("tickets:detail", pk=pk)
