"""Send one private message and distinguish acceptance from delivery evidence."""

import smtplib
from dataclasses import dataclass, field

from .contracts import DeliveryResult, DeliveryStatus, VerifiedDeliveryLookup
from enum import StrEnum
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMessage, get_connection
from django.core.validators import validate_email
from django.core.mail.backends.smtp import EmailBackend
from django.views.decorators.debug import sensitive_variables


class SimulationStatus(StrEnum):
    SIMULATED = "simulated"


def _rejected(code):
    if 400 <= code < 500:
        return DeliveryStatus.RETRYABLE_FAILURE
    if 500 <= code < 600:
        return DeliveryStatus.PERMANENT_FAILURE
    return DeliveryStatus.UNKNOWN


@sensitive_variables("message", "backend")
def _send_smtp(backend, message):
    try:
        try:
            backend.open()
        except smtplib.SMTPResponseException as error:
            return _rejected(error.smtp_code)
        except OSError:
            # The envelope and message have not been sent.
            return DeliveryStatus.RETRYABLE_FAILURE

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
            return DeliveryStatus.UNKNOWN
        return DeliveryStatus.ACCEPTED if count == 1 else DeliveryStatus.UNKNOWN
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
        return DeliveryStatus.PERMANENT_FAILURE
    if isinstance(backend, EmailBackend):
        return _send_smtp(backend, message)
    try:
        count = backend.send_messages([message])
    except OSError:
        return DeliveryStatus.UNKNOWN
    if count != 1:
        return DeliveryStatus.UNKNOWN
    if backend_path in {
        "django.core.mail.backends.console.EmailBackend",
        "django.core.mail.backends.locmem.EmailBackend",
        "django.core.mail.backends.filebased.EmailBackend",
    }:
        return SimulationStatus.SIMULATED
    # Other backends must provide an explicit adapter to report acceptance.
    return DeliveryStatus.UNKNOWN


@dataclass(frozen=True)
class AccountEvidence:
    """One record returned by an authenticated provider-account query."""

    account: str = field(repr=False)
    result: DeliveryResult


class SmtpNotificationProvider:
    idempotent_retry_supported = False

    def __init__(self, *, account=None, query=None):
        self.account = account
        self.query = query

    def send(self, request):
        origin = urlsplit(settings.NOTIFICATION_PORTAL_ORIGIN)
        if (origin.scheme not in {"http", "https"} or not origin.hostname
                or origin.username or origin.password or origin.path not in {"", "/"}
                or origin.query or origin.fragment):
            raise ImproperlyConfigured("Configure a public site origin.")
        path = request.portal_url
        if (request.template != "generic_update" or not path.startswith("/")
                or path.startswith("//") or "\\" in path):
            raise ValueError("Invalid business notification request.")
        validate_email(request.destination)
        url = f"{origin.scheme}://{origin.netloc}{path}"
        message = EmailMessage(
            "校园智办 · 服务通知", f"你有一条新的服务通知，请登录查看。\n\n{url}",
            to=[request.destination],
        )
        if settings.EMAIL_BACKEND != "django.core.mail.backends.smtp.EmailBackend":
            raise ImproperlyConfigured("Configure the SMTP backend for business email.")
        return DeliveryResult(request.key, send_message(message, private=True))

    def lookup(self, delivery):
        # Standard SMTP has no query. A provider-specific client can supply
        # authenticated records scoped to the original account and logical key.
        if not self.account or self.query is None:
            return None
        try:
            matches = [
                record.result for record in self.query(self.account, delivery.key) or ()
                if record.account == self.account and record.result.key == delivery.key
            ]
        except OSError:
            return None
        if len(matches) != 1:
            return None
        result = matches[0]
        reference = result.provider_reference
        if not reference or reference.strip() != reference:
            return None
        return VerifiedDeliveryLookup(result)
