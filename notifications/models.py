from django.conf import settings
from django.db import models


class NotificationEvent(models.Model):
    class Kind(models.TextChoices):
        REVIEW = "review", "账号审核结果已更新"
        ACCEPTED = "accepted", "工单已受理"
        ASSIGNED = "assigned", "有新的维修任务待处理"
        TRANSFERRED = "transferred", "工单处理安排已变更"
        PROGRESS = "progress", "维修进度已更新"
        RESULT = "result", "维修结果待确认"
        UNRESOLVED = "unresolved", "工单已退回继续维修"
        CANCEL_PENDING = "cancel_pending", "有取消申请待审核"
        CANCEL_REVIEWED = "cancel_reviewed", "取消申请结果已更新"
        CHAT = "chat", "收到新的工单消息"
        CONFIRMATION_REMINDER = "confirmation_reminder", "请确认维修结果"

    event_key = models.CharField(max_length=180, unique=True)
    kind = models.CharField(max_length=30, choices=Kind.choices)
    ticket = models.ForeignKey("tickets.Ticket", null=True, on_delete=models.PROTECT)
    account = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)


class Notification(models.Model):
    event = models.ForeignKey(NotificationEvent, on_delete=models.PROTECT, related_name="deliveries")
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="notifications")
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [models.UniqueConstraint(fields=("event", "recipient"), name="notification_event_recipient_unique")]
        indexes = [models.Index(fields=("recipient", "read_at"), name="notification_recipient_read")]


class ConfirmationReminder(models.Model):
    result = models.ForeignKey("tickets.RepairResult", on_delete=models.PROTECT, related_name="reminders")
    sequence = models.PositiveSmallIntegerField()
    sent_at = models.DateTimeField()
    event = models.OneToOneField(NotificationEvent, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("result", "sequence"), name="confirmation_reminder_round_sequence"),
            models.CheckConstraint(condition=models.Q(sequence__range=(1, 3)), name="confirmation_reminder_max_three"),
        ]
