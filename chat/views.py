from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from tickets.models import Ticket
from .services import read_messages, send_message


@require_http_methods(["GET", "POST"])
def messages(request, pk):
    try:
        if not request.user.is_authenticated:
            raise PermissionDenied
        if request.method == "GET":
            raw = request.GET.get("after", "0")
            if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
                raise ValidationError("无效消息游标。")
            result = read_messages(ticket_id=pk, actor=request.user, after=int(raw))
            response = JsonResponse(result)
        else:
            if request.FILES or set(request.POST) - {"content", "client_id", "csrfmiddlewaretoken"}:
                raise PermissionDenied("请求包含不允许的字段。")
            message, created = send_message(ticket_id=pk, actor=request.user,
                                           content=request.POST.get("content"), client_id=request.POST.get("client_id"))
            response = JsonResponse({"message": message}, status=201 if created else 200)
    except Ticket.DoesNotExist:
        response = JsonResponse({"error": "工单不存在。"}, status=404)
    except PermissionDenied:
        response = JsonResponse({"error": "当前账号无权访问此工单聊天。"}, status=403)
    except ValidationError as exc:
        response = JsonResponse({"error": "；".join(exc.messages)}, status=400)
    response["Cache-Control"] = "no-store"
    return response
