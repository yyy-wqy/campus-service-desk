import logging

from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction

from accounts.models import User
from accounts.database_retry import retry_sqlite_lock
from .models import Notification, NotificationDelivery, NotificationEvent


@retry_sqlite_lock
@transaction.atomic
def deliver(*, event_key, kind, recipient_ids, actor_id=None, ticket_id=None, account_id=None):
    """Persist one source event and its frozen recipient set in one transaction.

    Business adapters call this inside their own source mutation transaction.
    Replays never recalculate or extend an existing event's recipient snapshot.
    """
    if kind not in NotificationEvent.Kind.values:
        raise ValueError("Unknown notification event")
    try:
        event, created = NotificationEvent.objects.get_or_create(
            event_key=event_key,
            defaults={"kind": kind, "ticket_id": ticket_id, "account_id": account_id},
        )
        if created:
            recipients = User.objects.filter(pk__in=set(recipient_ids) - {None, actor_id}, is_active=True)
            recipient_ids_created = list(recipients.values_list("pk", flat=True))
            Notification.objects.bulk_create([
                Notification(event=event, recipient_id=pk)
                for pk in recipient_ids_created
            ])
            # External delivery intents share this business transaction. A
            # rollback removes both the in-site notification and any email
            # intent; committed intents are later claimed by the delivery task
            # outside the ticket write transaction.
            NotificationDelivery.objects.bulk_create([
                NotificationDelivery(
                    event=event,
                    recipient_id=pk,
                    channel=NotificationDelivery.Channel.EMAIL,
                )
                for pk in recipient_ids_created
            ])
        return event
    except DatabaseError:
        # No request body, private business description, or credentials in logs.
        logging.getLogger("operations").error("notification_persist_failed", extra={
            "event": "notification_persist_failed", "notification_event_key": event_key,
        })
        raise


def current_recipient(user):
    if not getattr(user, "is_authenticated", False):
        raise PermissionDenied
    current = User.objects.filter(pk=user.pk, is_active=True, role__in=User.Role.values,
                                  approval_status__in=User.ApprovalStatus.values).first()
    if current is None or not current.has_valid_approval_status:
        raise PermissionDenied
    return current
