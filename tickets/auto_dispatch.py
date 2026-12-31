"""Consume the existing department queue. Each ticket is its own transaction."""
import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, transaction
from django.db.models import Max, Q

from accounts.models import User
from locations.models import FaultCategory

from .models import DispatchRecord, DispatchRule, DispatchSwitch, Ticket, TicketHistory
from .recommendations import build_recommendation, current_rule, record_recommendation
from .repair_services import RepairConflict, _check_version, require_repair_unfrozen
from .services import _current_manager, _run_ticket_operation, lock_ticket_for_workflow
from .transfer_services import _assign_locked_queue_ticket

logger = logging.getLogger(__name__)
Outcome = DispatchRecord.Outcome


def latest_switches():
    ids = DispatchSwitch.objects.values("category_id").annotate(last=Max("pk")).values("last")
    return {s.category_id: s for s in DispatchSwitch.objects.filter(pk__in=ids)}


def configure_dispatch(*, category_id, actor, enabled, expected):
    @transaction.atomic
    def operation():
        category = FaultCategory.objects.select_for_update().get(pk=category_id)
        manager = _current_manager(actor)
        last = DispatchSwitch.objects.filter(category=category).last()
        if (last.pk if last else 0) != expected:
            raise RepairConflict("开关已变更，请刷新后重试。")
        if enabled and (not category.is_active or not DispatchRule.objects.filter(category=category).exists()):
            raise ValidationError("请先启用故障类别并配置资质推荐规则。")
        return DispatchSwitch.objects.create(category=category, actor=manager, enabled=enabled)

    return _run_ticket_operation(operation)


def queue_state(ticket):
    """Return eligibility and any hold for this queue entry, even after a cancellation review."""
    if not ticket.awaiting_assignment or ticket.cancellation_pending or not ticket.department_id:
        return False, None
    event = ticket.history.filter(
        Q(event_type=TicketHistory.EventType.STATUS_CHANGED, metadata__action="accepted")
        | Q(event_type__in=[TicketHistory.EventType.TRANSFERRED, TicketHistory.EventType.ASSIGNED])
    ).order_by("-pk").first()
    if not event or event.to_status != Ticket.Status.PENDING_WORK:
        return False, None
    data = event.metadata
    if data.get("department_id") != ticket.department_id or not isinstance(data.get("version"), int):
        return False, None
    if event.event_type == TicketHistory.EventType.TRANSFERRED:
        if data.get("assignee_id"):
            return False, None
        if data.get("report_edit"):
            if not data.get("resume_auto_dispatch"):
                return False, None
        # Removing a worker without changing departments is a manual intervention,
        # except when a reporter edit explicitly revalidates an automatic queue.
        elif data.get("previous_department_id") == ticket.department_id:
            return False, None
    elif event.event_type != TicketHistory.EventType.STATUS_CHANGED:
        return False, None
    if data["version"] > ticket.repair_version:
        return False, None
    last = ticket.dispatch_records.filter(version__gte=data["version"]).order_by("-version").first()
    hold = last if last and last.outcome in (Outcome.TAKEOVER, Outcome.MANUAL) else None
    return True, hold


def _record(ticket, version, actor, outcome, reason, **details):
    if outcome != Outcome.ASSIGNED:
        ticket.repair_version = version + 1
        ticket.save(update_fields=("repair_version", "updated_at"))
    return DispatchRecord.objects.create(ticket=ticket, version=version, actor=actor,
                                         outcome=outcome, reason=reason, **details)


def set_takeover(*, ticket_id, actor, version, takeover):
    @transaction.atomic
    def operation():
        ticket = lock_ticket_for_workflow(ticket_id)
        manager = _current_manager(actor)
        require_repair_unfrozen(ticket)
        _check_version(ticket, version)
        eligible, hold = queue_state(ticket)
        if not eligible or bool(hold) == takeover:
            raise RepairConflict("此工单的排队状态已变化，请刷新后重试。")
        if takeover:
            return _record(ticket, version, manager, Outcome.TAKEOVER, "管理员已暂停本单自动派单。")
        return _record(ticket, version, manager, Outcome.RELEASE, "管理员已解除接管，按类别开关排队。")

    return _run_ticket_operation(operation)


def _attempt(ticket, category, switch, version, initiated_by):
    actor = initiated_by or switch.actor
    rule = snapshot = None

    def manual(reason):
        # A savepoint rolls back database writes but not attributes set on the instance.
        ticket.refresh_from_db()
        return _record(ticket, version, actor, Outcome.MANUAL, reason,
                       switch=switch, snapshot=snapshot, rule=rule)

    try:
        # Keep the recommendation if the subsequent assignment or notification rolls back.
        with transaction.atomic():
            rule = current_rule(ticket)
            _current_manager(switch.actor)
            if not category.is_active or not ticket.department.is_active:
                return manual("故障类别或承办部门已停用，请核查。")
            if not rule:
                return manual("未配置资质推荐规则，请人工核查。")
            snapshot = record_recommendation(ticket, ticket.department, actor)
        if not snapshot.candidates:
            return manual("未能自动分派：" + snapshot.explanation)
        first = snapshot.candidates[0]
        reason = f"按规则 #{snapshot.rule_id} 选择排名第一的 {first['name']}（编号 {first['id']}，在手 {first['load']} 单）。"
        with transaction.atomic():
            _assign_locked_queue_ticket(ticket, actor, User(pk=first["id"]), version,
                                        reason, snapshot=snapshot)
    except OperationalError as exc:
        if "locked" in str(exc).lower():
            raise  # Retry the whole transaction via _run_ticket_operation.
        logger.exception("Dispatch dependency unavailable for ticket %s", ticket.pk)
        return manual("派单依赖不可用，请人工核查。")
    except PermissionDenied:
        return manual("开启自动派单的管理员权限已变更，请重新授权。")
    except ValidationError as exc:
        return manual("提交复核失败：" + "；".join(exc.messages))
    except Exception:
        logger.exception("Dispatch failed for ticket %s", ticket.pk)
        return manual("推荐、分派或通知服务异常，请人工核查。")
    return _record(ticket, version, actor, Outcome.ASSIGNED, reason,
                   switch=switch, snapshot=snapshot, rule=snapshot.rule)


def dispatch_new_submission(ticket):
    """Run inside creation, with a savepoint so a routing failure preserves the report."""
    from .services import accept_and_assign_ticket

    try:
        with transaction.atomic():
            category = FaultCategory.objects.select_for_update().get(pk=ticket.fault_category_id)
            switch = DispatchSwitch.objects.filter(category=category).last()
            if not switch or not switch.enabled:
                return ticket
            department = category.suggested_department
            if not department or not department.is_active:
                _record(ticket, ticket.repair_version, switch.actor, Outcome.MANUAL,
                        "未配置可用的建议部门，请人工受理。", switch=switch)
                return ticket
            try:
                with transaction.atomic():
                    queued = accept_and_assign_ticket(
                        ticket=ticket, actor=switch.actor, worker=None, department=department,
                        automatic=True,
                    )
                    _attempt(queued, category, switch, queued.repair_version, None)
                    return queued
            except PermissionDenied:
                reason = "开启自动派单的管理员权限已变更，请人工受理并重新授权。"
            except Exception:
                logger.exception("Automatic acceptance failed for ticket %s", ticket.pk)
                reason = "自动受理或派单异常，请人工受理。"
            _record(ticket, ticket.repair_version, switch.actor, Outcome.MANUAL, reason, switch=switch)
            return ticket
    except Exception:
        # Even a failed dispatch audit must not discard the student's submission.
        logger.exception("Could not process submission routing for ticket %s", ticket.pk)
        ticket.refresh_from_db()
        return ticket


def dispatch_one(*, ticket_id, version, switch_id, initiated_by=None):
    @transaction.atomic
    def operation():
        ticket = lock_ticket_for_workflow(ticket_id)
        if initiated_by is not None:
            _current_manager(initiated_by)
        if ticket.repair_version != version:
            return ticket.dispatch_records.filter(version=version, switch_id=switch_id).first()
        eligible, hold = queue_state(ticket)
        if not eligible or hold:
            return None
        category = FaultCategory.objects.select_for_update().get(pk=ticket.fault_category_id)
        switch = DispatchSwitch.objects.filter(category=category).last()
        if not switch or not switch.enabled or switch.pk != switch_id:
            return None
        return _attempt(ticket, category, switch, version, initiated_by)

    return _run_ticket_operation(operation)


def queue_tickets(category_ids):
    return Ticket.objects.filter(
        status=Ticket.Status.PENDING_WORK, current_assignee__isnull=True,
        cancellation_pending=False, department__isnull=False, fault_category_id__in=category_ids,
    ).order_by("-priority", "created_at", "pk")


def run_dispatch(*, category_id=None, limit=100, expected=None, initiated_by=None):
    switches = {k: s for k, s in latest_switches().items() if s.enabled
                and (category_id is None or k == category_id)}
    if expected is not None and (category_id not in switches or switches[category_id].pk != expected):
        raise RepairConflict("开关已变更，请刷新后重试。")
    triggers = queue_tickets(switches.keys()).values_list("pk", "repair_version", "fault_category_id")
    records = []
    for pk, version, category in triggers:
        record = dispatch_one(ticket_id=pk, version=version, switch_id=switches[category].pk,
                              initiated_by=initiated_by)
        if record:
            records.append(record)
            if len(records) >= limit:
                break
    return records


def preview_dispatch(category_ids, actor=None, limit=100):
    """Read-only estimates at current load. No simulated writes or notifications."""
    rows = []
    for ticket in queue_tickets(category_ids).select_related("department", "fault_category"):
        eligible, hold = queue_state(ticket)
        if not eligible:
            continue
        snapshot = None
        if hold:
            reason = hold.reason
        elif not ticket.fault_category.is_active or not ticket.department.is_active:
            reason = "故障类别或承办部门已停用。"
        else:
            try:
                snapshot = build_recommendation(ticket, ticket.department, actor)
                reason = snapshot.explanation
            except Exception:
                logger.exception("Dispatch preview failed for ticket %s", ticket.pk)
                reason = "推荐服务异常，请人工核查。"
        rows.append({"ticket": ticket, "snapshot": snapshot, "reason": reason, "hold": hold})
        if len(rows) >= limit:
            break
    return rows
