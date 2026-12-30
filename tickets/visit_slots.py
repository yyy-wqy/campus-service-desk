"""Shared appointment capacity checks for recommendations and locked assignments."""
from datetime import datetime

from .models import Ticket


def occupied_workers(ticket):
    # Older reports may contain free text. Only dated appointments reserve a slot.
    try:
        slot = datetime.strptime(ticket.preferred_visit_time, "%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return set()
    start = slot.replace(minute=30 if slot.minute >= 30 else 0).strftime("%Y-%m-%d %H:%M")
    end = slot.replace(minute=59 if slot.minute >= 30 else 29).strftime("%Y-%m-%d %H:%M")
    return set(Ticket.objects.filter(
        preferred_visit_time__gte=start, preferred_visit_time__lte=end,
        current_assignee__isnull=False,
    ).exclude(pk=ticket.pk).exclude(
        status__in=[Ticket.Status.CANCELLED, Ticket.Status.REJECTED],
    ).values_list("current_assignee_id", flat=True))
