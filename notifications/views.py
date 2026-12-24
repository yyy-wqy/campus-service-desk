from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.cache import never_cache

from .access import target_url
from .forms import NotificationPreferenceForm
from .models import Notification, NotificationPreference
from .services import current_recipient


def personal_notifications(request):
    current = current_recipient(request.user)
    return current, Notification.objects.filter(recipient=current).select_related("event", "event__ticket")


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
@require_http_methods(["GET", "POST"])
@never_cache
def preferences(request):
    current, _ = personal_notifications(request)
    preference, _ = NotificationPreference.objects.get_or_create(user=current)
    form = NotificationPreferenceForm(request.POST if request.method == "POST" else None, instance=preference)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "邮件通知偏好已保存。")
        return redirect("notifications:preferences")
    return render(request, "notifications/preferences.html", {
        "form": form,
        "email_channel_enabled": bool(getattr(settings, "NOTIFICATION_EMAIL_ENABLED", False)),
    })


@login_required
@require_GET
@never_cache
def unread_count(request):
    current, notifications = personal_notifications(request)
    response = JsonResponse({"unread_count": notifications.filter(read_at=None).count()})
    response["Cache-Control"] = "private, no-store"
    return response
