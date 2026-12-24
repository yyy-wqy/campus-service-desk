from django import forms

from .models import NotificationPreference


class NotificationPreferenceForm(forms.ModelForm):
    business_email_enabled = forms.BooleanField(
        label="接收普通业务邮件",
        required=False,
        help_text="关闭后仍会收到站内通知；注册验证和密码找回邮件不受此设置影响。",
    )

    class Meta:
        model = NotificationPreference
        fields = ("business_email_enabled",)
