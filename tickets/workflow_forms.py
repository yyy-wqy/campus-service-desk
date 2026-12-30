from django import forms
from django.db.models import Prefetch

from accounts.models import MaintenanceApplication, MaintenanceMaterial, User
from locations.models import MaintenanceDepartment

from .models import Ticket


def assignable_workers(department=None):
    qualifications = MaintenanceMaterial.objects.filter(
        category=MaintenanceMaterial.Category.QUALIFICATION,
        active=True,
        disposed_at__isnull=True,
    ).order_by("name", "pk")
    workers = (
        User.objects.filter(
            role=User.Role.MAINTENANCE,
            is_active=True,
            approval_status=User.ApprovalStatus.APPROVED,
            qualification_application__status=MaintenanceApplication.Status.APPROVED,
            maintenance_departments__is_active=True,
        )
        .select_related("qualification_application")
        .prefetch_related(
            Prefetch(
                "qualification_application__materials",
                queryset=qualifications,
                to_attr="assignment_qualifications",
            ),
            Prefetch("maintenance_departments", queryset=MaintenanceDepartment.objects.filter(is_active=True),
                     to_attr="assignment_departments"),
        )
        .distinct().order_by("real_name", "username")
    )
    return workers.filter(maintenance_departments=department) if department is not None else workers


class WorkerSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if value:
            option["attrs"]["data-departments"] = " ".join(
                str(department.pk) for department in value.instance.assignment_departments
            )
        return option


class WorkerChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, worker):
        materials = worker.qualification_application.assignment_qualifications
        directions = sorted({item.direction for item in materials if item.direction})
        qualifications = [item.name for item in materials if item.name]
        name = worker.real_name or worker.username
        load = f"当前负载：{worker.active_load} 单｜" if hasattr(worker, "active_load") else ""
        return (
            f"{name}（{worker.username}）｜{load}"
            f"{'、'.join(department.name for department in worker.assignment_departments)}｜专业方向："
            f"{('、'.join(directions) or '未填写')}｜已通过资质："
            f"{('、'.join(qualifications) or '未填写')}"
        )


class TicketRejectForm(forms.Form):
    reason = forms.CharField(
        label="不予受理原因",
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
    )


class TicketPriorityForm(forms.Form):
    priority = forms.ChoiceField(label="工单优先级", choices=Ticket.Priority.choices)


class TicketAssignmentForm(forms.Form):
    worker = WorkerChoiceField(
        label="维修人员",
        queryset=User.objects.none(),
        empty_label="请选择维修人员",
        widget=WorkerSelect,
    )

    def __init__(self, *args, department=None, ticket=None, **kwargs):
        super().__init__(*args, **kwargs)
        workers = assignable_workers(department)
        if ticket is not None:
            from .recommendations import current_rule, matching_workers
            rule = current_rule(ticket)
            workers = matching_workers(workers, rule)
            from .visit_slots import occupied_workers
            workers = workers.exclude(pk__in=occupied_workers(ticket))
            if rule and "reason" not in self.fields:
                self.fields["selection_reason"] = forms.CharField(label="分派原因（跳过推荐首选时必填）", required=False, max_length=1000)
        self.fields["worker"].queryset = workers


class DepartmentAssignmentForm(TicketAssignmentForm):
    department = forms.ModelChoiceField(
        label="承办部门", queryset=MaintenanceDepartment.objects.filter(is_active=True),
        empty_label="请选择承办部门",
    )
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    field_order = ("department", "worker", "reason", "version")

    def __init__(self, *args, ticket, **kwargs):
        super().__init__(*args, ticket=ticket, **kwargs)
        self.fields["worker"].required = False
        self.fields["worker"].empty_label = "暂不选人，进入待分派队列"
        suggested = ticket.fault_category.suggested_department
        if suggested and suggested.is_active:
            self.initial.setdefault("department", suggested.pk)
        self.initial.setdefault("version", ticket.repair_version)


class QueueAssignmentForm(TicketAssignmentForm):
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)

    def __init__(self, *args, ticket, **kwargs):
        super().__init__(*args, department=ticket.department, ticket=ticket, **kwargs)
        if not ticket.department or not ticket.department.is_active:
            self.fields["worker"].queryset = User.objects.none()
        self.initial.setdefault("version", ticket.repair_version)
