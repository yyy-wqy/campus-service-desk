"""Atomic reassignment using the same lock/version as repair and cancellation."""
from django.core.exceptions import ValidationError
from django.db import transaction

from .models import Ticket, TicketHistory
from .permissions import can_manage_ticket
from .repair_services import RepairConflict, _check_version, require_repair_unfrozen
from .services import (
    _current_manager, _eligible_worker_for_update,
    _run_ticket_operation, lock_ticket_for_workflow,
)


def can_transfer_ticket(actor, ticket):
    return (
        can_manage_ticket(actor)
        and ticket.status in {Ticket.Status.PENDING_WORK, Ticket.Status.IN_PROGRESS}
        and ticket.current_assignee_id is not None
        and not ticket.cancellation_pending
    )


def transfer_ticket(*, ticket_id, actor, worker, reason, version):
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
                raise RepairConflict("只有已分派的待处理或处理中工单可以转派，请刷新页面。")
            current_worker = _eligible_worker_for_update(worker)
            if current_worker.pk == ticket.current_assignee_id:
                raise ValidationError({"worker": "新维修人员不能与当前处理人相同。"})
            previous = ticket.current_assignee
            ticket.current_assignee = current_worker
            ticket.repair_version += 1
            ticket.full_clean()
            ticket.save(update_fields=("current_assignee", "repair_version", "updated_at"))
            TicketHistory.objects.create(
                ticket=ticket, actor=manager,
                event_type=TicketHistory.EventType.TRANSFERRED,
                from_status=ticket.status, to_status=ticket.status,
                description=(f"由 {previous.real_name or previous.username}（{previous.username}）"
                             f"转派给 {current_worker.real_name or current_worker.username}"
                             f"（{current_worker.username}）。原因：{reason}"),
                metadata={
                    "action": "transferred", "reason": reason,
                    "previous_assignee_id": previous.pk,
                    "previous_assignee_username": previous.username,
                    "previous_assignee_name": previous.real_name,
                    "assignee_id": current_worker.pk,
                    "assignee_username": current_worker.username,
                    "assignee_name": current_worker.real_name,
                    "version": ticket.repair_version,
                },
            )
            return ticket

    return _run_ticket_operation(operation)
