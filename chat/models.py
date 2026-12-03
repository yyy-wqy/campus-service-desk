from django.conf import settings
from django.db import models

from tickets.models import RepairRecord


class ChatMessage(RepairRecord):
    ticket = models.ForeignKey("tickets.Ticket", on_delete=models.PROTECT, related_name="chat_messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="chat_messages")
    content = models.TextField(max_length=2000)
    client_id = models.UUIDField()

    class Meta(RepairRecord.Meta):
        abstract = False
        ordering = ("pk",)
        constraints = [
            models.UniqueConstraint(fields=("ticket", "sender", "client_id"), name="chat_send_idempotency"),
            models.CheckConstraint(condition=~models.Q(content=""), name="chat_content_not_empty"),
        ]
        indexes = [models.Index(fields=("ticket", "id"), name="chat_ticket_cursor_idx")]


class LegacyChatNotificationEvent(RepairRecord):
    """Read-only upgrade archive. Never created or consumed by live sending.

    Retains the original frozen recipient and timestamp for audit and reversible
    schema upgrades; all new events live exclusively in notifications.
    """
    message = models.OneToOneField(ChatMessage, on_delete=models.PROTECT, related_name="notification_event")
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
