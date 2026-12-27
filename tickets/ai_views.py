import json

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from locations.scope import can_report, reportable_categories

from .ai_assist import ai_configured, suggest_category

RATE_LIMIT = 10  # 每用户每分钟最多请求次数，防止滥用 API 额度
RATE_WINDOW = 60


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
    if not isinstance(description, str) or not description.strip():
        return JsonResponse({"error": "请先填写故障描述。"}, status=400)
    key = f"ai-suggest:{request.user.pk}"
    cache.add(key, 0, timeout=RATE_WINDOW)
    try:
        attempts = cache.incr(key)
    except ValueError:
        cache.add(key, 1, timeout=RATE_WINDOW)
        attempts = 1
    if attempts > RATE_LIMIT:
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
