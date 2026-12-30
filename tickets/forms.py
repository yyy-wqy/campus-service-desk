from django import forms
from django.core.exceptions import ValidationError
from django.forms.models import ModelChoiceIterator
from django.utils import timezone

from locations.models import Building, FaultCategory, PublicAreaOption
from locations.scope import (
    active_public_areas,
    indoor_labels,
    reportable_buildings,
    reportable_categories,
    validate_repair_scope,
)

from .models import Ticket, TicketCancellation
from .services import create_ticket
from .photo_forms import PhotoField


class LocationChoices(ModelChoiceIterator):
    """只对当前报修人有权选择的地点分组，提交仍按主键校验。"""

    def __iter__(self):
        if self.field.empty_label is not None:
            yield "", self.field.empty_label
        groups = {}
        for place in self.queryset:
            groups.setdefault(place.building_type, []).append(self.choice(place))
        for code, label in Building.BUILDING_TYPE_CHOICES:
            if code in groups:
                yield label, groups[code]


class PlaceSelect(forms.Select):
    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        instance = getattr(value, "instance", None)
        if isinstance(instance, Building):
            if instance.building_type in Building.OUTDOOR_TYPES:
                option["attrs"]["data-outdoor"] = "1"
            else:
                kind, label, example = indoor_labels(instance.building_type)
                option["attrs"].update({"data-kind": kind, "data-label": label, "data-example": example})
        if isinstance(instance, PublicAreaOption) and instance.is_other:
            option["attrs"]["data-other"] = "1"
        return option


class LocationField(forms.ModelChoiceField):
    iterator = LocationChoices
    widget = PlaceSelect


class TicketDetailsForm(forms.Form):
    building = LocationField(
        label="报修地点",
        queryset=Building.objects.none(),
        empty_label="请选择楼栋或校园设施",
    )
    fault_category = forms.ModelChoiceField(
        label="故障类别",
        queryset=FaultCategory.objects.none(),
        empty_label="请选择故障类别",
    )
    title = forms.CharField(label="故障标题", max_length=120)
    description = forms.CharField(
        label="故障描述",
        widget=forms.Textarea(attrs={"rows": 5}),
    )
    location_kind = forms.ChoiceField(
        label="位置类型",
        choices=Ticket.LocationKind.choices,
    )
    room_number = forms.CharField(
        label="室内位置",
        max_length=20,
        required=False,
    )
    public_area = forms.ModelChoiceField(
        label="公共区域",
        widget=PlaceSelect,
        queryset=PublicAreaOption.objects.none(),
        empty_label="请选择公共区域",
        required=False,
        help_text="位置类型选择“公共区域”时填写。",
    )
    public_area_other = forms.CharField(
        label="具体位置",
        max_length=50,
        required=False,
        help_text="选择“其他”时，请填写方位或附近的设施。",
    )
    visit_date = forms.DateField(
        label="上门日期",
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    preferred_visit_time = forms.ChoiceField(
        label="上门时间",
        choices=[("", "请选择时间（选填）")] + [
            (f"{minute // 60:02d}:{minute % 60:02d}", f"{minute // 60:02d}:{minute % 60:02d}")
            for minute in range(8 * 60, 21 * 60 + 1, 30)
        ],
        required=False,
        help_text="可选时间为 08:00–21:00，每半小时一档，每位维修人员每档最多一单。日期和时间可同时留空，留空后需联系维修人员商定时间。",
        error_messages={"invalid_choice": "请选择 08:00 至 21:00 之间的整点或半点。"},
    )

    def __init__(self, *args, reporter, **kwargs):
        super().__init__(*args, **kwargs)
        self.reporter = reporter
        self.fields["visit_date"].widget.attrs["min"] = timezone.localdate().isoformat()
        self.fields["building"].queryset = reportable_buildings(reporter).order_by(
            "name"
        )
        category = self.fields["fault_category"]
        category.queryset = reportable_categories(reporter).order_by("name")
        if not category.queryset.exists():
            category.empty_label = "暂无可选类别，请联系管理员"
        self.fields["public_area"].queryset = active_public_areas()
        self._set_location_labels(None)

    def _set_location_labels(self, building_type):
        kind, label, example = indoor_labels(building_type)
        self.fields["location_kind"].choices = [
            (Ticket.LocationKind.ROOM, kind),
            (Ticket.LocationKind.PUBLIC_AREA, Ticket.LocationKind.PUBLIC_AREA.label),
        ]
        self.fields["room_number"].label = label
        self.fields["room_number"].widget.attrs["placeholder"] = example

    def clean(self):
        cleaned = super().clean()
        if "visit_date" in cleaned and "preferred_visit_time" in cleaned:
            day, slot = cleaned["visit_date"], cleaned["preferred_visit_time"]
            now = timezone.localtime()
            if day and day < now.date():
                self.add_error("visit_date", "请选择今天或以后的日期。")
            elif day and not slot:
                self.add_error("preferred_visit_time", "请选择上门时间。")
            elif slot and not day:
                self.add_error("visit_date", "请选择上门日期。")
            elif day and slot:
                if day == now.date() and slot <= now.strftime("%H:%M"):
                    self.add_error("preferred_visit_time", "请选择晚于当前时间的时刻。")
                else:
                    cleaned["preferred_visit_time"] = f"{day.isoformat()} {slot}"
        building = cleaned.get("building")
        if building:
            self._set_location_labels(building.building_type)
        category = cleaned.get("fault_category")
        if building and category:
            try:
                validate_repair_scope(
                    reporter=self.reporter,
                    building=building,
                    fault_category=category,
                    location_kind=cleaned.get("location_kind"),
                    room_number=cleaned.get("room_number", ""),
                    public_area=cleaned.get("public_area"),
                    public_area_other=cleaned.get("public_area_other", ""),
                )
            except ValidationError as exc:
                self.add_service_error(exc)
        return cleaned

    def add_service_error(self, error):
        """Map service validation fields without exposing internal model fields."""

        if hasattr(error, "error_dict"):
            for source_field, errors in error.error_dict.items():
                target = source_field if source_field in self.fields else None
                for item in errors:
                    self.add_error(target, item)
            return
        self.add_error(None, error)


class TicketCreateForm(TicketDetailsForm):
    photos = PhotoField()
    field_order = ("photos",)

    def save(self):
        if not self.is_valid():
            raise ValueError("只能保存已通过校验的工单表单。")
        return create_ticket(
            reporter=self.reporter,
            photos=self.cleaned_data["photos"],
            building=self.cleaned_data["building"],
            fault_category=self.cleaned_data["fault_category"],
            title=self.cleaned_data["title"],
            description=self.cleaned_data["description"],
            location_kind=self.cleaned_data["location_kind"],
            room_number=self.cleaned_data["room_number"],
            public_area=self.cleaned_data["public_area"],
            public_area_other=self.cleaned_data["public_area_other"],
            preferred_visit_time=self.cleaned_data["preferred_visit_time"],
        )


class CancellationRequestForm(forms.Form):
    reason = forms.CharField(label="取消原因", max_length=1000, widget=forms.Textarea(attrs={"rows": 4}))

    def __init__(self, *args, direct, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reason"].required = direct
        if not direct:
            self.fields["reason"].label = "取消原因（选填）"


class CancellationReviewForm(forms.Form):
    decision = forms.ChoiceField(label="审核结果", choices=[
        ("", "请选择审核结果"),
        (TicketCancellation.Decision.APPROVED, "批准取消"),
        (TicketCancellation.Decision.REJECTED, "驳回申请"),
    ])
    reason = forms.CharField(
        label="审核说明", max_length=1000, required=False,
        help_text="驳回时必须填写原因。", widget=forms.Textarea(attrs={"rows": 4}),
    )

    def clean(self):
        data = super().clean()
        if data.get("decision") == TicketCancellation.Decision.REJECTED and not data.get("reason"):
            self.add_error("reason", "驳回时必须填写原因。")
        return data
