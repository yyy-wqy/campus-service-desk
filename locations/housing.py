import random
import time
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import OperationalError, models, transaction
from django.utils import timezone

from accounts.models import User

from .models import Building, HousingChangeLog, StudentHousing

# 同一学生每 30 天最多自行更换 1 次住宿楼栋
HOUSING_CHANGE_INTERVAL = timedelta(days=30)

DORM = "dorm"

# SQLite 写锁竞争的有限重试次数；重试耗尽后返回可读提示，不抛 500
LOCK_RETRIES = 4


class HousingChangeTooSoon(ValidationError):
    """自助更换楼栋过于频繁。"""

    def __init__(self, next_allowed_at):
        self.next_allowed_at = next_allowed_at
        allowed = timezone.localtime(next_allowed_at).strftime("%Y-%m-%d %H:%M")
        super().__init__(f"每 30 天只能自行更换 1 次住宿楼栋，下次可更换时间：{allowed}")


class HousingChangeBusy(ValidationError):
    """并发写锁竞争，本次请求没有完成。"""

    def __init__(self):
        super().__init__("另一次换楼请求正在处理，请稍后刷新重试。")


def _run_with_lock_retry(operation, *args, **kwargs):
    """SQLite 并发写入会短暂返回 database is locked，做有限重试。"""

    for attempt in range(LOCK_RETRIES):
        try:
            return operation(*args, **kwargs)
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == LOCK_RETRIES - 1:
                raise HousingChangeBusy() from exc
            # Stagger retries so competing read transactions can finish upgrading to writes.
            time.sleep(random.uniform(0.025, 0.075) * (attempt + 1))
    raise HousingChangeBusy()


def next_allowed_change(housing):
    """返回下一次允许自助更换的时间；从未自助变更为 None。"""

    if housing is None or housing.last_self_change_at is None:
        return None
    return housing.last_self_change_at + HOUSING_CHANGE_INTERVAL


def get_housing(student):
    """读取住宿档案；并发写锁时重试，避免读操作直接把页面打成 500。"""

    return _run_with_lock_retry(
        lambda: StudentHousing.objects.select_related("building").filter(student=student).first()
    )


def get_housing_history(student):
    """Materialize history within the same bounded read-lock retry policy."""
    return _run_with_lock_retry(lambda: list(
        HousingChangeLog.objects.filter(student=student)
        .select_related("actor", "from_building", "to_building")
        .order_by("-created_at", "-pk")
    ))


def _check_target(building):
    if building.building_type != DORM:
        raise ValidationError({"building": "住宿楼栋只能选择宿舍楼。"})
    if not building.is_active:
        raise ValidationError({"building": "该楼栋已停用，请重新选择。"})


def _log_change(student, actor, source, previous, current, reason):
    HousingChangeLog.objects.create(
        student=student,
        actor=actor,
        source=source,
        from_building=previous.building if previous else None,
        to_building=current.building,
        from_building_name=previous.building.name if previous else "",
        to_building_name=current.building.name,
        from_room_number=previous.room_number if previous else "",
        to_room_number=current.room_number,
        reason=reason,
    )


def _reportable_dorm(building):
    return Building.objects.filter(pk=building.pk, building_type=DORM, is_active=True)


def _apply_change(housing, building, room_number, now, *, self_building_change):
    changes = StudentHousing.objects.filter(pk=housing.pk).filter(
        models.Exists(_reportable_dorm(building))
    )
    values = {"building": building, "room_number": room_number, "updated_at": now}
    if self_building_change:
        changes = changes.filter(
            models.Q(last_self_change_at__isnull=True)
            | models.Q(last_self_change_at__lte=now - HOUSING_CHANGE_INTERVAL)
        )
        values["last_self_change_at"] = now
    return changes.update(**values)


def _check_current_target(building):
    if not _reportable_dorm(building).exists():
        raise ValidationError(
            {"building": "该楼栋已改为教学楼或已停用，请重新选择。"}
        )


@transaction.atomic
def _save_housing(student, building, room_number, *, actor, source, reason=""):
    _check_target(building)
    # Serialize changes for the same student, including the initial assignment.
    # On SQLite the write lock and retry handle concurrent changes.
    User.objects.select_for_update().only("pk").get(pk=student.pk)
    now = timezone.now()
    previous = StudentHousing.objects.select_related("building").filter(student=student).first()
    same_building = previous is not None and previous.building_id == building.pk
    if room_number is None:
        room_number = previous.room_number if same_building else ""
    else:
        room_number = room_number.strip()
        StudentHousing._meta.get_field("room_number").run_validators(room_number)

    if previous is None:
        current = StudentHousing.objects.create(
            student=student, building=building, room_number=room_number,
        )
        _check_current_target(building)
    elif same_building and previous.room_number == room_number:
        return previous
    else:
        self_building_change = not same_building and source == HousingChangeLog.Source.SELF
        if self_building_change:
            next_allowed = next_allowed_change(previous)
            if next_allowed is not None and now < next_allowed:
                raise HousingChangeTooSoon(next_allowed)
        updated = _apply_change(
            previous, building, room_number, now, self_building_change=self_building_change,
        )
        if not updated:
            _check_current_target(building)
            fresh = StudentHousing.objects.get(pk=previous.pk)
            raise HousingChangeTooSoon(next_allowed_change(fresh) or now)
        current = StudentHousing.objects.get(pk=previous.pk)

    _log_change(student, actor, source, previous, current, reason)
    return current


def change_own_building(student, building, *, room_number=None):
    """首次填写和同楼修改宿舍号不计入换楼冷却。"""
    return _run_with_lock_retry(
        _save_housing, student, building, room_number,
        actor=student, source=HousingChangeLog.Source.SELF,
    )


def set_building_by_admin(student, building, actor, *, reason, room_number=None):
    """管理员修改需记录原因，且保留学生的自助变更时间。"""
    reason = reason.strip()
    if not reason:
        raise ValidationError({"reason": "请填写修改原因。"})
    return _run_with_lock_retry(
        _save_housing, student, building, room_number,
        actor=actor, source=HousingChangeLog.Source.ADMIN, reason=reason,
    )
