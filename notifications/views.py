from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.cache import never_cache

from accounts.models import User
from tickets.permissions import can_view_ticket
from .models import Notification, NotificationEvent
from .services import current_recipient


def personal_notifications(request):
    current = current_recipient(request.user)
    return current, Notification.objects.filter(recipient=current).select_related("event", "event__ticket")


def target_url(user, notification):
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


@login_required
@require_GET
@never_cache
def notification_list(request):
    current, notifications = personal_notifications(request)
    unread_count = notifications.filter(read_at=None).count()
    unread_only = request.GET.get("unread") == "1"
    if unread_only:
        notifications = notifications.filter(read_at=None)
    page = Paginator(notifications, 20).get_page(request.GET.get("page"))
    return render(request, "notifications/list.html", {"page_obj": page, "unread_count": unread_count, "unread_only": unread_only})


@login_required
@require_GET
@never_cache
def detail(request, pk):
    current, notifications = personal_notifications(request)
    notification = get_object_or_404(notifications, pk=pk)
    target_url(current, notification)
    return render(request, "notifications/detail.html", {"notification": notification})


@login_required
@require_GET
@never_cache
def open_notification(request, pk):
    current, notifications = personal_notifications(request)
    notification = get_object_or_404(notifications, pk=pk)
    return redirect(target_url(current, notification))


@login_required
@require_POST
@never_cache
def mark_read(request, pk):
    current, notifications = personal_notifications(request)
    get_object_or_404(notifications, pk=pk)
    Notification.objects.filter(pk=pk, recipient=current, read_at=None).update(read_at=timezone.now())
    return redirect("notifications:list")


@login_required
@require_GET
@never_cache
def unread_count(request):
    current, notifications = personal_notifications(request)
    response = JsonResponse({"unread_count": notifications.filter(read_at=None).count()})
    response["Cache-Control"] = "private, no-store"
    return response
