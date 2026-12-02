from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from .models import RatingModeration, Ticket, TicketRating
from .permissions import can_manage_ticket, current_business_user
from .services import _run_ticket_operation, lock_ticket_for_workflow


def can_rate(actor, ticket):
    current = current_business_user(actor)
    return bool(current and current.role in {"student", "teacher"}
                and current.pk == ticket.reporter_id and ticket.status == Ticket.Status.COMPLETED)


def visible_ratings(actor):
    current = current_business_user(actor)
    ratings = TicketRating.objects.all()
    if current is None:
        return ratings.none()
    if current.role == "admin":
        return ratings
    if current.role in {"student", "teacher"}:
        return ratings.filter(reporter=current)
    if current.role == "maintenance":
        return ratings.filter(worker=current)
    return ratings.none()


def submit_rating(*, ticket_id, actor, stars, comment=""):
    if type(stars) is not int or not 1 <= stars <= 5:
        raise ValidationError("评分必须是1至5的整数。")
    if not isinstance(comment, str) or len(comment) > 2000:
        raise ValidationError("评语不能超过2000字。")

    def operation():
        with transaction.atomic():
            ticket = lock_ticket_for_workflow(ticket_id)
            if not can_rate(actor, ticket):
                raise PermissionDenied("仅报修人可以评价本人已完成工单。")
            if TicketRating.objects.filter(ticket=ticket).exists():
                raise ValidationError("该工单已评价，不能重复提交。")
            return TicketRating.objects.create(ticket=ticket, reporter_id=ticket.reporter_id,
                                               worker_id=ticket.current_assignee_id,
                                               stars=stars, comment=comment.strip())
    return _run_ticket_operation(operation)


def hide_comment(*, ticket_id, actor, reason):
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 1000:
        raise ValidationError("请填写不超过1000字的隐藏理由。")

    def operation():
        with transaction.atomic():
            lock_ticket_for_workflow(ticket_id)
            if not can_manage_ticket(actor):
                raise PermissionDenied("只有管理员可以隐藏评语。")
            rating = TicketRating.objects.get(ticket_id=ticket_id)
            if RatingModeration.objects.filter(rating=rating).exists():
                raise ValidationError("该评语已隐藏。")
            return RatingModeration.objects.create(rating=rating, actor_id=actor.pk, reason=reason.strip())
    return _run_ticket_operation(operation)


def rating_context(actor, ticket):
    # Only safe scalar values enter the ordinary page; hidden text stays out of context.
    rating = visible_ratings(actor).filter(ticket=ticket).select_related("moderation").first()
    hidden = rating is not None and hasattr(rating, "moderation")
    return {"rating_data": None if rating is None else {
                "stars": rating.stars, "comment": "" if hidden else rating.comment,
                "hidden": hidden, "created_at": rating.created_at},
            "can_submit_rating": can_rate(actor, ticket) and rating is None,
            "can_moderate_rating": can_manage_ticket(actor)}
