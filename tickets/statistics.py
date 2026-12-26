from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.db.models import OuterRef, Subquery

from .models import RepairResult, Ticket, TicketHistory
from .query_dates import BUSINESS_ZONE, CreationDateRangeForm, filter_creation_dates
from .query_forms import DepartmentFilterField, filter_ticket_department


class StatisticsForm(CreationDateRangeForm):
    department = DepartmentFilterField()


EXPORT_MAX_NATURAL_DAYS = 31


def export_range_error(start_date, end_date):
    if not start_date or not end_date:
        return "缺少开始日期或结束日期，导出需同时选择起止日期。"
    if (end_date - start_date).days >= EXPORT_MAX_NATURAL_DAYS:
        return f"所选范围超过 {EXPORT_MAX_NATURAL_DAYS} 个自然日，无法导出，请缩小范围后重新查询。"
    return None


@dataclass
class Metrics:
    statuses: Counter = field(default_factory=Counter)
    pending: int = 0
    seconds: float = 0
    durations: int = 0
    stars: int = 0
    ratings: int = 0

    def add(self, row):
        status = row["status"]
        self.statuses[status] += 1
        self.pending += row["cancellation_pending"]
        if status == Ticket.Status.COMPLETED:
            if row["first_start"] and row["last_result"]:
                self.seconds += (row["last_result"] - row["first_start"]).total_seconds()
                self.durations += 1
            if row["rating__stars"] is not None:
                self.stars += row["rating__stars"]
                self.ratings += 1

    def summary(self):
        total = self.statuses.total()
        completed = self.statuses[Ticket.Status.COMPLETED]
        valid = total - self.statuses[Ticket.Status.CANCELLED] - self.statuses[Ticket.Status.REJECTED]
        return {
            "total": total, "pending": self.pending, "valid": valid,
            "completion": f"{completed / valid:.2%}" if valid else "暂无数据",
            "hours": f"{self.seconds / completed / 3600:.2f}" if completed and self.durations == completed else "暂无数据",
            "duration_missing": completed - self.durations,
            "satisfaction_score": f"{self.stars / self.ratings:.1f}" if self.ratings else "",
            "satisfaction": f"{self.stars / self.ratings:.1f} / 5，来自 {self.ratings} 条评价" if self.ratings else "暂无评价",
            "ratings": self.ratings,
        }


def ticket_statistics(*, start_date=None, end_date=None, department=None, export=False):
    tickets = filter_creation_dates(Ticket.objects.all(), start_date=start_date, end_date=end_date)
    starts = TicketHistory.objects.filter(ticket_id=OuterRef("pk"), metadata__action="start").order_by("created_at")
    results = RepairResult.objects.filter(ticket_id=OuterRef("pk")).order_by("-created_at")
    # Export queries never fetch personal names or login identifiers.
    display_fields = () if export else ("current_assignee__real_name", "current_assignee__username")
    rows = filter_ticket_department(tickets, department).order_by().annotate(
        first_start=Subquery(starts.values("created_at")[:1]),
        last_result=Subquery(results.values("created_at")[:1]),
    ).values("status", "created_at", "cancellation_pending", "building_name_snapshot",
             "category_name_snapshot", "department_id", "department_name_snapshot",
             "current_assignee_id", *display_fields,
             "first_start", "last_result", "rating__stars")
    overall = Metrics()
    buildings, categories, departments, workers = Counter(), Counter(), Counter(), Counter()
    grouped = defaultdict(Metrics)
    for row in rows.iterator():
        overall.add(row)
        building, category = row["building_name_snapshot"], row["category_name_snapshot"]
        buildings[building] += 1
        categories[category] += 1
        departments[(row["department_id"], row["department_name_snapshot"] or "未确定部门")] += 1
        worker = row["current_assignee_id"]
        if not worker:
            workers["未分派"] += 1
        elif export:
            workers[f"维修员 #{worker}"] += 1
        else:
            worker_name = row["current_assignee__real_name"] or row["current_assignee__username"]
            workers[f"{worker_name}（#{worker}）" if worker_name else f"维修员 #{worker}"] += 1
        if export:
            day = row["created_at"].astimezone(BUSINESS_ZONE).date()
            grouped[(day, building, category)].add(row)
            if len(grouped) > 10000:
                raise ValueError("汇总超过 10000 行，请缩小范围。")

    def groups(counts):
        return [{"name": name or "未记录名称", "count": count}
                for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]

    return {**overall.summary(), "grouped": grouped, "workers": groups(workers),
            "statuses": [{"code": code, "label": label, "count": overall.statuses[code]}
                         for code, label in Ticket.Status.choices],
            "buildings": groups(buildings), "categories": groups(categories),
            "departments": [
                {"id": key[0], "name": key[1], "count": count}
                for key, count in sorted(departments.items(), key=lambda item: (-item[1], item[0][1], item[0][0] or 0))
            ]}
