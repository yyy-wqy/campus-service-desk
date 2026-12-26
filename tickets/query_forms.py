from django import forms

from locations.models import MaintenanceDepartment

from .models import Ticket
from .query_dates import CreationDateRangeForm


class DepartmentFilterField(forms.ChoiceField):
    def __init__(self, **kwargs):
        super().__init__(label="承办部门", required=False, **kwargs)
        self.choices = self.department_choices

    @staticmethod
    def department_choices():
        yield "", "全部部门"
        yield "unassigned", "未确定部门"
        for department in MaintenanceDepartment.objects.all():
            yield str(department.pk), department.name if department.is_active else f"{department.name}（已停用）"


def filter_ticket_department(tickets, department):
    if department == "unassigned":
        return tickets.filter(department__isnull=True)
    return tickets.filter(department_id=department) if department else tickets


class TicketQueryForm(CreationDateRangeForm):
    field_order = ("q", "status", "priority", "cancellation", "start_date", "end_date",
                   "building", "category", "overdue_confirmation")
    q = forms.CharField(
        label="关键词",
        required=False,
        max_length=100,
        widget=forms.TextInput(
            attrs={"placeholder": "工单编号、标题、报修地点或具体位置"}
        ),
    )
    status = forms.ChoiceField(
        label="工单状态",
        required=False,
        choices=[("", "全部状态")] + list(Ticket.Status.choices),
    )
    priority = forms.ChoiceField(
        label="优先级",
        required=False,
        choices=[("", "全部优先级")] + list(Ticket.Priority.choices),
    )
    cancellation = forms.ChoiceField(
        label="取消申请",
        required=False,
        choices=[
            ("", "全部"),
            ("1", "取消待审"),
            ("0", "无待审取消申请"),
        ],
    )
    building = forms.ChoiceField(label="地点（报修时名称）", required=False)
    category = forms.ChoiceField(label="故障类别（报修时名称）", required=False)

    def __init__(self, *args, visible_tickets, **kwargs):
        super().__init__(*args, **kwargs)
        for field, snapshot, empty_label in (
            ("building", "building_name_snapshot", "全部地点"),
            ("category", "category_name_snapshot", "全部类别"),
        ):
            names = (
                visible_tickets.exclude(**{snapshot: ""}).order_by(snapshot)
                .values_list(snapshot, flat=True).distinct()
            )
            self.fields[field].choices = [("", empty_label), *((name, name) for name in names)]


class AdminTicketQueryForm(TicketQueryForm):
    overdue_confirmation = forms.BooleanField(label="仅看超过48小时未确认的工单", required=False)
    department = DepartmentFilterField()
    awaiting_assignment = forms.BooleanField(label="仅看待分派队列", required=False)
