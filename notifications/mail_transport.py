"""Send one private message and distinguish acceptance from delivery evidence."""

import smtplib

from .contracts import DeliveryStatus
from enum import StrEnum

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import get_connection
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
