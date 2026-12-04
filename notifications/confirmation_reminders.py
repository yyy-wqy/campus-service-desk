import logging

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from accounts.models import User
from tickets.confirmation_queries import CONFIRMATION_INTERVAL, awaiting_confirmation_results, latest_repair_results
from tickets.models import RepairConfirmation, Ticket
from tickets.permissions import can_confirm_ticket
from tickets.services import _run_ticket_operation, lock_ticket_for_workflow
from .models import ConfirmationReminder, NotificationEvent
from .services import deliver


logger = logging.getLogger("operations")
MAX_REMINDERS = 3


def due_results(now):
    cutoff = now - CONFIRMATION_INTERVAL
    already_sent = ConfirmationReminder.objects.filter(result_id=OuterRef("pk"))
    return awaiting_confirmation_results().filter(created_at__lte=cutoff).filter(
        ~Exists(already_sent.filter(Q(sequence=MAX_REMINDERS) | Q(sent_at__gt=cutoff)))
    )


def send_if_due(ticket_id, result_id):
    def operation():
        with transaction.atomic():
            ticket = lock_ticket_for_workflow(ticket_id)
            if ticket.status != Ticket.Status.PENDING_CONFIRMATION or ticket.cancellation_pending:
                return False
            result = latest_repair_results().filter(ticket=ticket).first()
            if (result is None or result.pk != result_id
                    or RepairConfirmation.objects.filter(result=result).exists()):
                return False

            last = result.reminders.order_by("-sequence").first()
            sequence = last.sequence + 1 if last else 1
            now = timezone.now()
            previous_time = last.sent_at if last else result.created_at
            if sequence > MAX_REMINDERS or now < previous_time + CONFIRMATION_INTERVAL:
                return False

            reporter = User.objects.select_for_update().get(pk=ticket.reporter_id)
            if not can_confirm_ticket(reporter, ticket):
                return False
            event = deliver(
                event_key=f"confirmation_reminder:{result.pk}:{sequence}",
                kind=NotificationEvent.Kind.CONFIRMATION_REMINDER,
                recipient_ids=[reporter.pk], ticket_id=ticket.pk,
            )
            ConfirmationReminder.objects.create(result=result, sequence=sequence, sent_at=now, event=event)
            return True

    return _run_ticket_operation(operation)


def run_due_reminders():
    # Materialize IDs before any write so the scan does not hold a SQLite cursor.
    candidates = list(due_results(timezone.now()).order_by("pk").values_list("ticket_id", "pk"))
    sent = failed = 0
    for ticket_id, result_id in candidates:
        try:
            sent += send_if_due(ticket_id, result_id)
        except Exception:
            failed += 1
            logger.exception("confirmation_reminder_failed", extra={
                "event": "confirmation_reminder_failed",
                "notification_event_key": f"confirmation_reminder:{result_id}",
            })
    return sent, failed
