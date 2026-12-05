from datetime import timedelta

from django.db.models import OuterRef, Subquery

from .models import RepairResult, Ticket


CONFIRMATION_INTERVAL = timedelta(hours=48)


def latest_repair_results():
    return RepairResult.objects.order_by("-round_number", "-pk")


def awaiting_confirmation_results():
    """Select only the latest result of a ticket still awaiting confirmation."""
    latest = latest_repair_results().filter(ticket_id=OuterRef("ticket_id"))
    return RepairResult.objects.filter(
        pk=Subquery(latest.values("pk")[:1]),
        confirmation__isnull=True,
        ticket__status=Ticket.Status.PENDING_CONFIRMATION,
        ticket__cancellation_pending=False,
    )


def overdue_tickets(tickets, *, now):
    # The filter is strictly over 48 hours; the reminder is due at exactly 48h.
    results = awaiting_confirmation_results().filter(
        ticket_id=OuterRef("pk"), created_at__lt=now - CONFIRMATION_INTERVAL,
    )
    return tickets.annotate(
        confirmation_started_at=Subquery(results.values("created_at")[:1]),
    ).filter(confirmation_started_at__isnull=False)
