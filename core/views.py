from django.shortcuts import redirect, render

from tickets.models import Ticket
from tickets.permissions import current_business_user, visible_tickets


def home(request):
    user = current_business_user(request.user)
    context = {}
    if user:
        tickets = visible_tickets(user).order_by("-updated_at", "-pk")
        closed = (Ticket.Status.COMPLETED, Ticket.Status.REJECTED, Ticket.Status.CANCELLED)
        ticket = tickets.exclude(status__in=closed).first() or tickets.first()
        context["ticket_list_url"] = {
            "maintenance": "tickets:tasks",
            "admin": "tickets:manage",
        }.get(user.role, "tickets:list")
        context["ticket"] = ticket
        if ticket:
            context["recent_events"] = ticket.history.order_by("-created_at", "-pk")[:4]
    return render(request, "core/home.html", context)


def login_preview(request):
    """Keep the former preview URL working after authentication is connected."""
    return redirect("accounts:login")
