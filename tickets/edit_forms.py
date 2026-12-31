from django import forms

from .forms import TicketDetailsForm
from .models import Ticket


class TicketEditForm(TicketDetailsForm):
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    clear_visit_time = forms.BooleanField(label="清除上门时间及当前预约时段", required=False)

    def __init__(self, *args, ticket, **kwargs):
        super().__init__(*args, **kwargs)
        self.ticket = ticket
        self.initial.update(
            building=ticket.building_id,
            fault_category=ticket.fault_category_id,
            title=ticket.title,
            description=ticket.description,
            location_kind=ticket.location_kind,
            version=ticket.repair_version,
        )
        self._set_location_labels(ticket.building_type_snapshot)
        if ticket.location_kind == Ticket.LocationKind.ROOM:
            self.initial["room_number"] = ticket.location_detail
        else:
            self._set_initial_public_area(ticket.location_detail)

        self.fields["building"].help_text = (
            f"原位置为 {ticket.building_name_snapshot} · {ticket.location_detail}。"
            "如果原地点或区域已停用，请重新选择。"
        )
        self.fields["fault_category"].help_text = f"原类别为 {ticket.category_name_snapshot}。"
        if ticket.preferred_visit_time or ticket.scheduled_visit_time:
            self.fields["visit_date"].help_text = (
                f"当前预约时段为 {ticket.scheduled_visit_time or '未填写'}，"
                f"原报修上门时间为 {ticket.preferred_visit_time or '未填写'}。"
                "如需改约，请选择新的日期和时间。"
            )
            self.fields["preferred_visit_time"].help_text = (
                "可选时间为 08:00–21:00，每半小时一档。同时留空可保留当前预约安排。"
            )
        else:
            self.fields.pop("clear_visit_time")

    def _set_initial_public_area(self, location_detail):
        for option in self.fields["public_area"].queryset:
            if option.is_other:
                prefix = f"{option.name}（"
                if location_detail.startswith(prefix) and location_detail.endswith("）"):
                    self.initial.update(
                        public_area=option.pk, public_area_other=location_detail[len(prefix):-1],
                    )
                    return
            elif option.name == location_detail:
                self.initial["public_area"] = option.pk
                return

    def clean(self):
        cleaned = super().clean()
        if "preferred_visit_time" in cleaned:
            time = cleaned["preferred_visit_time"]
            if cleaned.get("clear_visit_time") and time:
                self.add_error("clear_visit_time", "选择了新的上门时间，请取消勾选。")
            elif not time and not cleaned.get("clear_visit_time"):
                cleaned["preferred_visit_time"] = self.ticket.preferred_visit_time
        return cleaned
