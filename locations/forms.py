from django import forms
from django.db.models import Q
from django.db.models.functions import Length

from accounts.models import User

from .models import Building, FaultCategory, MaintenanceDepartment, PublicAreaOption, StudentHousing


def _strip_name(value):
    name = (value or "").strip()
    if not name:
        raise forms.ValidationError("请填写名称。")
    return name


class HousingForm(forms.Form):
    building = forms.ModelChoiceField(
        label="住宿楼栋",
        queryset=Building.objects.none(),
        empty_label="请选择宿舍楼",
        help_text="只能选择启用中的宿舍楼；每 30 天可自行更换 1 次。",
    )
    room_number = forms.CharField(
        label="宿舍号",
        max_length=StudentHousing._meta.get_field("room_number").max_length,
        required=False,
        help_text="换楼时请核对并更新宿舍号。",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["building"].queryset = Building.objects.filter(
            building_type="dorm", is_active=True
        ).order_by(Length("name"), "name")


class StudentHousingForm(HousingForm):
    room_number_entered = forms.BooleanField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, current=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.current = current
        if current:
            self.initial.update(building=current.building_id, room_number=current.room_number)
        self.fields["room_number"].help_text = "换到其他楼栋后，请按新楼栋重新填写宿舍号。"

    def clean(self):
        cleaned = super().clean()
        building = cleaned.get("building")
        if (
            self.current and building and building.pk != self.current.building_id
            and cleaned.get("room_number") == self.current.room_number
            and not cleaned.get("room_number_entered")
        ):
            # A cached or script-disabled form can still submit the old prefill.
            cleaned["room_number"] = ""
        return cleaned


class BuildingForm(forms.ModelForm):
    class Meta:
        model = Building
        fields = ("name", "building_type", "is_active")
        labels = {"name": "地点名称", "building_type": "地点类型", "is_active": "启用"}
        widgets = {"name": forms.TextInput(attrs={"maxlength": 100})}

    def clean_name(self):
        name = _strip_name(self.cleaned_data.get("name"))
        duplicates = Building.objects.filter(name=name)
        if self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise forms.ValidationError("已存在同名地点。")
        return name


class FaultCategoryForm(forms.ModelForm):
    class Meta:
        model = FaultCategory
        fields = ("name", "is_teacher_only", "is_active", "suggested_department")
        labels = {
            "name": "分类名称",
            "is_teacher_only": "教师专用设备",
            "is_active": "启用",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["suggested_department"].queryset = MaintenanceDepartment.objects.filter(
            Q(is_active=True) | Q(pk=self.instance.suggested_department_id)
        )

    def clean_name(self):
        name = _strip_name(self.cleaned_data.get("name"))
        duplicates = FaultCategory.objects.filter(name=name)
        if self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise forms.ValidationError("已存在同名分类。")
        return name


class MaintenanceDepartmentForm(forms.ModelForm):
    class Meta:
        model = MaintenanceDepartment
        fields = ("name", "is_active", "members")
        widgets = {"members": forms.SelectMultiple(attrs={"size": 10})}
        help_texts = {"members": "可多选。人员可以加入多个维修部门。"}


class PublicAreaOptionForm(forms.ModelForm):
    class Meta:
        model = PublicAreaOption
        fields = ("name", "sort_order", "is_other", "is_active")
        labels = {
            "name": "名称",
            "sort_order": "排序",
            "is_other": "作为“其他”选项",
            "is_active": "启用",
        }

    def clean_name(self):
        name = _strip_name(self.cleaned_data.get("name"))
        duplicates = PublicAreaOption.objects.filter(name=name)
        if self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise forms.ValidationError("已存在同名公共区域。")
        return name

    def clean(self):
        data = super().clean()
        if data.get("is_other"):
            others = PublicAreaOption.objects.filter(is_other=True)
            if self.instance.pk:
                others = others.exclude(pk=self.instance.pk)
            if others.exists():
                self.add_error("is_other", "只能有一个“其他”选项。")
        return data


class AdminHousingForm(HousingForm):
    student = forms.ModelChoiceField(
        label="学生",
        queryset=None,
        empty_label="请选择学生",
    )
    reason = forms.CharField(label="修改原因", widget=forms.Textarea(attrs={"rows": 3}))
    field_order = ("student", "building", "room_number", "reason")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["student"].queryset = User.objects.filter(
            role=User.Role.STUDENT
        ).order_by("username")
        self.fields["building"].help_text = "只能选择启用中的宿舍楼。"
        self.fields["room_number"].help_text = "留空时保存为空，请核对当前住宿档案。"
