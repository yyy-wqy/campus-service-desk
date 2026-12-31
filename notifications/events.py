"""Adapters from durable business history to private notification deliveries."""
from django.core.exceptions import PermissionDenied
from django.db import connection

from accounts.models import MaintenanceReview, TeacherReview, User
from tickets.models import Ticket, TicketHistory
from tickets.permissions import can_confirm_ticket, can_process_ticket
from tickets.services import lock_ticket_for_workflow
from .models import NotificationEvent
from .services import deliver


def publish_history(history):
    history = TicketHistory.objects.select_related("ticket").get(pk=history.pk)
    ticket, metadata = history.ticket, history.metadata
    kind, recipients = None, []
    if history.event_type == "assigned":
        kind, recipients = "assigned", [metadata.get("assignee_id", ticket.current_assignee_id)]
    elif history.event_type == "transferred":
        kind, recipients = "transferred", [ticket.reporter_id, metadata.get("assignee_id"), metadata.get("previous_assignee_id")]
    elif history.event_type == "details_edited" and ticket.current_assignee_id:
        kind, recipients = "transferred", [ticket.current_assignee_id]
    elif history.event_type == "progress_added":
        kind, recipients = "progress", [ticket.reporter_id]
    elif metadata.get("action") == "accepted":
        kind, recipients = "accepted", [ticket.reporter_id]
    elif metadata.get("action") == "result":
        kind, recipients = "result", [ticket.reporter_id]
    elif metadata.get("action") == "repair_confirmation" and metadata.get("decision") == "unresolved":
        kind, recipients = "unresolved", [ticket.current_assignee_id]
    elif history.event_type == "cancellation_changed":
        if metadata.get("decision") == "pending":
            kind = "cancel_pending"
            recipients = [ticket.current_assignee_id, *User.objects.filter(
                role="admin", approval_status="approved", is_active=True
            ).values_list("pk", flat=True)]
        elif metadata.get("decision") in {"approved", "rejected"}:
            kind, recipients = "cancel_reviewed", [ticket.reporter_id, ticket.current_assignee_id]
    if kind:
        return deliver(event_key=f"ticket_history:{history.pk}", kind=kind, recipient_ids=recipients,
                       actor_id=history.actor_id, ticket_id=ticket.pk)


def publish_review(review):
    if isinstance(review, TeacherReview):
        review = TeacherReview.objects.get(pk=review.pk)
        account_id = review.teacher_id
    elif isinstance(review, MaintenanceReview):
        review = MaintenanceReview.objects.get(pk=review.pk)
        account_id = review.application.worker_id
    else:
        raise ValueError("Unsupported review source")
    return deliver(event_key=f"{review._meta.label_lower}:{review.pk}", kind="review",
                   recipient_ids=[account_id], actor_id=review.reviewer_id, account_id=account_id)


def notify_chat_message(message):
    """Task30 calls after saving its chat model, inside the message write transaction.

    Contract: persisted chat model with ticket_id and sender_id. Text is never read.
    A repeated callback for the same model/primary key is idempotent.
    """
    if not connection.in_atomic_block or message._meta.app_label != "chat" or not message.pk:
        raise ValueError("Save a chat message inside its business transaction first")
    saved = type(message).objects.get(pk=message.pk)
    ticket = lock_ticket_for_workflow(saved.ticket_id)
    sender = User.objects.filter(pk=saved.sender_id).first()
    if not (can_confirm_ticket(sender, ticket) or can_process_ticket(sender, ticket)):
        raise PermissionDenied
    if not ticket.current_assignee_id:
        raise PermissionDenied
    other = ticket.current_assignee_id if sender.pk == ticket.reporter_id else ticket.reporter_id
    return deliver(event_key=f"{saved._meta.label_lower}:{saved.pk}", kind=NotificationEvent.Kind.CHAT,
                   recipient_ids=[other], actor_id=sender.pk, ticket_id=ticket.pk)
