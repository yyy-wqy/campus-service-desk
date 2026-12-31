from copy import deepcopy

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from .contact_validation import add_contact_conflict_errors, validate_contact
from .forms import RegistrationForm
from .models import StudentRosterEntry, TeacherReview, User


class ProfileForm(forms.ModelForm):
    phone = deepcopy(RegistrationForm.base_fields["phone"])

    class Meta:
        model = User
        fields = ("real_name", "phone", "department", "organization_number")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.role == User.Role.STUDENT:
            for field in ("real_name", "department", "organization_number"):
                self.fields.pop(field, None)
            return
        self.fields["real_name"].required = True
        self.fields["department"].required = self.instance.role == User.Role.TEACHER
        if self.instance.role != User.Role.MAINTENANCE:
            self.fields.pop("organization_number")

    def clean_phone(self):
        return validate_contact("phone", self.cleaned_data["phone"], self.instance.pk)

    def save(self, commit=True):
        user = super().save(commit=False)
        if commit:
            # Do not overwrite concurrent review or credential changes with a
            # stale request.user instance loaded before the profile submission.
            user.save(update_fields=list(self.fields))
        return user


class StudentSchoolProfileForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ("profile_college", "profile_major", "profile_class_name", "profile_grade")


def school_profile_values(user, roster):
    values = {}
    for name in StudentSchoolProfileForm.Meta.fields:
        value = getattr(user, name)
        if value is None:
            fallback = user.department if name == "profile_college" else ""
            value = getattr(roster, name.removeprefix("profile_"), "") or fallback
        values[name] = value
    return values


class ReviewForm(forms.Form):
    result = forms.ChoiceField(label="审核结果", choices=[("approved", "通过"), ("rejected", "拒绝")])
    reason = forms.CharField(label="审核说明（拒绝必填）", required=False, widget=forms.Textarea)

    def clean(self):
        data = super().clean()
        if data.get("result") == "rejected" and not data.get("reason"):
            self.add_error("reason", "拒绝审核必须填写原因。")
        return data


@login_required
@require_http_methods(["GET", "POST"])
def profile(request):
    form = ProfileForm(request.POST if request.method == "POST" else None, instance=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                form.save()
        except IntegrityError:
            if not add_contact_conflict_errors(form, request.user.pk):
                raise
        else:
            messages.success(request, "个人资料已更新。")
            return redirect("accounts:profile")
    return render_profile(request, form)


@login_required
@require_http_methods(["GET", "POST"])
def student_school_profile(request):
    if request.user.role != User.Role.STUDENT:
        raise PermissionDenied

    roster = StudentRosterEntry.objects.filter(student_number=request.user.username).first()
    values = school_profile_values(request.user, roster)
    school_form = StudentSchoolProfileForm(
        request.POST if request.method == "POST" else None,
        instance=request.user, initial=values,
    )
    for name, field in school_form.fields.items():
        field.show_hidden_initial = not school_form.is_bound or school_form.add_initial_prefix(name) in school_form.data
    if request.method == "POST" and school_form.is_valid():
        user = school_form.save(commit=False)
        changed = [name for name in school_form.changed_data if name in request.POST]
        for name in changed:
            setattr(user, name, school_form.cleaned_data[name] or "")
        user.save(update_fields=changed)
        messages.success(request, "在校信息已更新。")
        return redirect(f"{reverse('accounts:profile')}#school-profile")

    return render_profile(request, ProfileForm(instance=request.user), school_form=school_form, roster=roster)


def render_profile(request, form, *, school_form=None, roster=None):
    if school_form is None and request.user.role == User.Role.STUDENT:
        roster = StudentRosterEntry.objects.filter(student_number=request.user.username).first()
    return render(request, "accounts/profile.html", {
        "form": form,
        "roster": roster,
        "school_values": school_profile_values(request.user, roster),
        "school_form": school_form,
    })


@login_required
@require_http_methods(["GET", "POST"])
def reviews(request, teacher_id=None):
    if request.user.role != User.Role.ADMIN:
        raise PermissionDenied
    teacher = get_object_or_404(User, pk=teacher_id, role=User.Role.TEACHER) if teacher_id else None
    form = ReviewForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and teacher and form.is_valid():
        with transaction.atomic():
            User.objects.filter(pk=teacher.pk).update(approval_status=teacher.approval_status)
            teacher.approval_status = form.cleaned_data["result"]
            teacher.approval_reason = form.cleaned_data["reason"]
            teacher.save(update_fields=["approval_status", "approval_reason"])
            TeacherReview.objects.create(teacher=teacher, reviewer=request.user, result=teacher.approval_status, reason=teacher.approval_reason)
        messages.success(request, "审核结果已保存。")
        return redirect("accounts:teacher_review", teacher_id=teacher.pk)
    return render(request, "accounts/reviews.html", {
        "teacher": teacher, "form": form,
        "teachers": User.objects.filter(role=User.Role.TEACHER).order_by("id"),
        "history": teacher.review_history.select_related("reviewer").order_by("-created_at", "-id") if teacher else [],
    })
