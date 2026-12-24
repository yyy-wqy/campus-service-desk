from django import forms

from .models import Ticket
from .workflow_forms import DepartmentAssignmentForm


class TicketTransferForm(DepartmentAssignmentForm):
    reason = forms.CharField(
        label="转派原因", max_length=1000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, ticket, **kwargs):
        super().__init__(*args, ticket=ticket, **kwargs)
        self.fields["department"].required = ticket.department_id is None
        self.fields["department"].empty_label = "请选择承办部门"
        self.fields["worker"].label = "新维修人员"
        if ticket.status == Ticket.Status.IN_PROGRESS:
            self.fields["worker"].required = True
            self.fields["worker"].empty_label = "请选择维修人员"
        if ticket.department is not None:
            self.initial["department"] = ticket.department_id
