"""Shared synthetic roster helpers for registration tests."""

import re

from django.core import mail
from django.urls import reverse

from .models import StudentRosterEntry


def add_roster_entry(student_number="202610150001", name="测试用户", **overrides):
    fields = {
        "college": "测试学院",
        "major": "测试专业",
        "class_name": "测试班级",
        "grade": "2026",
        "reserved_email": "",
    }
    fields.update(overrides)
    return StudentRosterEntry.objects.create(student_number=student_number, name=name, **fields)


def request_student_code(client, *, student_number, name, email=""):
    mail.outbox.clear()
    client.post(reverse("accounts:register"), {
        "action": "send_code",
        "role": "student",
        "username": student_number,
        "real_name": name,
        "email": email,
    })
    if not mail.outbox:
        return None
    return re.search(r"[0-9]{6}", mail.outbox[-1].body)[0]


def student_payload(student_number, name, phone, password, code, email="", **extra):
    return {
        "role": "student",
        "username": student_number,
        "real_name": name,
        "phone": phone,
        "email": email,
        "verification_code": code,
        "password1": password,
        "password2": password,
        **extra,
    }
