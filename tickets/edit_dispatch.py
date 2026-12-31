"""Revalidate routing inside the reporter edit's locked transaction."""
from django.core.exceptions import ValidationError

from locations.models import FaultCategory

from .auto_dispatch import Outcome, _attempt, _record, dispatch_new_submission
from .models import DispatchSwitch, Ticket, TicketHistory
from .services import (
    _active_department_for_update, _eligible_worker_for_update,
    assignment_metadata, department_metadata,
)


def recheck_report_assignment(ticket, actor, *, category_changed, previous_queue):
    if ticket.status == Ticket.Status.PENDING_ACCEPTANCE:
        return dispatch_new_submission(ticket)

    category = FaultCategory.objects.select_for_update().get(pk=ticket.fault_category_id)
    switch = DispatchSwitch.objects.filter(category=category).last()
    eligible, hold = previous_queue
    manual_queue = ticket.awaiting_assignment and not eligible
    takeover = hold if hold and hold.outcome == Outcome.TAKEOVER else None
    previous_worker = ticket.current_assignee
    previous_department = department_metadata(ticket)
    target = category.suggested_department if category_changed else ticket.department
    try:
        department = _active_department_for_update(target)
    except ValidationError:
        department = None

    worker = None
    if department and previous_worker:
        try:
            # Locks the worker before checking qualifications and capacity. Both
            # manual assignment and auto-dispatch use this same commit gate.
            worker = _eligible_worker_for_update(previous_worker, department, ticket)
        except ValidationError:
            pass
    if worker and department.pk == ticket.department_id:
        return ticket

    old_status = ticket.status
    ticket.department = department
    if department is None:
        ticket.department_name_snapshot = ""
        # Keep manual control across a missing department and a later edit.
        # A new automatic acceptance must not bypass that control.
        if not takeover and not manual_queue:
            ticket.status = Ticket.Status.PENDING_ACCEPTANCE
    elif department.pk != previous_department["department_id"]:
        ticket.department_name_snapshot = department.name
    ticket.current_assignee = worker
    ticket.repair_version += 1
    ticket.full_clean()
    ticket.save(update_fields=(
        "department", "department_name_snapshot", "current_assignee",
        "status", "repair_version", "updated_at",
    ))
    reason = "报修人修改信息后，系统重新校验承办部门、维修资质及预约时段。"
    TicketHistory.objects.create(
        ticket=ticket, actor=actor, event_type=TicketHistory.EventType.TRANSFERRED,
        from_status=old_status, to_status=ticket.status,
        description=reason + ("已保留符合要求的维修人员。" if worker else "等待重新安排维修人员。"),
        metadata={
            "action": "transferred", "reason": reason, "report_edit": True,
            "resume_auto_dispatch": not manual_queue,
            **{f"previous_{key}": value for key, value in previous_department.items()},
            **{f"previous_{key}": value for key, value in assignment_metadata(previous_worker).items()},
            **department_metadata(ticket), **assignment_metadata(worker),
            "version": ticket.repair_version,
        },
    )
    if worker:
        return ticket
    if takeover:
        _record(ticket, ticket.repair_version, takeover.actor, Outcome.TAKEOVER,
                "报修信息已更新；管理员的人工接管继续保留。" + takeover.reason)
    elif not department:
        _record(ticket, ticket.repair_version, actor, Outcome.MANUAL,
                "修改后未找到可用的承办部门，请管理员重新受理。")
    elif manual_queue:
        _record(ticket, ticket.repair_version, actor, Outcome.MANUAL,
                "报修信息已更新；保留管理员的人工安排，等待重新分派。")
    elif switch and switch.enabled:
        _attempt(ticket, category, switch, ticket.repair_version, None)
    return ticket
