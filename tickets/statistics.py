"""Creation-cohort counts from a single database statement."""
from collections import Counter
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django import forms
from django.db.models import Count

from .models import Ticket

BUSINESS_ZONE = ZoneInfo("Asia/Shanghai")


class StatisticsForm(forms.Form):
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


def ticket_statistics(*, start_date=None, end_date=None):
    tickets = Ticket.objects.all()
    if start_date:
        tickets = tickets.filter(created_at__gte=datetime.combine(start_date, time.min, BUSINESS_ZONE))
    if end_date:
        tickets = tickets.filter(created_at__lt=datetime.combine(end_date + timedelta(days=1), time.min, BUSINESS_ZONE))
    # Clear model ordering. All dimensions come from this one SELECT, so a
    # concurrent workflow change cannot make the displayed totals disagree.
    rows = list(tickets.order_by().values("status", "building_name_snapshot", "category_name_snapshot")
                .annotate(count=Count("pk")))
    statuses, buildings, categories = Counter(), Counter(), Counter()
    for row in rows:
        count = row["count"]
        statuses[row["status"]] += count
        buildings[row["building_name_snapshot"]] += count
        categories[row["category_name_snapshot"]] += count

    def groups(counts):
        return [{"name": name or "未记录名称", "count": count}
                for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]

    return {"total": sum(statuses.values()),
            "statuses": [{"code": code, "label": label, "count": statuses[code]}
                         for code, label in Ticket.Status.choices],
            "buildings": groups(buildings), "categories": groups(categories)}
