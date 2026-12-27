import json
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db import DatabaseError
from django.db.models import Case, F, Q, Value, When
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from locations.scope import can_report, reportable_categories

from .ai_assist import ai_configured, suggest_category
from .models import AiRequestQuota


RATE_LIMIT = 10  # 每用户每分钟最多请求次数，防止滥用 API 额度
RATE_WINDOW = 60


def take_quota(user_id):
    now = timezone.now()
    expires = now + timedelta(seconds=RATE_WINDOW)
    _, created = AiRequestQuota.objects.get_or_create(
        user_id=user_id, defaults={"expires_at": expires, "attempts": 1}
    )
    if created:
        return True
    # 在同一条条件 UPDATE 中判断额度、重置过期窗口或递增，避免并发超发。
    expired = Q(expires_at__lte=now)
    return AiRequestQuota.objects.filter(
        expired | Q(attempts__lt=RATE_LIMIT), user_id=user_id
    ).update(
        attempts=Case(When(expired, then=Value(1)), default=F("attempts") + 1),
        expires_at=Case(When(expired, then=Value(expires)), default=F("expires_at")),
    ) == 1


@login_required
@require_POST
def ai_suggest(request):
    if not can_report(request.user):
        return JsonResponse({"error": "当前账号无权提交报修。"}, status=403)
    if not ai_configured():
        return JsonResponse({"error": "AI 辅助未启用，请手动选择故障类别。"}, status=503)
    try:
        description = json.loads(request.body or b"{}").get("description", "")
    except (ValueError, AttributeError, RecursionError):
        description = ""
    if not isinstance(description, str) or not description[:500].strip():
        return JsonResponse({"error": "请先填写故障描述。"}, status=400)
    try:
        allowed = take_quota(request.user.pk)
    except DatabaseError:
        return JsonResponse({"error": "AI 暂不可用，请手动选择故障类别。"}, status=503)
    if not allowed:
        return JsonResponse({"error": "请求过于频繁，请稍后再试。"}, status=429)
    categories = list(reportable_categories(request.user))
    suggestion = suggest_category(description, categories)
    if suggestion is None:
        return JsonResponse(
            {"error": "AI 暂时无法给出建议，请手动选择故障类别。"}, status=502
        )
    names = {c.pk: c.name for c in categories}
    suggestion["category_name"] = names[suggestion["category_id"]]
    return JsonResponse(suggestion)
