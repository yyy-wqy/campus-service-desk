"""AI 辅助报修填写：根据故障描述建议故障类别与紧急程度。

设计原则：
- 人在回路：只返回建议，用户确认后才提交，服务端校验不变。
- 降级兜底：未配置 API Key、服务超时或返回异常时返回 None，
  前端提示手动选择，不影响报修主流程。
- 只发送故障描述前 500 字和类别选项，提示用户避免在描述中填写个人信息。
- 使用 OpenAI 兼容的 chat/completions 接口，可通过环境变量切换服务商。
"""
import json
import logging
import urllib.request

from django.conf import settings

logger = logging.getLogger(__name__)


def ai_configured():
    return bool(getattr(settings, "AI_API_KEY", ""))


def suggest_category(description, categories):
    """返回 {"category_id": int, "urgent": bool, "reason": str} 或 None。

    categories 为当前用户可选的故障类别列表（已按角色过滤）。
    """
    description = description[:500].strip()
    if not ai_configured() or not description or not categories:
        return None
    options = "\n".join(f"{c.pk}. {c.name}" for c in categories)
    prompt = (
        "你是校园报修助手。根据故障描述，从下列故障类别中选最合适的一个，"
        "并判断是否紧急（漏水、停电、门锁损坏、安全隐患等影响正常生活或安全的为紧急）。\n"
        f"故障类别：\n{options}\n"
        f"故障描述：{description}\n"
        '只输出 JSON：{"category_id": 类别编号, "urgent": true或false, "reason": "一句话理由"}'
    )
    payload = {
        "model": settings.AI_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    try:
        request = urllib.request.Request(
            settings.AI_BASE_URL.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        request.add_unredirected_header("Authorization", f"Bearer {settings.AI_API_KEY}")
        with urllib.request.urlopen(request, timeout=settings.AI_TIMEOUT) as response:
            data = json.loads(response.read().decode("utf-8"))
        result = json.loads(data["choices"][0]["message"]["content"])
        category_id = result["category_id"]
        urgent = result["urgent"]
        reason = result.get("reason", "")
    except Exception:
        logger.warning("AI 辅助报修调用失败，降级为手动选择")
        return None
    if type(category_id) is not int or category_id not in {c.pk for c in categories}:
        return None
    if not isinstance(urgent, bool) or not isinstance(reason, str):
        return None
    return {
        "category_id": category_id,
        "urgent": urgent,
        "reason": reason[:200],
    }
