"""Validation, Excel import/export, and audited actions for the student roster."""

import re
from io import BytesIO
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

from .contact_validation import normalize_email
from .models import RosterImportBatch, StudentRosterAudit, StudentRosterEntry, User

STUDENT_NUMBER_RE = re.compile(r"\A[0-9]{12}\Z")
ROSTER_FIELDS = (
    "student_number", "name", "college", "major", "class_name", "grade", "reserved_email",
)
ROSTER_HEADERS = ("学号", "姓名", "学院", "专业", "班级", "年级", "预留邮箱")
FIELD_LABELS = {
    "student_number": "学号",
    "name": "姓名",
    "college": "学院",
    "major": "专业",
    "class_name": "班级",
    "grade": "年级",
    "reserved_email": "预留邮箱",
}
TEXT_LIMITS = {
    "name": 50,
    "college": 100,
    "major": 100,
    "class_name": 100,
    "grade": 30,
    "reserved_email": 254,
}
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_ROWS = 5000


def _text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return str(value).strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def validate_roster_raw(raw):
    """Validate one roster row without database access.

    Excel numeric cells are rejected for the student number because they have
    already lost any leading zeroes. Other cells are converted to text.
    """
    errors = {}
    raw_number = raw.get("student_number")
    if not isinstance(raw_number, str):
        errors["student_number"] = "学号必须以文本格式填写（12 位数字，保留前导零）。"
        number = ""
    else:
        number = raw_number.strip()
        if not STUDENT_NUMBER_RE.fullmatch(number):
            errors["student_number"] = "学号须为 12 位半角数字（0–9），前导零按文本保留。"

    cleaned = {"student_number": number}
    for field in ("name", "college", "major", "class_name", "grade"):
        value = _text(raw.get(field))
        if field == "name" and not value:
            errors["name"] = "姓名必填。"
        elif len(value) > TEXT_LIMITS[field]:
            errors[field] = f"{FIELD_LABELS[field]}不能超过 {TEXT_LIMITS[field]} 个字符。"
        cleaned[field] = value

    email = normalize_email(_text(raw.get("reserved_email")))
    if len(email) > TEXT_LIMITS["reserved_email"]:
        errors["reserved_email"] = "预留邮箱过长。"
    elif email:
        try:
            validate_email(email)
        except ValidationError:
            errors["reserved_email"] = "预留邮箱格式无效。"
    cleaned["reserved_email"] = email
    return cleaned, errors


def duplicate_roster_errors(cleaned, *, exclude_pk=None):
    """Database conflicts for a single roster row (used by the manual form)."""
    errors = {}
    number, email = cleaned.get("student_number", ""), cleaned.get("reserved_email", "")
    if number:
        entries = StudentRosterEntry.objects.filter(student_number=number)
        if exclude_pk is not None:
            entries = entries.exclude(pk=exclude_pk)
        if entries.exists():
            errors["student_number"] = "该学号已存在于学院名单。"
    if email:
        entries = StudentRosterEntry.objects.filter(reserved_email__iexact=email)
        if exclude_pk is not None:
            entries = entries.exclude(pk=exclude_pk)
        if entries.exists():
            errors["reserved_email"] = "该预留邮箱已被其他名单条目使用。"
        users = User.objects.filter(email__iexact=email)
        if number:
            # Only an existing student account whose login name matches the
            # roster owner may share that owner's reserved email. A teacher
            # or other role with the same username is still a conflict.
            users = users.exclude(username=number, role=User.Role.STUDENT)
        if users.exists():
            errors["reserved_email"] = "该预留邮箱已被其他账号使用。"
    return errors


def describe_entry_changes(old_values, new_values):
    parts = []
    for field in ROSTER_FIELDS:
        old, new = old_values.get(field, ""), new_values.get(field, "")
        if old != new:
            parts.append(f"{FIELD_LABELS[field]}：{old or '空'} → {new or '空'}")
    if (
        "active" in old_values and "active" in new_values
        and old_values["active"] != new_values["active"]
    ):
        parts.append("启用：" + ("否 → 是" if new_values["active"] else "是 → 否"))
    return "；".join(parts) or "无字段变化"


def log_roster_action(*, entry, actor, action, detail="", batch=None):
    return StudentRosterAudit.objects.create(
        entry=entry,
        student_number=entry.student_number,
        actor=actor,
        action=action,
        detail=detail,
        batch=batch,
    )


def _entry_values(entry):
    return {field: getattr(entry, field) for field in ROSTER_FIELDS}


def save_manual_roster_entry(entry, cleaned, actor, *, creating, old_values=None):
    old_values = {} if creating else (old_values if old_values is not None else _entry_values(entry))
    for field in ROSTER_FIELDS:
        setattr(entry, field, cleaned[field])
    if "active" in cleaned:
        entry.active = cleaned["active"]
    with transaction.atomic():
        if creating:
            entry.save()
        else:
            # Do not write review_required/review_reason from a possibly stale
            # object. An incident or review started concurrently must survive.
            entry.save(update_fields=[*ROSTER_FIELDS, "active", "updated_at"])
        action = StudentRosterAudit.Action.CREATE if creating else StudentRosterAudit.Action.UPDATE
        new_values = _entry_values(entry)
        if "active" in old_values:
            new_values["active"] = entry.active
        detail = "新增学院名单。" if creating else describe_entry_changes(old_values, new_values)
        log_roster_action(entry=entry, actor=actor, action=action, detail=detail)
    return entry


def set_roster_active(entry, actor, *, active, reason=""):
    with transaction.atomic():
        entry.active = active
        entry.save(update_fields=["active", "updated_at"])
        action = StudentRosterAudit.Action.REACTIVATE if active else StudentRosterAudit.Action.DEACTIVATE
        detail = (reason or "").strip() or ("管理员恢复名单。" if active else "管理员停用名单。")
        log_roster_action(entry=entry, actor=actor, action=action, detail=detail)
    return entry


def linked_user(entry):
    return User.objects.filter(username=entry.student_number).first()


def registration_state(entry, user=None):
    if user is None:
        user = linked_user(entry)
    if user is None:
        return "unregistered", "未注册"
    if user.role == User.Role.STUDENT:
        if not user.is_active:
            return "registered_inactive", "已注册（账号已停用）"
        return "registered", "已注册"
    return "conflict", "学号被其他账号占用"


def report_roster_anomaly(entry, actor, *, reason, disable_account=False):
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("请填写异常或冒用情况说明。")
    with transaction.atomic():
        entry.review_required = True
        entry.review_reason = reason
        entry.save(update_fields=["review_required", "review_reason", "updated_at"])
        log_roster_action(
            entry=entry, actor=actor, action=StudentRosterAudit.Action.REVIEW_OPEN, detail=reason,
        )
        if disable_account:
            student = linked_user(entry)
            if student is not None and student.role == User.Role.STUDENT and student.is_active:
                User.objects.filter(pk=student.pk).update(is_active=False)
                log_roster_action(
                    entry=entry, actor=actor, action=StudentRosterAudit.Action.ACCOUNT_DISABLED,
                    detail=f"停用关联学生账号 {student.username}。",
                )
    return entry


def resolve_roster_anomaly(entry, actor, *, reason, enable_account=False):
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("请填写复核结论或处理说明。")
    with transaction.atomic():
        entry.review_required = False
        entry.review_reason = ""
        entry.save(update_fields=["review_required", "review_reason", "updated_at"])
        log_roster_action(
            entry=entry, actor=actor, action=StudentRosterAudit.Action.REVIEW_RESOLVE, detail=reason,
        )
        if enable_account:
            student = linked_user(entry)
            if student is not None and student.role == User.Role.STUDENT and not student.is_active:
                User.objects.filter(pk=student.pk).update(is_active=True)
                log_roster_action(
                    entry=entry, actor=actor, action=StudentRosterAudit.Action.ACCOUNT_ENABLED,
                    detail=f"恢复关联学生账号 {student.username}。",
                )
    return entry


def build_roster_template():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "名单"
    sheet.append(list(ROSTER_HEADERS))
    header_fill = PatternFill("solid", fgColor="DDEBF7")
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
    sheet.column_dimensions["A"].number_format = "@"
    widths = (18, 16, 22, 22, 16, 12, 30)
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[chr(64 + index)].width = width
    sheet.freeze_panes = "A2"

    notes = workbook.create_sheet("填写说明")
    lines = [
        "学院学生名单导入模板",
        "1. 请只在“名单”工作表第 2 行起填写数据，不要修改第一行表头。",
        "2. 学号必填，须为 12 位半角数字，并按文本格式填写以保留前导零。",
        "3. 姓名必填；学院、专业、班级、年级、预留邮箱选填。",
        "4. 预留邮箱是可信邮箱；填写后验证码只发送到该邮箱。",
        "5. 错误行会按行号反馈，不会覆盖已有有效名单；请修正后重新导入。",
        "6. 示例（仅说明，请勿直接导入）：000000000001，示例学生，示例学院，示例专业，示例班级，2026，example@example.invalid",
        "7. 仅导入已获授权的虚构或真实名单，真实名单不得提交到代码仓库。",
    ]
    for row_index, line in enumerate(lines, start=1):
        notes.cell(row=row_index, column=1, value=line)
    notes.column_dimensions["A"].width = 110

    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def _batch_error(actor, source_name, message):
    return RosterImportBatch.objects.create(
        actor=actor,
        source_name=source_name,
        error_count=1,
        errors=[{"row": 0, "message": message}],
    )


def import_roster_workbook(actor, uploaded_file):
    source_name = Path(getattr(uploaded_file, "name", "") or "").name[:200]
    if getattr(uploaded_file, "size", 0) > MAX_IMPORT_BYTES:
        return _batch_error(actor, source_name, "文件过大，请拆分后导入。")
    try:
        uploaded_file.seek(0)
        workbook = load_workbook(uploaded_file, read_only=True, data_only=True)
    except Exception:
        return _batch_error(actor, source_name, "无法读取 Excel 文件，请确认使用 .xlsx 模板。")
    try:
        sheet = workbook["名单"] if "名单" in workbook.sheetnames else workbook.active
        rows = sheet.iter_rows(values_only=True)
        header = next(rows, None)
        header_values = [str(value).strip() if value is not None else "" for value in (header or ())]
        if tuple(header_values[:len(ROSTER_HEADERS)]) != ROSTER_HEADERS:
            return _batch_error(actor, source_name, "表头不符合模板，请使用最新模板重新填写。")

        batch = RosterImportBatch.objects.create(actor=actor, source_name=source_name)
        existing_entries = {entry.student_number: entry for entry in StudentRosterEntry.objects.all()}
        email_owners = {
            entry.reserved_email.lower(): entry.student_number
            for entry in existing_entries.values() if entry.reserved_email
        }
        user_emails = {
            email.lower(): (username, role)
            for username, email, role in User.objects.exclude(email="").values_list(
                "username", "email", "role",
            )
        }
        seen_numbers, seen_emails = {}, {}
        errors = []
        total = created = updated = unchanged = error_count = 0
        for row_number, row in enumerate(rows, start=2):
            if row_number > MAX_IMPORT_ROWS + 1:
                errors.append({"row": row_number, "message": "数据行超过 5000 行，已停止导入。"})
                error_count += 1
                break
            values = list(row[:len(ROSTER_FIELDS)])
            values.extend([None] * (len(ROSTER_FIELDS) - len(values)))
            if all(_text(value) == "" for value in values):
                continue
            total += 1
            raw = dict(zip(ROSTER_FIELDS, values))
            cleaned, row_errors = validate_roster_raw(raw)
            number = cleaned["student_number"]
            email = cleaned["reserved_email"]
            if not row_errors and number and number in seen_numbers:
                row_errors["student_number"] = (
                    f"学号在本次导入中重复（第 {seen_numbers[number]} 行已出现）。"
                )
            if not row_errors and email and email in seen_emails:
                row_errors["reserved_email"] = (
                    f"预留邮箱在本次导入中重复（第 {seen_emails[email]} 行已出现）。"
                )
            if not row_errors and email:
                owner = email_owners.get(email)
                if owner is not None and owner != number:
                    row_errors["reserved_email"] = "该预留邮箱已被其他名单条目使用。"
                user_owner = user_emails.get(email)
                if user_owner is not None:
                    owner_username, owner_role = user_owner
                    if owner_username != number or owner_role != User.Role.STUDENT:
                        row_errors["reserved_email"] = "该预留邮箱已被其他账号使用。"
            if row_errors:
                error_count += 1
                errors.append({
                    "row": row_number,
                    "student_number": number or _text(raw.get("student_number"))[:20],
                    "message": "；".join(row_errors.values()),
                })
                continue

            # Only a fully accepted row reserves its number/email against later
            # rows. An earlier invalid row must not make a valid row a duplicate.
            seen_numbers[number] = row_number
            if email:
                seen_emails[email] = row_number
            existing = existing_entries.get(number)
            if existing is None:
                with transaction.atomic():
                    entry = StudentRosterEntry.objects.create(**cleaned)
                    log_roster_action(
                        entry=entry, actor=actor,
                        action=StudentRosterAudit.Action.IMPORT_CREATE,
                        detail="从 Excel 名单导入新增。", batch=batch,
                    )
                existing_entries[number] = entry
                if email:
                    email_owners[email] = number
                created += 1
            else:
                old_values = _entry_values(existing)
                changed = any(old_values[field] != cleaned[field] for field in ROSTER_FIELDS)
                if changed:
                    old_email = old_values["reserved_email"].lower()
                    with transaction.atomic():
                        for field in ROSTER_FIELDS:
                            setattr(existing, field, cleaned[field])
                        existing.save(update_fields=[*ROSTER_FIELDS, "updated_at"])
                        log_roster_action(
                            entry=existing, actor=actor,
                            action=StudentRosterAudit.Action.IMPORT_UPDATE,
                            detail=describe_entry_changes(old_values, _entry_values(existing)),
                            batch=batch,
                        )
                    if old_email and email_owners.get(old_email) == number:
                        email_owners.pop(old_email, None)
                    if email:
                        email_owners[email] = number
                    updated += 1
                else:
                    unchanged += 1

        if total == 0:
            errors.append({"row": 2, "message": "名单中没有数据行。"})
            error_count = 1
        batch.total_rows = total
        batch.created_count = created
        batch.updated_count = updated
        batch.unchanged_count = unchanged
        batch.error_count = error_count
        batch.errors = errors
        batch.save(update_fields=[
            "total_rows", "created_count", "updated_count", "unchanged_count",
            "error_count", "errors",
        ])
        return batch
    finally:
        workbook.close()
