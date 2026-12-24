"""Send one private message and distinguish acceptance from delivery evidence."""

import smtplib
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMessage, get_connection
from django.core.validators import validate_email
from django.core.mail.backends.smtp import EmailBackend
from django.views.decorators.debug import sensitive_variables


class MailStatus(StrEnum):
    SIMULATED = "simulated"
    ACCEPTED = "accepted"
    DELIVERED = "delivered"
    RETRYABLE_FAILURE = "retryable_failure"
    PERMANENT_FAILURE = "permanent_failure"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class MailResult:
    status: MailStatus
    provider_reference: str | None = field(default=None, repr=False)
    retry_after: datetime | None = None


def _rejected(code):
    if 400 <= code < 500:
        return MailResult(MailStatus.RETRYABLE_FAILURE)
    if 500 <= code < 600:
        return MailResult(MailStatus.PERMANENT_FAILURE)
    return MailResult(MailStatus.UNKNOWN)


@sensitive_variables("message", "backend")
def _send_smtp(backend, message):
    try:
        try:
            backend.open()
        except smtplib.SMTPResponseException as error:
            return _rejected(error.smtp_code)
        except OSError:
            # The envelope and message have not been sent.
            return MailResult(MailStatus.RETRYABLE_FAILURE)

        try:
            count = backend.send_messages([message])
        except smtplib.SMTPRecipientsRefused as error:
            # There is exactly one recipient. The SMTP server refused it.
            code, _ = next(iter(error.recipients.values()), (0, b""))
            return _rejected(code)
        except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError, smtplib.SMTPHeloError) as error:
            return _rejected(error.smtp_code)
        except OSError:
            # The final response may be missing after the server accepted DATA.
            return MailResult(MailStatus.UNKNOWN)
        return MailResult(MailStatus.ACCEPTED if count == 1 else MailStatus.UNKNOWN)
    finally:
        try:
            backend.close()
        except OSError:
            # A failed QUIT cannot change the preceding DATA result.
            pass


@sensitive_variables("message", "backend")
def send_message(message, *, private=False):
    if len(message.to) != 1 or message.cc or message.bcc:
        raise ValueError("Exactly one recipient is required.")
    backend_path = settings.EMAIL_BACKEND
    if private and backend_path in {
        "django.core.mail.backends.console.EmailBackend",
        "django.core.mail.backends.filebased.EmailBackend",
    }:
        backend_path = "django.core.mail.backends.locmem.EmailBackend"
    try:
        backend = get_connection(backend=backend_path, fail_silently=False)
    except (ImproperlyConfigured, ImportError, ValueError):
        return MailResult(MailStatus.PERMANENT_FAILURE)
    if isinstance(backend, EmailBackend):
        return _send_smtp(backend, message)
    try:
        count = backend.send_messages([message])
    except OSError:
        return MailResult(MailStatus.UNKNOWN)
    if count != 1:
        return MailResult(MailStatus.UNKNOWN)
    if backend_path in {
        "django.core.mail.backends.console.EmailBackend",
        "django.core.mail.backends.locmem.EmailBackend",
        "django.core.mail.backends.filebased.EmailBackend",
    }:
        return MailResult(MailStatus.SIMULATED)
    # Other backends must provide an explicit adapter to report acceptance.
    return MailResult(MailStatus.UNKNOWN)


BUSINESS_SUBJECTS = {
    "review": "账号审核结果已更新",
    "assigned": "维修工单已分派",
    "result": "维修结果待确认",
    "confirmation_reminder": "维修确认超时提醒",
}


def send_business_mail(*, destination, template, portal_url):
    subject = BUSINESS_SUBJECTS[template]
    validate_email(destination)
    url = urlsplit(portal_url)
    if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
        raise ValueError("A configured portal URL is required.")
    return send_message(EmailMessage(
        f"校园智办 · {subject}",
        f"{subject}。请登录校园智办的通知中心查看。\n\n{portal_url}",
        to=[destination],
    ), private=True)


@dataclass(frozen=True)
class ProviderEvidence:
    account: str = field(repr=False)
    attempt_key: str = field(repr=False)
    result: MailResult


def reconcile_lookup(current, *, account, attempt_key, query):
    """Reconcile an authenticated query scoped to the original sending account.

    The provider client supplies query(account, attempt_key) and parses its
    records. A callback payload alone cannot stand in for this query.
    """
    if current.status not in {MailStatus.UNKNOWN, MailStatus.ACCEPTED} or query is None:
        return current
    if not account or not attempt_key:
        return current

    try:
        matches = [
            item.result for item in query(account, attempt_key) or ()
            if item.account == account and item.attempt_key == attempt_key
        ]
    except OSError:
        return current
    if len(matches) != 1:
        return current

    result = matches[0]
    reference = (result.provider_reference or "").strip()
    if not reference or reference != result.provider_reference:
        return current
    if current.provider_reference and current.provider_reference != reference:
        return current

    if result.status == MailStatus.RETRYABLE_FAILURE:
        return result if current.status == MailStatus.UNKNOWN else current
    if result.status in {MailStatus.ACCEPTED, MailStatus.DELIVERED, MailStatus.PERMANENT_FAILURE}:
        return result
    return current


def receipt_matches(current, receipt, *, account, attempt_key):
    """Correlate a receipt after the provider client has authenticated it."""
    return bool(
        account and attempt_key and current.provider_reference
        and current.provider_reference.strip()
        and receipt.account == account and receipt.attempt_key == attempt_key
        and receipt.result.provider_reference == current.provider_reference
    )
