"""Roster-backed student email verification and account creation."""

from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db import transaction

from .database_retry import retry_sqlite_lock
from .email_verification import consume_registration_code, request_registration_code
from .models import StudentRosterEntry, User
from .contact_validation import normalize_email
from .roster_services import STUDENT_NUMBER_RE

STUDENT_REGISTRATION_GENERIC_ERROR = (
    "注册信息未通过核验，请核对学号、姓名、邮箱和验证码，或联系管理员人工复核。"
)


def _eligible_roster(student_number, name):
    number = (student_number or "").strip()
    name = (name or "").strip()
    if not STUDENT_NUMBER_RE.fullmatch(number) or not name:
        return None
    return StudentRosterEntry.objects.filter(
        student_number=number,
        name=name,
        active=True,
        review_required=False,
    ).first()


def request_student_code(*, student_number, name, email):
    """Return the #66 dispatch, or None when roster/account checks fail.

    The caller must not wrap this in a database transaction: #66 commits the
    code issuance before the optional mail send. No reserved address or roster
    state is returned to the caller for display.
    """
    roster = _eligible_roster(student_number, name)
    if roster is None:
        return None
    if User.objects.filter(username=roster.student_number).exists():
        return None
    target = roster.reserved_email or normalize_email(email)
    if not target:
        return None
    try:
        validate_email(target)
    except ValidationError:
        return None
    if StudentRosterEntry.objects.filter(reserved_email__iexact=target).exclude(
        student_number=roster.student_number,
    ).exists():
        return None
    if User.objects.filter(email__iexact=target).exists():
        return None
    return request_registration_code(
        student_number=roster.student_number, name=roster.name, email=target,
    )


@retry_sqlite_lock
@transaction.atomic
def create_student_account(*, student_number, name, email, phone, password, code):
    """Create one roster student inside the transaction that consumes the code.

    Returning an error (rather than raising) commits a wrong-code attempt.
    Any failure after the successful consumption rolls back both the user and
    the code consumption because the exception leaves this transaction.
    """
    number, name = (student_number or "").strip(), (name or "").strip()
    roster = StudentRosterEntry.objects.select_for_update().filter(
        student_number=number,
    ).first()
    if (
        roster is None or roster.name != name or not roster.active or roster.review_required
        or not STUDENT_NUMBER_RE.fullmatch(number)
    ):
        return None, "roster_unavailable"
    if User.objects.filter(username=number).exists():
        return None, "account_exists"

    target = roster.reserved_email or normalize_email(email)
    if not target:
        return None, "email_missing"
    try:
        validate_email(target)
    except ValidationError:
        return None, "email_invalid"
    if StudentRosterEntry.objects.filter(reserved_email__iexact=target).exclude(
        student_number=roster.student_number,
    ).exists():
        return None, "email_conflict"
    if User.objects.filter(email__iexact=target).exists():
        return None, "email_conflict"

    if not consume_registration_code(
        student_number=number, name=roster.name, email=target, code=code,
    ):
        return None, "code_invalid"

    user = User.objects.create_user(
        username=number,
        password=password,
        role=User.Role.STUDENT,
        approval_status=User.ApprovalStatus.APPROVED,
        real_name=roster.name,
        department=roster.college,
        phone=phone,
        email=target,
    )
    return user, None
