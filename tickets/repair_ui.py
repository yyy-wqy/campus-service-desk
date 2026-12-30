from .models import Ticket
from .permissions import can_confirm_ticket, can_process_ticket
from .repair_forms import REPAIR_FORMS


def workflow_summary(ticket):
    stages = ["提交报修", "受理派单", "维修处理", "报修人确认", "完成"]
    positions = {"pending_acceptance": 0, "pending_work": 1,
                 "in_progress": 2, "pending_confirmation": 3, "completed": 4}
    hints = {
        "pending_acceptance": "等待管理员受理并安排维修人员。",
        "pending_work": "等待当前维修人员开始维修。" if ticket.current_assignee_id else "等待分派维修人员。",
        "in_progress": "维修人员正在处理，完成后将提交结果供报修人确认。",
        "pending_confirmation": "维修结果已提交，请原报修人核对后确认；未解决可退回继续维修。",
        "completed": "报修人已确认解决，本工单已完成。",
        "cancelled": "工单已取消，处理流程已结束。",
        "rejected": "工单未获受理，可在处理记录中查看原因。",
    }
    position = positions.get(ticket.status)
    return {
        "workflow_hint": "取消申请待审核，维修操作暂时冻结，等待管理员审核。" if ticket.cancellation_pending else hints.get(ticket.status, ""),
        "workflow_steps": [
            {"label": label, "state": "current" if index == position else
             "done" if position is not None and index < position else "upcoming"}
            for index, label in enumerate(stages)
        ] if position is not None else [],
    }


def repair_context(user, ticket, *, bound_form=None, action=None):
    results = list(
        ticket.repair_results.select_related("worker", "confirmation__reporter")
        .order_by("-round_number", "-pk")
    )
    latest = results[0] if results else None
    unfrozen = not ticket.cancellation_pending
    worker_allowed = can_process_ticket(user, ticket)
    reporter_allowed = can_confirm_ticket(user, ticket)
    initial = {"version": ticket.repair_version}

    context = {
        **workflow_summary(ticket),
        "latest_repair_result": latest,
        "repair_results": results,
        "repair_progress": ticket.repair_progress.select_related("worker")
        .order_by("round_number", "created_at", "pk"),
        "repair_error_form": bound_form,
        "can_start_repair": (
            worker_allowed and unfrozen
            and ticket.status == Ticket.Status.PENDING_WORK
        ),
        "can_add_repair_progress": (
            worker_allowed and unfrozen
            and ticket.status == Ticket.Status.IN_PROGRESS
        ),
        "can_submit_repair_result": (
            worker_allowed and unfrozen
            and ticket.status == Ticket.Status.IN_PROGRESS
        ),
        "can_confirm_repair_result": (
            reporter_allowed and unfrozen
            and ticket.status == Ticket.Status.PENDING_CONFIRMATION
            and latest is not None
            and getattr(latest, "confirmation", None) is None
        ),
    }

    if (ticket.status == Ticket.Status.IN_PROGRESS and latest
            and getattr(latest, "confirmation", None)
            and latest.confirmation.decision == "unresolved"
            and unfrozen):
        context["workflow_hint"] = "报修人反馈上轮未解决，已退回维修人员继续处理。"
        context["workflow_rework_reason"] = latest.confirmation.reason

    for key, form_class in REPAIR_FORMS.items():
        values = dict(initial)
        if key == "confirm" and latest is not None:
            values["result_id"] = latest.pk
        context[f"repair_{key}_form"] = (
            bound_form if key == action and bound_form is not None
            else form_class(initial=values, auto_id=f"repair_{key}_%s")
        )
    return context
