from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from accounts.models import User
from tickets.models import Ticket
from tickets.permissions import current_business_user
from tickets.services import _run_ticket_operation, lock_ticket_for_workflow
from notifications.events import notify_chat_message
from .models import ChatMessage

WRITABLE = {Ticket.Status.PENDING_WORK, Ticket.Status.IN_PROGRESS, Ticket.Status.PENDING_CONFIRMATION}


def participant(actor, ticket):
    current = current_business_user(actor)
    if not current:
        return None
    if current.role in {"student", "teacher"} and current.pk == ticket.reporter_id:
        queued_or_cancelled = ticket.status in {Ticket.Status.PENDING_WORK, Ticket.Status.CANCELLED}
        if ticket.current_assignee_id or (queued_or_cancelled and ticket.chat_messages.exists()):
            return current
    if current.role == "maintenance" and current.pk == ticket.current_assignee_id:
        return current
    return None


def writable(ticket):
    return ticket.current_assignee_id is not None and ticket.status in WRITABLE and not ticket.cancellation_pending


def serialize(message):
    return {"id": message.pk, "sender_id": message.sender_id,
            "sender": message.sender.real_name or message.sender.username,
            "content": message.content, "created_at": message.created_at.isoformat()}


def read_messages(*, ticket_id, actor, after=0):
    def operation():
        with transaction.atomic():
            ticket = lock_ticket_for_workflow(ticket_id)
            if participant(actor, ticket) is None:
                raise PermissionDenied("当前账号无权读取此工单聊天。")
            rows = list(ChatMessage.objects.filter(ticket=ticket, pk__gt=after)
                        .select_related("sender").order_by("pk")[:101])
            peer = ticket.current_assignee if actor.pk == ticket.reporter_id else ticket.reporter
            return {"messages": [serialize(m) for m in rows[:100]],
                    "peer": {"id": peer.pk, "name": peer.real_name or peer.username,
                             "role": "维修员" if actor.pk == ticket.reporter_id else "报修人"} if peer else None,
                    "has_more": len(rows) > 100, "can_send": writable(ticket),
                    "notice": "" if writable(ticket) else "当前工单只可查看历史，不能发送。"}
    return _run_ticket_operation(operation)


def send_message(*, ticket_id, actor, content, client_id):
    if not isinstance(content, str) or not content.strip() or len(content.strip()) > 2000:
        raise ValidationError("请填写1至2000字的文字消息。")
    content = content.strip()
    try:
        client_id = UUID(str(client_id))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError("缺少有效消息标识，请刷新页面。")

    def operation():
        with transaction.atomic():
            ticket = lock_ticket_for_workflow(ticket_id)
            current = User.objects.select_for_update().filter(pk=getattr(actor, "pk", None)).first()
            if participant(current, ticket) is None:
                raise PermissionDenied("当前账号无权发送此工单聊天。")
            existing = ChatMessage.objects.filter(ticket=ticket, sender=current, client_id=client_id).first()
            if existing:
                if existing.content != content:
                    raise ValidationError("同一消息标识不能发送不同内容。")
                return serialize(existing), False
            if not writable(ticket):
                raise ValidationError("当前工单只可查看历史，不能发送。")
            message = ChatMessage.objects.create(ticket=ticket, sender=current, content=content, client_id=client_id)
            notify_chat_message(message)
            return serialize(message), True
    return _run_ticket_operation(operation)
