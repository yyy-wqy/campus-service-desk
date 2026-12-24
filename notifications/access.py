from django.core.exceptions import PermissionDenied
from django.urls import reverse

from accounts.models import User
from tickets.permissions import can_view_ticket

from .models import NotificationEvent


def target_url(user, notification):
    """Return the fixed business route after rechecking current permissions."""
    event = notification.event
    if event.ticket_id:
        if not can_view_ticket(user, event.ticket):
            raise PermissionDenied("你已无权查看此通知关联的业务记录。")
        if event.kind == NotificationEvent.Kind.CHAT and user.role not in {
            User.Role.STUDENT, User.Role.TEACHER, User.Role.MAINTENANCE
        }:
            raise PermissionDenied
        return reverse("tickets:detail", args=[event.ticket_id])
    if event.account_id == user.pk:
        if user.role != User.Role.MAINTENANCE and user.approval_status != User.ApprovalStatus.APPROVED:
            return reverse("notifications:list")
        return reverse("accounts:qualifications" if user.role == User.Role.MAINTENANCE else "accounts:profile")
    raise PermissionDenied
