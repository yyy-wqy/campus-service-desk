"""Reliable ordinary-business email delivery for the P2 notification contract.

Business transactions persist ``NotificationDelivery`` intents. This module
claims due intents in short transactions, calls a provider-neutral adapter
outside any business transaction, and records an auditable state. It never
renders chat text, private material, ticket descriptions, or credentials into
the provider request.
"""

import logging
import re
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.module_loading import import_string

from accounts.database_retry import retry_sqlite_lock
from accounts.models import User

from .access import target_url
from .contracts import (
    DeliveryKey,
    DeliveryRequest,
    DeliveryResult,
    DeliveryStatus,
    VerifiedDeliveryLookup,
)
from .models import (
    Notification,
    NotificationDelivery,
    NotificationDeliveryAttempt,
    NotificationPreference,
)
from .services import current_recipient

logger = logging.getLogger("operations")

_PROVIDER_STATUS_TO_MODEL = {
    DeliveryStatus.ACCEPTED: NotificationDelivery.Status.ACCEPTED,
    DeliveryStatus.DELIVERED: NotificationDelivery.Status.DELIVERED,
    DeliveryStatus.RETRYABLE_FAILURE: NotificationDelivery.Status.RETRYABLE_FAILURE,
    DeliveryStatus.PERMANENT_FAILURE: NotificationDelivery.Status.PERMANENT_FAILURE,
    DeliveryStatus.UNKNOWN: NotificationDelivery.Status.UNKNOWN,
}
_MODEL_STATUS_TO_PROVIDER = {value: key for key, value in _PROVIDER_STATUS_TO_MODEL.items()}
_SAFE_CODE = re.compile(r"[^a-z0-9_.-]+")


class NotificationEmailDisabled(RuntimeError):
    """The ordinary-business email channel is switched off."""


class DeliveryReceiptMismatch(ValueError):
    """A receipt is unknown or does not match the recorded delivery identity."""


def _now(value=None):
    value = value or timezone.now()
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    return value


def _setting_int(name, default):
    try:
        return int(getattr(settings, name, default))
    except (TypeError, ValueError):
        return default


def _email_enabled():
    return bool(getattr(settings, "NOTIFICATION_EMAIL_ENABLED", False))


def _expiry_seconds():
    return max(_setting_int("NOTIFICATION_EMAIL_EXPIRY_SECONDS", 24 * 60 * 60), 1)


def _max_retries():
    return max(_setting_int("NOTIFICATION_EMAIL_MAX_RETRIES", 3), 0)


def _retry_delays():
    raw = getattr(settings, "NOTIFICATION_EMAIL_RETRY_DELAYS_SECONDS", (60, 300, 1800))
    try:
        delays = tuple(max(int(value), 0) for value in raw)
    except (TypeError, ValueError):
        delays = (60, 300, 1800)
    return delays or (0,)


def _sending_timeout_seconds():
    return max(_setting_int("NOTIFICATION_EMAIL_SENDING_TIMEOUT_SECONDS", 300), 1)


def _batch_size():
    return max(_setting_int("NOTIFICATION_EMAIL_BATCH_SIZE", 200), 1)


def _failure_code(value, default):
    text = _SAFE_CODE.sub("_", str(value or "").strip().lower()).strip("_")
    return (text or default)[:64]


def _clean_reference(value):
    return str(value or "").strip()[:255]


def _expected_key(record):
    return DeliveryKey(
        event_id=record.event_id,
        recipient_id=record.recipient_id,
        channel=record.channel,
    )


def _current_result(record):
    try:
        status = _MODEL_STATUS_TO_PROVIDER[record.status]
    except KeyError as error:
        raise ValueError("Delivery is not in a provider-result state") from error
    return DeliveryResult(
        key=_expected_key(record),
        status=status,
        provider_reference=record.provider_reference or None,
        retry_after=record.next_retry_at,
        failure_code=record.failure_reason,
    )


def _correlation_result(record):
    try:
        status = _MODEL_STATUS_TO_PROVIDER.get(record.status, DeliveryStatus.UNKNOWN)
    except TypeError:
        status = DeliveryStatus.UNKNOWN
    return DeliveryResult(
        key=_expected_key(record),
        status=status,
        provider_reference=record.provider_reference or None,
        retry_after=record.next_retry_at,
        failure_code=record.failure_reason,
    )


def load_provider(path=None):
    """Build the #66 adapter from a dotted path; no provider is configured by default."""
    path = path or getattr(settings, "NOTIFICATION_EMAIL_PROVIDER", "")
    if not path:
        raise ImproperlyConfigured("未配置 NOTIFICATION_EMAIL_PROVIDER，不能发送业务邮件。")
    provider = import_string(path)()
    if not callable(getattr(provider, "send", None)):
        raise ImproperlyConfigured("业务邮件发送方必须提供 send(request) 方法。")
    return provider


def _is_due(record, now):
    if record.manual_review:
        return False
    if record.status == NotificationDelivery.Status.PENDING:
        return record.next_retry_at is None or record.next_retry_at <= now
    if record.status in {
        NotificationDelivery.Status.RETRYABLE_FAILURE,
        NotificationDelivery.Status.UNKNOWN,
    }:
        return record.next_retry_at is not None and record.next_retry_at <= now
    return False


def _due_filter(now):
    return (
        Q(status=NotificationDelivery.Status.PENDING, manual_review=False)
        & (Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now))
    ) | Q(
        status__in=[
            NotificationDelivery.Status.RETRYABLE_FAILURE,
            NotificationDelivery.Status.UNKNOWN,
        ],
        manual_review=False,
        next_retry_at__lte=now,
    )


def _conditional_update(record, **fields):
    if "updated_at" not in fields:
        fields["updated_at"] = timezone.now()
    return bool(NotificationDelivery.objects.filter(
        pk=record.pk,
        status=record.status,
        attempts=record.attempts,
        provider_reference=record.provider_reference,
        manual_review=record.manual_review,
    ).update(**fields))


def _fresh(pk):
    return NotificationDelivery.objects.select_related("event", "event__ticket").filter(pk=pk).first()


def _schedule_retry(record, now, retry_after):
    """Return ``(next_retry_at, reason)``; reason is set when no retry is allowed."""
    if record.attempts > _max_retries():
        return None, "retry_exhausted"
    delays = _retry_delays()
    delay = delays[min(max(record.attempts - 1, 0), len(delays) - 1)]
    candidate = now + timedelta(seconds=delay)
    if retry_after is not None:
        try:
            suggested = _now(retry_after)
        except (TypeError, ValueError, OverflowError):
            suggested = None
        if suggested is not None and suggested > candidate:
            candidate = suggested
    expiry = record.expires_at
    if expiry is not None and candidate >= expiry:
        return None, "expired"
    return candidate, ""


def _expired(record, now, *, rate_limited=False):
    # The 24-hour window starts with the first real provider attempt. A record
    # that has only waited behind a quota is still pending, not expired.
    if record.first_attempt_at is None:
        return False
    if record.status == NotificationDelivery.Status.UNKNOWN:
        fields = {
            "status": NotificationDelivery.Status.UNKNOWN,
            "failure_reason": "unknown_expired",
            "next_retry_at": None,
            "manual_review": True,
        }
    elif rate_limited or record.failure_reason == "rate_limited":
        fields = {
            "status": NotificationDelivery.Status.PERMANENT_FAILURE,
            "failure_reason": "rate_limit_expired",
            "next_retry_at": None,
            "manual_review": True,
        }
    elif record.status == NotificationDelivery.Status.RETRYABLE_FAILURE:
        fields = {
            "status": NotificationDelivery.Status.PERMANENT_FAILURE,
            "failure_reason": "retry_expired",
            "next_retry_at": None,
            "manual_review": True,
        }
    elif record.status == NotificationDelivery.Status.PENDING:
        fields = {
            "status": NotificationDelivery.Status.PERMANENT_FAILURE,
            "failure_reason": "expired",
            "next_retry_at": None,
            "manual_review": True,
        }
    else:
        return False
    return _conditional_update(record, updated_at=now, **fields)


def _suppressed(record, reason, now):
    return _conditional_update(
        record,
        status=NotificationDelivery.Status.SUPPRESSED,
        failure_reason=_failure_code(reason, "suppressed"),
        next_retry_at=None,
        manual_review=False,
        updated_at=now,
    )


def _deferred(record, until, now):
    # An untried record must not start the retry-expiry clock while it waits
    # behind a quota. The clock starts only when _claim records its first try.
    expires_at = record.expires_at if record.first_attempt_at is not None else None
    return _conditional_update(
        record,
        status=record.status,
        next_retry_at=until,
        expires_at=expires_at,
        failure_reason="rate_limited",
        updated_at=now,
    )


def _rate_limit_until(record, now):
    """Return the next time a recipient quota allows another actual attempt."""
    if record.channel != NotificationDelivery.Channel.EMAIL:
        return None
    windows = (
        ("NOTIFICATION_EMAIL_HOURLY_LIMIT", 5, timedelta(hours=1)),
        ("NOTIFICATION_EMAIL_DAILY_LIMIT", 20, timedelta(days=1)),
    )
    until = None
    for setting_name, default, window in windows:
        limit = _setting_int(setting_name, default)
        if limit <= 0:
            continue
        recent = NotificationDeliveryAttempt.objects.filter(
            delivery__recipient_id=record.recipient_id,
            delivery__channel=NotificationDelivery.Channel.EMAIL,
            attempted_at__gt=now - window,
            attempted_at__lte=now,
        )
        count = recent.count()
        if count < limit:
            continue
        excess = count - limit + 1
        timestamps = list(
            recent.order_by("attempted_at").values_list("attempted_at", flat=True)[:excess]
        )
        if timestamps:
            candidate = timestamps[-1] + window
            if until is None or candidate > until:
                until = candidate
    return until


def _eligibility(record):
    """Recheck the current binding, preference, account state, and object access."""
    if record.channel != NotificationDelivery.Channel.EMAIL:
        return "unsupported_channel"
    user = User.objects.filter(pk=record.recipient_id).first()
    if user is None or not user.is_active:
        return "account_inactive"
    try:
        current = current_recipient(user)
    except PermissionDenied:
        return "account_inactive"
    preference = NotificationPreference.objects.filter(user_id=current.pk).only(
        "business_email_enabled",
    ).first()
    if preference is not None and not preference.business_email_enabled:
        return "preference_disabled"
    if not (current.email or "").strip():
        return "email_missing"
    try:
        validate_email(current.email)
    except ValidationError:
        return "email_invalid"
    notification = Notification.objects.select_related("event", "event__ticket").filter(
        event_id=record.event_id,
        recipient_id=current.pk,
    ).first()
    if notification is None:
        return "notification_missing"
    try:
        target_url(current, notification)
    except PermissionDenied:
        return "permission_lost"
    return ""


def _claim(record, now):
    # A deferred, never-attempted intent starts its retry window on its first
    # real attempt; retries keep the original first-attempt deadline.
    expiry = record.expires_at if record.first_attempt_at else (
        now + timedelta(seconds=_expiry_seconds())
    )
    updated = NotificationDelivery.objects.filter(
        pk=record.pk,
        status=record.status,
        attempts=record.attempts,
        provider_reference=record.provider_reference,
        manual_review=record.manual_review,
    ).update(
        status=NotificationDelivery.Status.SENDING,
        attempts=record.attempts + 1,
        first_attempt_at=record.first_attempt_at or now,
        last_attempt_at=now,
        expires_at=expiry,
        next_retry_at=None,
        failure_reason="",
        updated_at=now,
    )
    if not updated:
        return None
    # Reserve the quota slot in the same transaction as the claim. Retries and
    # earlier attempts are therefore counted; a failed claim leaves no slot.
    NotificationDeliveryAttempt.objects.create(delivery_id=record.pk, attempted_at=now)
    return _fresh(record.pk)


@retry_sqlite_lock
@transaction.atomic
def _gate_and_claim(delivery_id, now):
    record = NotificationDelivery.objects.select_related("event", "event__ticket").filter(
        pk=delivery_id,
    ).first()
    if record is None:
        return "missing", None, None, None
    if not _is_due(record, now):
        return "not_due", None, None, None
    if (
        record.first_attempt_at is not None
        and record.expires_at is not None
        and now >= record.expires_at
    ):
        _expired(record, now, rate_limited=record.failure_reason == "rate_limited")
        return "expired", None, None, None
    if not _email_enabled():
        return "channel_disabled", None, None, None

    # Serialize quota checks for the same recipient on databases with row
    # locking. The transaction ends before any provider request runs.
    recipient = User.objects.select_for_update().filter(pk=record.recipient_id).first()
    reason = _eligibility(record)
    if reason:
        _suppressed(record, reason, now)
        return "suppressed", None, None, None

    until = _rate_limit_until(record, now)
    if until is not None:
        expiry = record.expires_at if record.first_attempt_at is not None else None
        if expiry is not None and until >= expiry:
            _expired(record, now, rate_limited=True)
            return "expired", None, None, None
        _deferred(record, until, now)
        return "deferred", None, None, None

    claimed = _claim(record, now)
    if claimed is None:
        return "skipped", None, None, None
    current = current_recipient(recipient or claimed.recipient)
    notification = Notification.objects.select_related("event", "event__ticket").filter(
        event_id=claimed.event_id,
        recipient_id=claimed.recipient_id,
    ).first()
    return "claimed", claimed, current, notification


@retry_sqlite_lock
def _store_while_sending(record, **fields):
    fields["updated_at"] = timezone.now()
    return bool(NotificationDelivery.objects.filter(
        pk=record.pk,
        status=NotificationDelivery.Status.SENDING,
        attempts=record.attempts,
    ).update(**fields))


def _safe_lookup(provider, delivery):
    lookup = getattr(provider, "lookup", None)
    if not callable(lookup):
        return None
    try:
        value = lookup(delivery)
    except Exception as exc:  # A lookup outage must not turn into a blind resend.
        logger.error("notification_delivery_lookup_failed", extra={
            "event": "notification_delivery_lookup_failed",
            "notification_event_id": delivery.key.event_id,
            "failure_code": type(exc).__name__[:64],
        })
        return None
    return value if isinstance(value, VerifiedDeliveryLookup) else None


@retry_sqlite_lock
def _finalize_unknown(record, provider, now, *, mismatch=False):
    """Unknown means unknown unless the adapter establishes idempotent replay."""
    if record is None or record.status != NotificationDelivery.Status.UNKNOWN:
        return record
    if record.manual_review:
        return record
    failure = _failure_code(record.failure_reason, "result_unknown")
    if not mismatch and getattr(provider, "idempotent_retry_supported", False) is True:
        next_at, reason = _schedule_retry(record, now, None)
        if next_at is not None:
            _conditional_update(
                record,
                status=NotificationDelivery.Status.UNKNOWN,
                next_retry_at=next_at,
                failure_reason=failure,
                manual_review=False,
                updated_at=now,
            )
            return _fresh(record.pk)
        failure = _failure_code(reason, failure)
    _conditional_update(
        record,
        status=NotificationDelivery.Status.UNKNOWN,
        next_retry_at=None,
        failure_reason=failure,
        manual_review=True,
        updated_at=now,
    )
    return _fresh(record.pk)


@retry_sqlite_lock
def _apply_verified_lookup(record, lookup, now):
    current = _current_result(record)
    resolved = current.reconcile_lookup(lookup)
    if resolved == current:
        return record
    if resolved.status is DeliveryStatus.RETRYABLE_FAILURE:
        next_at, reason = _schedule_retry(record, now, resolved.retry_after)
        if next_at is not None:
            fields = {
                "status": NotificationDelivery.Status.RETRYABLE_FAILURE,
                "provider_reference": _clean_reference(
                    resolved.provider_reference or record.provider_reference
                ),
                "next_retry_at": next_at,
                "failure_reason": _failure_code(resolved.failure_code, "temporary_rejected"),
                "manual_review": False,
                "updated_at": now,
            }
        elif reason == "expired":
            fields = {
                "status": NotificationDelivery.Status.PERMANENT_FAILURE,
                "next_retry_at": None,
                "failure_reason": "retry_expired",
                "manual_review": True,
                "updated_at": now,
            }
        else:
            fields = {
                "status": NotificationDelivery.Status.PERMANENT_FAILURE,
                "next_retry_at": None,
                "failure_reason": "retry_exhausted",
                "manual_review": False,
                "updated_at": now,
            }
    elif resolved.status in {
        DeliveryStatus.ACCEPTED,
        DeliveryStatus.DELIVERED,
        DeliveryStatus.PERMANENT_FAILURE,
    }:
        model_status = _PROVIDER_STATUS_TO_MODEL[resolved.status]
        fields = {
            "status": model_status,
            "provider_reference": _clean_reference(
                resolved.provider_reference or record.provider_reference
            ),
            "next_retry_at": None,
            "failure_reason": (
                "" if resolved.status in {DeliveryStatus.ACCEPTED, DeliveryStatus.DELIVERED}
                else _failure_code(resolved.failure_code, "provider_permanent_failure")
            ),
            "manual_review": False,
            "updated_at": now,
        }
    else:
        return record
    _conditional_update(record, **fields)
    return _fresh(record.pk)


def reconcile_delivery(delivery_id, provider, *, now=None):
    """Apply an authoritative provider-account lookup to one recorded delivery."""
    now = _now(now)
    record = NotificationDelivery.objects.select_related("event", "event__ticket").filter(
        pk=delivery_id,
    ).first()
    # Only unknown and accepted attempts can be improved by a lookup. Terminal
    # or retryable records are never queried into a downgrade.
    if record is None or record.status not in {
        NotificationDelivery.Status.UNKNOWN,
        NotificationDelivery.Status.ACCEPTED,
    }:
        return record
    current = _current_result(record)
    lookup = _safe_lookup(provider, current)
    if lookup is None or current.reconcile_lookup(lookup) == current:
        return record
    return _apply_verified_lookup(record, lookup, now)


def _store_send_result(record, result, provider, now, *, mismatch=False):
    key = _expected_key(record)
    reference = _clean_reference(result.provider_reference or record.provider_reference)
    if mismatch or result.key != key:
        _store_while_sending(
            record,
            status=NotificationDelivery.Status.UNKNOWN,
            provider_reference=reference,
            next_retry_at=None,
            failure_reason="delivery_key_mismatch",
            manual_review=True,
        )
        return "unknown"
    if result.status is DeliveryStatus.UNKNOWN:
        _store_while_sending(
            record,
            status=NotificationDelivery.Status.UNKNOWN,
            provider_reference=reference,
            next_retry_at=None,
            failure_reason=_failure_code(result.failure_code, "result_unknown"),
            manual_review=False,
        )
        settled = reconcile_delivery(record.pk, provider, now=now)
        settled = _finalize_unknown(settled, provider, now)
        return settled.status if settled is not None else "unknown"
    if result.status is DeliveryStatus.ACCEPTED:
        _store_while_sending(
            record,
            status=NotificationDelivery.Status.ACCEPTED,
            provider_reference=reference,
            next_retry_at=None,
            failure_reason="",
            manual_review=False,
        )
        if not reference:
            # Acceptance is not delivery. Only a verified lookup may supply a
            # missing provider reference or confirm delivery.
            reconcile_delivery(record.pk, provider, now=now)
        return _status_of(record.pk)
    if result.status is DeliveryStatus.DELIVERED:
        _store_while_sending(
            record,
            status=NotificationDelivery.Status.DELIVERED,
            provider_reference=reference,
            next_retry_at=None,
            failure_reason="",
            manual_review=False,
        )
        return _status_of(record.pk)
    if result.status is DeliveryStatus.PERMANENT_FAILURE:
        _store_while_sending(
            record,
            status=NotificationDelivery.Status.PERMANENT_FAILURE,
            provider_reference=reference,
            next_retry_at=None,
            failure_reason=_failure_code(result.failure_code, "provider_permanent_failure"),
            manual_review=False,
        )
        return _status_of(record.pk)
    if result.status is DeliveryStatus.RETRYABLE_FAILURE:
        next_at, reason = _schedule_retry(record, now, result.retry_after)
        if next_at is not None:
            _store_while_sending(
                record,
                status=NotificationDelivery.Status.RETRYABLE_FAILURE,
                provider_reference=reference,
                next_retry_at=next_at,
                failure_reason=_failure_code(result.failure_code, "provider_temporary_failure"),
                manual_review=False,
            )
        elif reason == "expired":
            _store_while_sending(
                record,
                status=NotificationDelivery.Status.PERMANENT_FAILURE,
                provider_reference=reference,
                next_retry_at=None,
                failure_reason="retry_expired",
                manual_review=True,
            )
        else:
            _store_while_sending(
                record,
                status=NotificationDelivery.Status.PERMANENT_FAILURE,
                provider_reference=reference,
                next_retry_at=None,
                failure_reason="retry_exhausted",
                manual_review=False,
            )
        return _status_of(record.pk)
    _store_while_sending(
        record,
        status=NotificationDelivery.Status.UNKNOWN,
        provider_reference=reference,
        next_retry_at=None,
        failure_reason="invalid_provider_result",
        manual_review=True,
    )
    return "unknown"


def _status_of(pk):
    status = NotificationDelivery.objects.filter(pk=pk).values_list("status", flat=True).first()
    return status or "missing"


def process_delivery(delivery_id, provider, *, now=None):
    """Claim and send one due delivery. Provider I/O happens outside transactions."""
    now = _now(now)
    gate, claimed, current, notification = _gate_and_claim(delivery_id, now)
    if gate != "claimed" or claimed is None or current is None or notification is None:
        return gate

    request = DeliveryRequest(
        key=_expected_key(claimed),
        destination=current.email.strip(),
        template="generic_update",
        portal_url=reverse("notifications:detail", args=[notification.pk]),
    )
    try:
        result = provider.send(request)
    except Exception as exc:
        logger.error("notification_delivery_provider_failed", extra={
            "event": "notification_delivery_provider_failed",
            "notification_delivery_event_id": claimed.event_id,
            "failure_code": type(exc).__name__[:64],
        })
        result = DeliveryResult(
            request.key,
            DeliveryStatus.UNKNOWN,
            failure_code="provider_exception",
        )
    if not isinstance(result, DeliveryResult):
        result = DeliveryResult(
            request.key,
            DeliveryStatus.UNKNOWN,
            failure_code="invalid_provider_result",
        )
    return _store_send_result(claimed, result, provider, now)


def _recover_stale_sending(provider, now):
    cutoff = now - timedelta(seconds=_sending_timeout_seconds())
    ids = list(NotificationDelivery.objects.filter(
        status=NotificationDelivery.Status.SENDING,
        channel=NotificationDelivery.Channel.EMAIL,
    ).filter(
        Q(last_attempt_at__lt=cutoff) | Q(last_attempt_at__isnull=True)
    ).order_by("pk").values_list("pk", flat=True))
    recovered = 0
    for delivery_id in ids:
        record = _mark_stale_unknown(delivery_id, now)
        if record is None:
            continue
        settle = reconcile_delivery(record.pk, provider, now=now)
        _finalize_unknown(settle, provider, now)
        recovered += 1
    return recovered


@retry_sqlite_lock
@transaction.atomic
def _mark_stale_unknown(delivery_id, now):
    record = NotificationDelivery.objects.filter(pk=delivery_id).first()
    if record is None or record.status != NotificationDelivery.Status.SENDING:
        return None
    updated = NotificationDelivery.objects.filter(
        pk=delivery_id,
        status=NotificationDelivery.Status.SENDING,
        attempts=record.attempts,
    ).update(
        status=NotificationDelivery.Status.UNKNOWN,
        failure_reason="result_unknown",
        next_retry_at=None,
        manual_review=False,
        updated_at=now,
    )
    return _fresh(delivery_id) if updated else None


def dispatch_due_deliveries(provider=None, *, now=None, limit=None, recover_stale=True):
    """Scan due intents, recover stale claims, and return a content-free summary."""
    if not _email_enabled():
        raise NotificationEmailDisabled("普通业务邮件通道未启用，未处理任何投递。")
    now = _now(now)
    if provider is None:
        provider = load_provider()
    summary = {"processed": 0, "recovered": 0, "outcomes": {}}
    if recover_stale:
        summary["recovered"] = _recover_stale_sending(provider, now)
    if limit is None:
        limit = _batch_size()
    # Fair FIFO ordering by creation time. Ordering by a nullable retry time
    # would put every new intent ahead of older quota-deferred intents whenever
    # SQLite sorts NULL first, starving them indefinitely.
    ids = list(
        NotificationDelivery.objects.filter(
            channel=NotificationDelivery.Channel.EMAIL,
        ).filter(_due_filter(now)).order_by("created_at", "pk").values_list("pk", flat=True)[:max(limit, 0)]
    )
    for delivery_id in ids:
        outcome = process_delivery(delivery_id, provider, now=now)
        summary["processed"] += 1
        summary["outcomes"][outcome] = summary["outcomes"].get(outcome, 0) + 1
    return summary


@retry_sqlite_lock
def apply_delivery_receipt(receipt, *, now=None):
    """Apply an authenticated provider receipt; mismatches never touch any row.

    Receipts may advance an attempt to accepted, delivered, or permanent
    failure. They never turn accepted/delivered records into retryable or
    unknown states; such a change requires a verified lookup.
    """
    now = _now(now)
    if not isinstance(receipt, DeliveryResult):
        raise DeliveryReceiptMismatch("投递回执格式无效。")
    if receipt.status not in {
        DeliveryStatus.ACCEPTED,
        DeliveryStatus.DELIVERED,
        DeliveryStatus.PERMANENT_FAILURE,
    }:
        raise DeliveryReceiptMismatch("投递回执状态无效。")
    with transaction.atomic():
        record = NotificationDelivery.objects.select_for_update().filter(
            event_id=receipt.key.event_id,
            recipient_id=receipt.key.recipient_id,
            channel=receipt.key.channel,
        ).first()
        if record is None:
            raise DeliveryReceiptMismatch("投递回执没有对应的记录。")
        current = _correlation_result(record)
        if not current.matches_receipt(receipt):
            raise DeliveryReceiptMismatch("投递回执与记录的标识或服务商引用不一致。")
        if record.status in {
            NotificationDelivery.Status.DELIVERED,
            NotificationDelivery.Status.PERMANENT_FAILURE,
            NotificationDelivery.Status.SUPPRESSED,
        }:
            return record
        if receipt.status is DeliveryStatus.ACCEPTED:
            if record.status not in {
                NotificationDelivery.Status.UNKNOWN,
                NotificationDelivery.Status.ACCEPTED,
            }:
                return record
            if record.status == NotificationDelivery.Status.ACCEPTED:
                return record
            fields = {
                "status": NotificationDelivery.Status.ACCEPTED,
                "provider_reference": _clean_reference(receipt.provider_reference),
                "next_retry_at": None,
                "failure_reason": "",
                "manual_review": False,
            }
        elif receipt.status is DeliveryStatus.DELIVERED:
            if record.status not in {
                NotificationDelivery.Status.ACCEPTED,
                NotificationDelivery.Status.UNKNOWN,
                NotificationDelivery.Status.RETRYABLE_FAILURE,
                NotificationDelivery.Status.SENDING,
            }:
                return record
            fields = {
                "status": NotificationDelivery.Status.DELIVERED,
                "provider_reference": _clean_reference(receipt.provider_reference),
                "next_retry_at": None,
                "failure_reason": "",
                "manual_review": False,
            }
        else:
            if record.status not in {
                NotificationDelivery.Status.ACCEPTED,
                NotificationDelivery.Status.UNKNOWN,
                NotificationDelivery.Status.SENDING,
            }:
                return record
            fields = {
                "status": NotificationDelivery.Status.PERMANENT_FAILURE,
                "provider_reference": _clean_reference(receipt.provider_reference),
                "next_retry_at": None,
                "failure_reason": _failure_code(receipt.failure_code, "provider_permanent_failure"),
                "manual_review": False,
            }
        fields["updated_at"] = now
        _conditional_update(record, **fields)
        return _fresh(record.pk)
