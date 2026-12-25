"""Registration code service for use after the student roster is checked."""

import json
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.core.mail import EmailMessage
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.debug import sensitive_variables

from notifications.contracts import DeliveryStatus
from notifications.mail_transport import SimulationStatus, send_message
from .contact_validation import normalize_email
from .database_retry import retry_sqlite_lock
from .models import RegistrationEmailCode

LIFETIME = timedelta(minutes=5)
COOLDOWN = timedelta(seconds=60)
MAX_FAILURES = 5


@dataclass(frozen=True)
class CodeDispatch:
    status: DeliveryStatus | SimulationStatus | None
    resend_at: datetime


@sensitive_variables("parts")
def _mac(label, *parts):
    return salted_hmac(
        "accounts.registration_email." + label,
        json.dumps(parts, ensure_ascii=False, separators=(",", ":")),
        algorithm="sha256",
    ).hexdigest()


def _binding(student_number, name, email):
    student_number, name, email = student_number.strip(), name.strip(), normalize_email(email)
    if not student_number or not name:
        raise ValueError("A verified registration identity is required.")
    validate_email(email)
    return _mac("identity", student_number), _mac("binding", student_number, name, email), email


def _locked_record(identity):
    # The initial write serializes both first issuance and subsequent writes
    # on SQLite, where select_for_update() does not acquire a row lock.
    records = RegistrationEmailCode.objects.filter(pk=identity)
    records.update(failures=F("failures"))
    return records.first()


@sensitive_variables("code")
@retry_sqlite_lock
@transaction.atomic(durable=True)
def _issue(identity, binding):
    record = _locked_record(identity)
    now = timezone.now()
    if record and now < record.sent_at + COOLDOWN:
        return None, None, record.sent_at + COOLDOWN

    code = f"{secrets.randbelow(1_000_000):06d}"
    digest = _mac("code", identity, code)
    while record and constant_time_compare(digest, record.digest):
        code = f"{secrets.randbelow(1_000_000):06d}"
        digest = _mac("code", identity, code)

    generation = uuid.uuid4()
    RegistrationEmailCode.objects.update_or_create(
        pk=identity,
        defaults={
            "binding": binding, "digest": digest, "sent_at": now,
            "expires_at": now + LIFETIME, "generation": generation,
            "failures": 0, "usable": True,
        },
    )
    return code, generation, now + COOLDOWN


@sensitive_variables("code", "message")
def request_registration_code(*, student_number, name, email):
    """Send immediately after committing issuance. Pass roster-approved data."""
    identity, binding, email = _binding(student_number, name, email)
    code, generation, resend_at = _issue(identity, binding)
    if generation is None:
        return CodeDispatch(None, resend_at)

    message = EmailMessage(
        "校园智办 · 注册邮箱验证码",
        f"你的注册验证码为 {code}，5 分钟内有效。请勿转发。",
        to=[email],
    )
    result = send_message(message, private=True)
    if result in {DeliveryStatus.PERMANENT_FAILURE, DeliveryStatus.RETRYABLE_FAILURE}:
        RegistrationEmailCode.objects.filter(pk=identity, generation=generation).update(usable=False)
    return CodeDispatch(result, resend_at)


@sensitive_variables("code")
@transaction.atomic
def consume_registration_code(*, student_number, name, email, code):
    """Use inside the account creation transaction. Commit failed attempts too."""
    identity, binding, _ = _binding(student_number, name, email)
    record = _locked_record(identity)
    if (
        not record or not record.usable or record.expires_at <= timezone.now()
        or not constant_time_compare(record.binding, binding)
    ):
        return False
    if (
        isinstance(code, str)
        and re.fullmatch(r"[0-9]{6}", code)
        and constant_time_compare(record.digest, _mac("code", identity, code))
    ):
        record.usable = False
        record.save(update_fields=["usable"])
        return True

    record.failures += 1
    record.usable = record.failures < MAX_FAILURES
    record.save(update_fields=["failures", "usable"])
    return False
