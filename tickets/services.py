import time

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, OperationalError, connection, transaction
from django.db.models import F
from django.utils import timezone

from accounts.models import User
from accounts.database_retry import retry_sqlite_lock
from locations.models import MaintenanceDepartment
from locations.scope import validate_repair_scope

from .models import Ticket, TicketDailySequence, TicketHistory
from .permissions import can_manage_ticket, can_transition_ticket, require_create_permission


class TicketNumberExhausted(ValidationError):
    pass


class TicketCreationFailed(ValidationError):
    pass


class TicketOperationFailed(ValidationError):
    pass


TICKET_OPERATION_RETRIES = 5


def _run_ticket_operation(operation):
    """Run a complete ticket mutation with safe feedback and lock retries."""

    for attempt in range(TICKET_OPERATION_RETRIES):
        try:
            return operation()
        except (PermissionDenied, ValidationError):
            raise
        except OperationalError as exc:
            if "locked" in str(exc).lower() and attempt < TICKET_OPERATION_RETRIES - 1:
                time.sleep(0.02 * (attempt + 1))
                continue
            raise TicketOperationFailed(
                "系统暂时繁忙，工单未发生变化，请稍后重试。"
            ) from exc
        except DatabaseError as exc:
            raise TicketOperationFailed(
                "工单操作暂时无法完成，数据未发生变化，请稍后重试。"
            ) from exc
        except Exception as exc:
            raise TicketOperationFailed(
                "工单操作暂时无法完成，数据未发生变化，请稍后重试。"
            ) from exc
    raise RuntimeError("unreachable")


def _next_ticket_number(business_date):
    sequence, _ = TicketDailySequence.objects.get_or_create(
        business_date=business_date,
        defaults={"last_value": 0},
    )
    advanced = TicketDailySequence.objects.filter(
        pk=sequence.pk,
        last_value__lt=9999,
    ).update(last_value=F("last_value") + 1)
    if not advanced:
        raise TicketNumberExhausted("当日工单编号已用尽，请联系管理员。")
    sequence.refresh_from_db(fields=("last_value",))
    return f"CS{business_date:%Y%m%d}{sequence.last_value:04d}"


@retry_sqlite_lock
def _create_ticket_once(
    *,
    reporter,
    building,
    fault_category,
    title,
    description,
    location_kind,
    room_number="",
    public_area=None,
    public_area_other="",
    preferred_visit_time="",
    validated_photos=(),
):
    from .photo_services import photo_write_batch, persist_photos

    with photo_write_batch() as saved_photos, transaction.atomic(durable=True):
        business_date = timezone.localdate()
        if connection.vendor == "sqlite":
            # Acquire the writer before reading permissions or sequence rows.
            # Even an UPDATE matching no rows takes SQLite's write lock, without
            # consuming a number. This avoids competing read-to-write upgrades.
            TicketDailySequence.objects.filter(business_date=business_date).update(
                last_value=F("last_value"),
            )
        reporter = require_create_permission(reporter)
        normalized_location = validate_repair_scope(
            reporter=reporter,
            building=building,
            fault_category=fault_category,
            location_kind=location_kind,
            room_number=room_number,
            public_area=public_area,
            public_area_other=public_area_other,
        )
        reporter = normalized_location["reporter"]
        building = normalized_location["building"]
        fault_category = normalized_location["fault_category"]
        if not (reporter.phone or "").strip():
            raise ValidationError(
                {"reporter": "请先在个人资料中补齐手机号后再提交报修。"}
            )
        number = _next_ticket_number(business_date)
        ticket = Ticket(
            number=number,
            reporter=reporter,
            building=building,
            fault_category=fault_category,
            title=title,
            description=description,
            location_kind=normalized_location["location_kind"],
            location_detail=normalized_location["location_detail"],
            preferred_visit_time=preferred_visit_time,
            scheduled_visit_time=preferred_visit_time,
            contact_name_snapshot=reporter.real_name or reporter.username,
            contact_phone_snapshot=reporter.phone,
            reporter_role_snapshot=reporter.role,
            building_name_snapshot=building.name,
            building_type_snapshot=building.building_type,
            category_name_snapshot=fault_category.name,
            category_teacher_only_snapshot=fault_category.is_teacher_only,
            priority=Ticket.Priority.NORMAL,
            status=Ticket.Status.PENDING_ACCEPTANCE,
        )
        ticket.full_clean()
        ticket.save()
        try:
            TicketHistory.objects.create(
                ticket=ticket,
                event_type=TicketHistory.EventType.CREATED,
                actor=reporter,
                to_status=Ticket.Status.PENDING_ACCEPTANCE,
                description="报修人提交工单。",
                metadata={"number": ticket.number},
            )
        except OperationalError:
            raise
        except Exception as exc:
            raise TicketCreationFailed(
                "工单暂时无法提交，请稍后重试。"
            ) from exc
        persist_photos(ticket, reporter, validated_photos, saved_photos)
        if reporter.role in (User.Role.STUDENT, User.Role.TEACHER):
            from .auto_dispatch import dispatch_new_submission
            return dispatch_new_submission(ticket)
        return ticket


def create_ticket(**kwargs):
    """Create a ticket and its first history entry in one transaction.

    The inner operation acquires SQLite's writer before reading and retries
    lock contention with bounded, staggered waits outside the whole transaction.
    Failed attempts roll back the number, ticket, history and uploaded files.
    """

    from .photo_forms import validate_photos
    kwargs["validated_photos"] = validate_photos(kwargs.pop("photos", ()))
    if kwargs["validated_photos"]:
        from .photo_services import prepare_photo_upload
        prepare_photo_upload()
    try:
        return _create_ticket_once(**kwargs)
    except OperationalError as exc:
        raise TicketCreationFailed("系统暂时繁忙，请稍后重试。") from exc
    except (DatabaseError, OSError) as exc:
        raise TicketCreationFailed("工单暂时无法提交，请稍后重试。") from exc


ALLOWED_STATUS_TRANSITIONS = {
    Ticket.Status.PENDING_ACCEPTANCE: {
        Ticket.Status.REJECTED,
    },
    Ticket.Status.PENDING_WORK: {
        Ticket.Status.IN_PROGRESS,
    },
    Ticket.Status.IN_PROGRESS: {
        Ticket.Status.PENDING_CONFIRMATION,
    },
    Ticket.Status.PENDING_CONFIRMATION: {
        Ticket.Status.IN_PROGRESS,
        Ticket.Status.COMPLETED,
    },
}


def lock_ticket_for_workflow(ticket_id):
    """Read the current ticket after acquiring its workflow write lock."""
    if connection.vendor == "sqlite":
        Ticket.objects.filter(pk=ticket_id).update(updated_at=F("updated_at"))
    return Ticket.objects.select_for_update().get(pk=ticket_id)


def _transition_ticket_once(*, ticket, actor, to_status, description="", metadata=None):
    if to_status not in ALLOWED_STATUS_TRANSITIONS.get(ticket.status, set()):
        raise ValidationError({"status": "不允许执行该工单状态变更。"})
    with transaction.atomic():
        locked = lock_ticket_for_workflow(ticket.pk)
        current_actor = (
            User.objects.select_for_update()
            .filter(pk=getattr(actor, "pk", None))
            .first()
        )
        if to_status not in ALLOWED_STATUS_TRANSITIONS.get(locked.status, set()):
            raise ValidationError({"status": "工单状态已变化，请刷新后重试。"})
        if not can_transition_ticket(current_actor, locked, to_status):
            raise PermissionDenied("当前账号无权执行该状态变更。")
        if to_status in {
            Ticket.Status.IN_PROGRESS,
            Ticket.Status.PENDING_CONFIRMATION,
            Ticket.Status.COMPLETED,
        }:
            raise ValidationError("维修状态必须通过维修结果和确认专用接口变更。")
        old_status = locked.status
        locked.status = to_status
        locked.save(update_fields=("status", "updated_at"))
        TicketHistory.objects.create(
            ticket=locked,
            event_type=TicketHistory.EventType.STATUS_CHANGED,
            actor=current_actor,
            from_status=old_status,
            to_status=to_status,
            description=description,
            metadata=metadata or {},
        )
        return locked


def transition_ticket(*, ticket, actor, to_status, description="", metadata=None):
    """Shared atomic status/history primitive for Issues #21-#24."""
    # 兼容旧的开始维修调用，仍检查版本、冻结与权限。
    if (
        ticket.status == Ticket.Status.PENDING_WORK
        and to_status == Ticket.Status.IN_PROGRESS
    ):
        from .repair_services import start_repair
        return start_repair(
            ticket_id=ticket.pk, actor=actor, version=ticket.repair_version
        )

    return _run_ticket_operation(
        lambda: _transition_ticket_once(
            ticket=ticket,
            actor=actor,
            to_status=to_status,
            description=description,
            metadata=metadata,
        )
    )


PRIORITY_EDITABLE_STATUSES = {
    Ticket.Status.PENDING_ACCEPTANCE,
    Ticket.Status.PENDING_WORK,
}


def _current_manager(actor):
    actor = (
        User.objects.select_for_update()
        .filter(pk=getattr(actor, "pk", None))
        .first()
    )
    if not can_manage_ticket(actor):
        raise PermissionDenied("当前账号无权管理工单。")
    return actor


def _active_department_for_update(department):
    current = MaintenanceDepartment.objects.select_for_update().filter(
        pk=getattr(department, "pk", None), is_active=True,
    ).first()
    if current is None:
        raise ValidationError({"department": "请选择启用的承办部门。"})
    return current


def _eligible_worker_for_update(worker, department, ticket):
    from .recommendations import current_rule, matching_workers

    worker = (
        User.objects.select_for_update()
        .filter(pk=getattr(worker, "pk", None))
        .first()
    )
    if worker is None or not worker.can_handle_maintenance:
        raise ValidationError(
            {"worker": "只能分派给账号和维修资质均已通过且仍启用的维修人员。"}
        )
    if not department.members.filter(pk=worker.pk).exists():
        raise ValidationError({"worker": "维修人员须是所选承办部门的成员。"})
    if not matching_workers(User.objects.filter(pk=worker.pk), current_rule(ticket)).exists():
        raise ValidationError({"worker": "此人员当前不可接单，或技能及有效资质不符合最新规则。"})
    from .visit_slots import occupied_workers
    if worker.pk in occupied_workers(ticket):
        raise ValidationError({"worker": f"该维修人员在 {ticket.scheduled_visit_time} 时段已有工单，每个半小时时段只能分配一单。"})
    return worker


def assignment_metadata(worker):
    return {
        "assignee_id": worker.pk if worker else None,
        "assignee_username": worker.username if worker else "",
        "assignee_name": worker.real_name if worker else "",
    }


def department_metadata(ticket):
    return {"department_id": ticket.department_id, "department_name": ticket.department_name_snapshot}


def record_assignment(ticket, manager, old_status, description, basis=None):
    worker = ticket.current_assignee
    TicketHistory.objects.create(
        ticket=ticket, actor=manager, event_type=TicketHistory.EventType.ASSIGNED,
        from_status=old_status, to_status=ticket.status,
        description=f"{description}{worker.real_name or worker.username}（{worker.username}）。",
        metadata={**(basis or {}), **assignment_metadata(worker), **department_metadata(ticket),
                  "version": ticket.repair_version},
    )


def accept_and_assign_ticket(*, ticket, actor, worker, department=None, version=None,
                             selection_reason="", automatic=False):
    """Accept into the department queue or accept and assign in one transaction."""
    from .repair_services import RepairConflict, _check_version, require_repair_unfrozen

    def operation():
        with transaction.atomic():
            locked = lock_ticket_for_workflow(ticket.pk)
            manager = _current_manager(actor)
            require_repair_unfrozen(locked)
            _check_version(locked, ticket.repair_version if version is None else version)
            if locked.status != Ticket.Status.PENDING_ACCEPTANCE or locked.current_assignee_id is not None:
                raise RepairConflict("只有无人处理的待受理工单可以受理。")
            target = _active_department_for_update(department or locked.fault_category.suggested_department)
            current_worker = _eligible_worker_for_update(worker, target, locked) if worker is not None else None
            from .recommendations import assignment_basis
            basis = assignment_basis(locked, target, manager, current_worker, selection_reason)
            old_status = locked.status
            locked.status = Ticket.Status.PENDING_WORK
            locked.department = target
            locked.department_name_snapshot = target.name
            locked.current_assignee = current_worker
            locked.repair_version += 1
            locked.full_clean()
            locked.save(update_fields=("status", "department", "department_name_snapshot",
                                       "current_assignee", "repair_version", "updated_at"))
            TicketHistory.objects.create(
                ticket=locked,
                event_type=TicketHistory.EventType.STATUS_CHANGED,
                actor=manager,
                from_status=old_status,
                to_status=Ticket.Status.PENDING_WORK,
                description=(("系统自动受理工单" if automatic else "管理员受理工单")
                             + f"，承办部门为{target.name}。"
                             + ("已完成首次分派。" if current_worker else "已进入待分派队列。")),
                metadata={"action": "accepted", "automatic": automatic, **department_metadata(locked),
                          "version": locked.repair_version},
            )
            if current_worker:
                record_assignment(locked, manager, old_status, "首次分派给维修人员：", basis)
            return locked

    return _run_ticket_operation(operation)


def reject_ticket(*, ticket, actor, reason):
    """Permanently reject a pending ticket and retain the mandatory reason."""

    reason = (reason or "").strip()
    if not reason:
        raise ValidationError({"reason": "不予受理必须填写原因。"})
    return _run_ticket_operation(
        lambda: _transition_ticket_once(
            ticket=ticket,
            actor=_current_manager(actor),
            to_status=Ticket.Status.REJECTED,
            description=f"不予受理：{reason}",
            metadata={"action": "rejected", "reason": reason},
        )
    )


def set_ticket_priority(*, ticket, actor, priority):
    if priority not in Ticket.Priority.values:
        raise ValidationError({"priority": "请选择有效的工单优先级。"})

    def operation():
        with transaction.atomic():
            locked = lock_ticket_for_workflow(ticket.pk)
            manager = _current_manager(actor)
            if locked.status not in PRIORITY_EDITABLE_STATUSES:
                raise ValidationError(
                    {"priority": "只有待受理或待处理工单可以修改优先级。"}
                )
            if locked.priority == priority:
                raise ValidationError({"priority": "工单已经是该优先级。"})
            old_priority = locked.priority
            locked.priority = priority
            locked.save(update_fields=("priority", "updated_at"))
            TicketHistory.objects.create(
                ticket=locked,
                event_type=TicketHistory.EventType.PRIORITY_CHANGED,
                actor=manager,
                from_status=locked.status,
                to_status=locked.status,
                description=(
                    f"优先级由 {Ticket.Priority(old_priority).label} 调整为 "
                    f"{Ticket.Priority(priority).label}。"
                ),
                metadata={
                    "from_priority": old_priority,
                    "to_priority": priority,
                },
            )
            return locked

    return _run_ticket_operation(operation)
