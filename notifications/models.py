from django.conf import settings
from django.db import models
from django.utils import timezone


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


class NotificationPreference(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_preference",
    )
    business_email_enabled = models.BooleanField("接收普通业务邮件", default=True)
    updated_at = models.DateTimeField(auto_now=True)


class NotificationDelivery(models.Model):
    class Channel(models.TextChoices):
        EMAIL = "email", "邮件"

    class Status(models.TextChoices):
        PENDING = "pending", "待投递"
        SENDING = "sending", "发送中"
        ACCEPTED = "accepted", "服务商已受理"
        DELIVERED = "delivered", "已送达"
        RETRYABLE_FAILURE = "retryable_failure", "可重试失败"
        PERMANENT_FAILURE = "permanent_failure", "永久失败"
        UNKNOWN = "unknown", "结果未知"
        SUPPRESSED = "suppressed", "无需发送"

    event = models.ForeignKey(NotificationEvent, on_delete=models.PROTECT, related_name="external_deliveries")
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="external_deliveries",
    )
    channel = models.CharField(max_length=20, choices=Channel.choices, default=Channel.EMAIL)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.PENDING)
    provider_reference = models.CharField(max_length=255, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    first_attempt_at = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=64, blank=True)
    manual_review = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("pk",)
        constraints = [
            models.UniqueConstraint(
                fields=("event", "recipient", "channel"),
                name="notification_delivery_identity_unique",
            ),
        ]
        indexes = [
            models.Index(fields=("status", "next_retry_at"), name="notif_delivery_due_idx"),
            models.Index(
                fields=("recipient", "channel", "last_attempt_at"),
                name="notif_delivery_window_idx",
            ),
        ]


class NotificationDeliveryAttempt(models.Model):
    """One reserved provider attempt, including retries, for quota accounting."""

    delivery = models.ForeignKey(
        NotificationDelivery,
        on_delete=models.CASCADE,
        related_name="attempts_log",
    )
    attempted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("attempted_at", "pk")
        indexes = [
            models.Index(
                fields=("delivery", "attempted_at"),
                name="notif_attempt_delivery_idx",
            ),
            models.Index(fields=("attempted_at",), name="notif_attempt_time_idx"),
        ]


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
