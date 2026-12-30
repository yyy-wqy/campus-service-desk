from datetime import datetime, time

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .auto_dispatch import queue_state
from .models import DispatchRecord, TicketHistory
from .recommendations import is_slot_capacity_hold
from .repair_services import RepairConflict, _check_version, require_repair_unfrozen
from .services import _current_manager, _run_ticket_operation, lock_ticket_for_workflow

Outcome = DispatchRecord.Outcome


def visit_reschedulable(ticket):
    return bool(ticket.awaiting_assignment and ticket.department_id and not ticket.cancellation_pending)


def _clean_visit_time(visit_time):
    if not isinstance(visit_time, str):
        raise ValidationError({"visit_time": "请选择有效的预约时段。"})
    try:
        slot = datetime.strptime(visit_time, "%Y-%m-%d %H:%M")
    except ValueError:
        raise ValidationError({"visit_time": "请选择有效的预约时段。"})
    if (
        slot.strftime("%Y-%m-%d %H:%M") != visit_time
        or slot.minute not in (0, 30)
        or slot.time() < time(8, 0)
        or slot.time() > time(21, 0)
    ):
        raise ValidationError({"visit_time": "请选择 08:00 至 21:00 之间的整点或半点。"})
    now = timezone.localtime()
    if slot.date() < now.date() or (
        slot.date() == now.date() and slot.strftime("%H:%M") <= now.strftime("%H:%M")
    ):
        raise ValidationError({"visit_time": "请选择晚于当前时间的预约时段。"})
    return visit_time


def reschedule_ticket_visit(*, ticket_id, actor, visit_time, reason, version):
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 1000:
        raise ValidationError({"reason": "请填写不超过1000字的改约原因。"})
    reason = reason.strip()
    visit_time = _clean_visit_time(visit_time)

    def operation():
        with transaction.atomic():
            ticket = lock_ticket_for_workflow(ticket_id)
            manager = _current_manager(actor)
            require_repair_unfrozen(ticket)
            _check_version(ticket, version)
            if not visit_reschedulable(ticket):
                raise RepairConflict("只有待分派队列中的工单可以改约，请刷新后重试。")
            # Manual queues can change appointment without rejoining dispatch.
            eligible, hold = queue_state(ticket)
            previous = ticket.scheduled_visit_time
            if visit_time == previous:
                raise ValidationError({"visit_time": "新的预约时段与当前预约时段相同。"})
            ticket.scheduled_visit_time = visit_time
            ticket.repair_version = version + 1
            ticket.save(update_fields=("scheduled_visit_time", "repair_version", "updated_at"))
            released = eligible and hold is not None and is_slot_capacity_hold(hold)
            if released:
                DispatchRecord.objects.create(
                    ticket=ticket,
                    version=version,
                    actor=manager,
                    outcome=Outcome.RELEASE,
                    reason=f"管理员已改约至 {visit_time}，解除原时段约满的人工待分派状态，恢复自动排队。",
                )
            TicketHistory.objects.create(
                ticket=ticket,
                actor=manager,
                event_type=TicketHistory.EventType.VISIT_RESCHEDULED,
                from_status=ticket.status,
                to_status=ticket.status,
                description=f"预约时段由 {previous or '未填写'} 改约为 {visit_time}。原因：{reason}",
                metadata={
                    "action": "visit_rescheduled",
                    "previous_visit_time": previous,
                    "visit_time": visit_time,
                    "reason": reason,
                    "released_manual_hold": released,
                    "version": ticket.repair_version,
                },
            )
            return ticket

    return _run_ticket_operation(operation)
