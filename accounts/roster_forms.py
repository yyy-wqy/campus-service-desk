from django import forms
from django.core.exceptions import ValidationError

from .contact_validation import normalize_email
from .models import StudentRosterEntry, User
from .roster_services import duplicate_roster_errors, validate_roster_raw


class StudentRosterEntryForm(forms.ModelForm):
    version = forms.CharField(
        required=False, widget=forms.HiddenInput, label="版本",
    )
    student_number = forms.RegexField(
        label="学号", regex=r"\A[0-9]{12}\Z", strip=True,
        error_messages=dict.fromkeys(
            ("required", "invalid", "min_length", "max_length"),
            "学号须为 12 位半角数字（0–9），前导零按文本保留。",
        ),
        widget=forms.TextInput(attrs={
            "inputmode": "numeric", "autocomplete": "off",
            "placeholder": "请输入 12 位学号",
        }),
    )
    reserved_email = forms.EmailField(
        label="预留邮箱（选填）", required=False, max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "off"}),
    )

    class Meta:
        model = StudentRosterEntry
        fields = (
            "student_number", "name", "college", "major", "class_name",
            "grade", "reserved_email", "active",
        )
        widgets = {
            "name": forms.TextInput(attrs={"autocomplete": "off"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_student_number = self.instance.student_number if self.instance.pk else None
        self.fields["active"].help_text = "停用或待复核的名单不能获取验证码和注册学生账号。"
        if self.instance.pk:
            self.fields["version"].required = True
            if not self.is_bound:
                # The edit page carries the version it was rendered from.
                # A POST from an old page fails the transaction-time check.
                self.initial["version"] = self.instance.updated_at.isoformat()

    def clean_student_number(self):
        number = self.cleaned_data["student_number"]
        if self.instance.pk and number != self.original_student_number:
            if User.objects.filter(
                username=self.original_student_number, role=User.Role.STUDENT,
            ).exists():
                raise ValidationError("已关联学生账号的名单不能更改学号，以免账号失联；请先处理关联账号。")
            if User.objects.filter(username=number).exists():
                raise ValidationError("该学号已被其他账号使用，请先核实。")
        return number

    def clean_reserved_email(self):
        return normalize_email(self.cleaned_data.get("reserved_email") or "")

    def clean(self):
        data = super().clean()
        if not data.get("student_number") or data.get("name") is None:
            return data
        cleaned, raw_errors = validate_roster_raw({
            "student_number": data.get("student_number", ""),
            "name": data.get("name", ""),
            "college": data.get("college", ""),
            "major": data.get("major", ""),
            "class_name": data.get("class_name", ""),
            "grade": data.get("grade", ""),
            "reserved_email": data.get("reserved_email", ""),
        })
        for field, message in raw_errors.items():
            self.add_error(field, message)
        if not raw_errors:
            for field, message in duplicate_roster_errors(
                cleaned, exclude_pk=self.instance.pk,
            ).items():
                self.add_error(field, message)
            data.update(cleaned)
        return data
