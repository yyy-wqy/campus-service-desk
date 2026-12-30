from datetime import datetime

from django import forms
from django.utils import timezone


def _visit_time_choices():
    return [
        (f"{minute // 60:02d}:{minute % 60:02d}", f"{minute // 60:02d}:{minute % 60:02d}")
        for minute in range(8 * 60, 21 * 60 + 1, 30)
    ]


class VisitRescheduleForm(forms.Form):
    visit_date = forms.DateField(
        label="新的上门日期",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    visit_time = forms.ChoiceField(
        label="新的上门时间",
        choices=_visit_time_choices(),
        error_messages={"invalid_choice": "请选择 08:00 至 21:00 之间的整点或半点。"},
    )
    reason = forms.CharField(
        label="改约原因",
        max_length=1000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)

    def __init__(self, *args, ticket, **kwargs):
        super().__init__(*args, **kwargs)
        self.ticket = ticket
        self.fields["visit_date"].widget.attrs["min"] = timezone.localdate().isoformat()
        self.initial.setdefault("version", ticket.repair_version)
        try:
            current = datetime.strptime(ticket.scheduled_visit_time, "%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            return
        self.initial.setdefault("visit_date", current.date().isoformat())
        self.initial.setdefault("visit_time", current.strftime("%H:%M"))

    def clean(self):
        cleaned = super().clean()
        day, slot = cleaned.get("visit_date"), cleaned.get("visit_time")
        if not day or not slot:
            return cleaned
        now = timezone.localtime()
        if day < now.date():
            self.add_error("visit_date", "请选择今天或以后的日期。")
        elif day == now.date() and slot <= now.strftime("%H:%M"):
            self.add_error("visit_time", "请选择晚于当前时间的时刻。")
        else:
            scheduled = f"{day.isoformat()} {slot}"
            if scheduled == self.ticket.scheduled_visit_time:
                self.add_error("visit_time", "新的预约时段与当前预约时段相同。")
            else:
                cleaned["scheduled_visit_time"] = scheduled
        return cleaned
