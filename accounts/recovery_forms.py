import logging

from django import forms
from django.contrib.auth.forms import PasswordResetForm, UsernameField
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import get_script_prefix, reverse, set_script_prefix
from django.views.decorators.debug import sensitive_variables

from notifications.contracts import DeliveryStatus
from notifications.mail_transport import SimulationStatus, send_message

from .models import User
from .contact_validation import validate_contact


def unscoped_password_reset_path(uidb64, token):
    """Password-reset links must open independently of the requesting tab."""
    previous = get_script_prefix()
    set_script_prefix("/")
    try:
        return reverse("accounts:password_reset_confirm", kwargs={"uidb64": uidb64, "token": token})
    finally:
        set_script_prefix(previous)


class AccountPasswordResetForm(PasswordResetForm):
    username = UsernameField(label="账号", max_length=150)
    field_order = ("username", "email")

    @sensitive_variables("context", "message")
    def send_mail(self, subject_template_name, email_template_name, context, from_email,
                  to_email, html_email_template_name=None):
        context = {
            **context,
            "reset_path": unscoped_password_reset_path(context["uid"], context["token"]),
        }
        subject = "".join(render_to_string(subject_template_name, context).splitlines())
        message = EmailMultiAlternatives(
            subject, render_to_string(email_template_name, context), from_email, [to_email],
        )
        if html_email_template_name:
            message.attach_alternative(render_to_string(html_email_template_name, context), "text/html")
        try:
            status = send_message(message)
        except Exception:
            # Keep the public response uniform even if a custom backend fails.
            status = DeliveryStatus.UNKNOWN
        if status not in {DeliveryStatus.ACCEPTED, SimulationStatus.SIMULATED}:
            logging.getLogger("operations").warning("password_reset_mail", extra={
                "event": f"password_reset_mail_{status.value}",
            })

    def get_users(self, email):
        # Keep Django's active-account, usable-password and email checks.
        return (
            user for user in super().get_users(email)
            if user.get_username() == self.cleaned_data["username"]
            and user.role in User.Role.values
        )


class RecoveryEmailForm(forms.Form):
    email = forms.EmailField(label="找回邮箱", max_length=254)
    current_password = forms.CharField(
        label="当前密码", strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_email(self):
        allow = self.user.username if self.user.role == User.Role.STUDENT else None
        return validate_contact(
            "email", self.cleaned_data["email"], self.user.pk,
            allow_reserved_for_username=allow,
        )

    def clean_current_password(self):
        password = self.cleaned_data["current_password"]
        if not self.user.check_password(password):
            raise ValidationError("当前密码错误，请重新输入。", code="incorrect_password")
        return password

    def save(self):
        self.user.email = self.cleaned_data["email"]
        self.user.save(update_fields=["email"])
        return self.user
