import csv
import io
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .models import ExportAudit, StatisticsExport, Ticket
from .permissions import can_manage_ticket
from .statistics import StatisticsForm, export_range_error, ticket_statistics


def csv_payload(report):
    output = io.BytesIO()
    output.write(b"\xef\xbb\xbf")
    line = io.StringIO(newline="")
    writer = csv.writer(line)
    count = 0

    def write(values):
        nonlocal count
        count += 1
        if count > 10000:
            raise ValueError("CSV 超过 10000 行，请缩小范围。")
        cells = []
        for value in values:
            if isinstance(value, str) and (value.startswith(("\t", "\r", "\n")) or
                                          value.lstrip().startswith(("=", "+", "-", "@"))):
                value = "'" + value
            cells.append(value)
        writer.writerow(cells)
        output.write(line.getvalue().encode("utf-8"))
        line.seek(0)
        line.truncate()
        if output.tell() > 10 * 1024 * 1024:
            raise ValueError("CSV 超过 10 MiB，请缩小范围。")

    write(["汇总维度", "创建日", "楼栋", "故障类别", "业务类型", "分组名称", "工单数",
           *Ticket.Status.labels, "取消待审", "有效报修", "完成率", "平均维修时长（小时）", "满意度", "评价数"])

    def metric_row(dimensions, summary, counts):
        write([*dimensions, summary["total"], *counts, summary["pending"], summary["valid"],
               summary["completion"], summary["hours"], summary["satisfaction_score"], summary["ratings"]])

    metric_row(["全部", "", "", "", "校园设施报修", ""], report, [s["count"] for s in report["statuses"]])
    for (day, building, category), metrics in sorted(report["grouped"].items()):
        metric_row(["创建日分组", day, building, category, "校园设施报修", ""], metrics.summary(),
                   [metrics.statuses[code] for code in Ticket.Status.values])
    for key, label in (("buildings", "楼栋"), ("categories", "故障类别"), ("departments", "部门"), ("workers", "维修人员")):
        for group in report[key]:
            write([label, "", "", "", "", group["name"], group["count"], *([""] * 13)])
    return output.getvalue()


def audit(user, action, result, pk=None, filters=None):
    ExportAudit.objects.create(actor=user, action=action, result=result, export_id_requested=pk, filters=filters or {})


def cleanup(now):
    stale = StatisticsExport.objects.filter(state="running", created_at__lte=now-timedelta(minutes=10))
    for job in stale.only("pk", "owner_id", "filters"):
        with transaction.atomic():
            if stale.filter(pk=job.pk).update(state="interrupted"):
                ExportAudit.objects.create(actor_id=job.owner_id, action="generate", result="interrupted",
                                           export_id_requested=job.pk, filters=job.filters)
    StatisticsExport.objects.filter(state="ready", expires_at__lte=now).update(payload=None, state="expired")


@login_required
@require_POST
@never_cache
def generate(request):
    user = request.user
    if not can_manage_ticket(user):
        audit(user, "generate", "forbidden")
        return HttpResponse("仅管理员可导出。", status=403)
    form = StatisticsForm(request.POST)
    if not form.is_valid():
        audit(user, "generate", "invalid_filters")
        return HttpResponse("筛选条件无效。", status=400)
    data = form.cleaned_data
    filters = {key: str(value or "") for key, value in data.items()}
    start, end = data["start_date"], data["end_date"]
    range_error = export_range_error(start, end)
    if range_error:
        audit(user, "generate", "range_limit", filters=filters)
        return HttpResponse(range_error, status=400, content_type="text/plain")
    now = timezone.now()
    cleanup(now)
    try:
        with transaction.atomic():
            job = StatisticsExport.objects.create(owner=user, filters=filters, expires_at=now+timedelta(hours=24))
            audit(user, "generate", "started", job.pk, filters)
    except IntegrityError:
        audit(user, "generate", "busy", filters=filters)
        return HttpResponse("已有进行中的导出。", status=409)
    try:
        snapshot = timezone.now()
        payload = csv_payload(ticket_statistics(**data, export=True))
        with transaction.atomic():
            finished = StatisticsExport.objects.filter(pk=job.pk, state="running").update(
                state="ready", payload=payload, expires_at=timezone.now()+timedelta(hours=24))
            if not finished:
                raise ValueError("任务已中断，请重新导出。")
            audit(user, "generate", "ready", job.pk, {**filters, "snapshot_at": snapshot.isoformat()})
    except Exception as exc:
        with transaction.atomic():
            StatisticsExport.objects.filter(pk=job.pk, state="running").update(state="failed")
            audit(user, "generate", str(exc) if isinstance(exc, ValueError) else "failed", job.pk, filters)
        if isinstance(exc, ValueError):
            return HttpResponse(str(exc), status=400, content_type="text/plain")
        raise
    return redirect("core:statistics_download", pk=job.pk)


@login_required
@require_GET
@never_cache
def download(request, pk):
    user = request.user
    job = StatisticsExport.objects.defer("payload").filter(pk=pk).first()
    if not can_manage_ticket(user) or not job or job.owner_id != user.pk:
        audit(user, "download", "forbidden", pk)
        return HttpResponse("没有下载权限。", status=403)
    content = StatisticsExport.objects.filter(pk=pk, state="ready", expires_at__gt=timezone.now()).values_list("payload", flat=True).first()
    if content is None:
        audit(user, "download", "unavailable", pk, job.filters)
        return HttpResponse("文件已过期或尚未就绪。", status=410)
    audit(user, "download", "ok", pk, job.filters)
    response = HttpResponse(bytes(content), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="statistics-{pk}.csv"'
    return response
