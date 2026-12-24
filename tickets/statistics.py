"""Creation-cohort counts from a single database statement."""
from collections import Counter
from django.db.models import Count

from .models import Ticket
from .query_dates import CreationDateRangeForm, filter_creation_dates
from .query_forms import DepartmentFilterField, filter_ticket_department


class StatisticsForm(CreationDateRangeForm):
    department = DepartmentFilterField()


def ticket_statistics(*, start_date=None, end_date=None, department=None):
    tickets = filter_creation_dates(
        Ticket.objects.all(), start_date=start_date, end_date=end_date,
    )
    tickets = filter_ticket_department(tickets, department)
    # Clear model ordering. All dimensions come from this one SELECT, so a
    # concurrent workflow change cannot make the displayed totals disagree.
    rows = list(tickets.order_by().values(
        "status", "building_name_snapshot", "category_name_snapshot",
        "department_id", "department_name_snapshot",
    ).annotate(count=Count("pk")))
    statuses, buildings, categories, departments = Counter(), Counter(), Counter(), Counter()
    for row in rows:
        count = row["count"]
        statuses[row["status"]] += count
        buildings[row["building_name_snapshot"]] += count
        categories[row["category_name_snapshot"]] += count
        departments[(row["department_id"], row["department_name_snapshot"] or "未确定部门")] += count

    def groups(counts):
        return [{"name": name or "未记录名称", "count": count}
                for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]

    return {"total": sum(statuses.values()),
            "statuses": [{"code": code, "label": label, "count": statuses[code]}
                         for code, label in Ticket.Status.choices],
            "buildings": groups(buildings), "categories": groups(categories),
            "departments": [
                {"id": key[0], "name": key[1], "count": count}
                for key, count in sorted(departments.items(), key=lambda item: (-item[1], item[0][1], item[0][0] or 0))
            ]}
