"""Atomic reassignment using the same lock/version as repair and cancellation."""
from django.core.exceptions import ValidationError
from django.db import transaction

from .recommendations import assignment_basis
from .models import Ticket, TicketHistory
from .permissions import can_manage_ticket
from .repair_services import RepairConflict, _check_version, require_repair_unfrozen
from .services import (
    _active_department_for_update, _current_manager, _eligible_worker_for_update,
    _run_ticket_operation, assignment_metadata, department_metadata,
    lock_ticket_for_workflow, record_assignment,
)


def can_transfer_ticket(actor, ticket):
    return (
        can_manage_ticket(actor)
        and ticket.status in {Ticket.Status.PENDING_WORK, Ticket.Status.IN_PROGRESS}
        and not ticket.cancellation_pending
    )


def transfer_ticket(*, ticket_id, actor, worker, reason, version, department=None):
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 1000:
        raise ValidationError({"reason": "请填写不超过1000字的转派原因。"})
    reason = reason.strip()

    def operation():
        with transaction.atomic():
            ticket = lock_ticket_for_workflow(ticket_id)
            manager = _current_manager(actor)
            require_repair_unfrozen(ticket)
            _check_version(ticket, version)
            if not can_transfer_ticket(manager, ticket):
                raise RepairConflict("只有待处理或处理中的工单可以调整承办部门或转派。")
            target = _active_department_for_update(department or ticket.department)
            if worker is None and ticket.status == Ticket.Status.IN_PROGRESS:
                raise ValidationError({"worker": "处理中的工单必须指定合格的维修人员。"})
            current_worker = _eligible_worker_for_update(worker, target, ticket) if worker is not None else None
            basis = assignment_basis(ticket, target, manager, current_worker, reason)
            previous = ticket.current_assignee
            previous_department = department_metadata(ticket)
            department_changed = target.pk != ticket.department_id
            if not department_changed and current_worker == previous:
                raise ValidationError({"worker": "承办部门和当前处理人均未变化。"})
            ticket.department = target
            if department_changed:
                ticket.department_name_snapshot = target.name
            ticket.current_assignee = current_worker
            ticket.repair_version += 1
            ticket.full_clean()
            ticket.save(update_fields=("current_assignee", "department", "department_name_snapshot",
                                       "repair_version", "updated_at"))
            previous_name = (previous.real_name or previous.username) if previous else "待分派"
            worker_name = (current_worker.real_name or current_worker.username) if current_worker else "待分派"
            previous_department_name = previous_department["department_name"] or "未确定部门"
            TicketHistory.objects.create(
                ticket=ticket, actor=manager,
                event_type=TicketHistory.EventType.TRANSFERRED,
                from_status=ticket.status, to_status=ticket.status,
                description=(f"{previous_department_name} / {previous_name} → "
                             f"{ticket.department_name_snapshot} / {worker_name}。原因：{reason}"),
                metadata={
                    **basis, "action": "transferred", "reason": reason,
                    **{f"previous_{key}": value for key, value in previous_department.items()},
                    **{f"previous_{key}": value for key, value in assignment_metadata(previous).items()},
                    **department_metadata(ticket),
                    **assignment_metadata(current_worker),
                    "version": ticket.repair_version,
                },
            )
            return ticket

    return _run_ticket_operation(operation)


def _assign_locked_queue_ticket(ticket, actor, worker, version, selection_reason, *, snapshot=None):
    """Shared commit gate. Caller holds the workflow lock and transaction."""
    manager = _current_manager(actor)
    require_repair_unfrozen(ticket)
    _check_version(ticket, version)
    if not ticket.awaiting_assignment:
        raise RepairConflict("此工单已不在待分派队列，请刷新页面。")
    department = _active_department_for_update(ticket.department)
    ticket.current_assignee = _eligible_worker_for_update(worker, department, ticket)
    basis = assignment_basis(ticket, department, manager, ticket.current_assignee,
                             selection_reason, snapshot=snapshot)
    description = "从待分派队列分派给维修人员："
    if snapshot is not None:
        basis["automatic"] = True
        description = "从待分派队列自动分派给维修人员："
    ticket.repair_version += 1
    ticket.full_clean()
    ticket.save(update_fields=("current_assignee", "repair_version", "updated_at"))
    record_assignment(ticket, manager, ticket.status, description, basis)
    return ticket


def assign_queued_ticket(*, ticket_id, actor, worker, version, selection_reason=""):
    def operation():
        with transaction.atomic():
            ticket = lock_ticket_for_workflow(ticket_id)
            return _assign_locked_queue_ticket(ticket, actor, worker, version, selection_reason)

    return _run_ticket_operation(operation)
