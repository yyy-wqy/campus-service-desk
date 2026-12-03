def unread_notifications(request):
    if not request.user.is_authenticated or not request.user.is_active:
        return {}
    return {"notification_unread_count": request.user.notifications.filter(read_at=None).count()}
