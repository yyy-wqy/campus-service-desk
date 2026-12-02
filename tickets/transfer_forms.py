from django import forms

from .workflow_forms import TicketAssignmentForm


class TicketTransferForm(TicketAssignmentForm):
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    reason = forms.CharField(
        label="转派原因", max_length=1000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, ticket, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["worker"].label = "新维修人员"
        self.fields["worker"].queryset = self.fields["worker"].queryset.exclude(
            pk=ticket.current_assignee_id
        )
        self.initial.setdefault("version", ticket.repair_version)
