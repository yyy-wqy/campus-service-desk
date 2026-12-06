from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django import forms


BUSINESS_ZONE = ZoneInfo("Asia/Shanghai")


class CreationDateRangeForm(forms.Form):
    start_date = forms.DateField(label="开始日期", required=False, input_formats=["%Y-%m-%d"],
                                 widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    end_date = forms.DateField(label="结束日期", required=False, input_formats=["%Y-%m-%d"],
                               widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))

    def clean(self):
        data = super().clean()
        start, end = data.get("start_date"), data.get("end_date")
        if start and end and start > end:
            self.add_error("end_date", "结束日期不能早于开始日期。")
        if end and end.year == 9999 and end.month == 12 and end.day == 31:
            self.add_error("end_date", "结束日期须早于9999年12月31日。")
        return data


def filter_creation_dates(tickets, *, start_date=None, end_date=None):
    if start_date:
        tickets = tickets.filter(created_at__gte=datetime.combine(start_date, time.min, BUSINESS_ZONE))
    if end_date:
        tickets = tickets.filter(created_at__lt=datetime.combine(end_date + timedelta(days=1), time.min, BUSINESS_ZONE))
    return tickets
