from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from tickets.models import Ticket
from .forms import HousingForm
from .models import Building, FaultCategory, PublicAreaOption, StudentHousing
from .scope import reportable_buildings


class YaohuTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_yaohu", stdout=StringIO())
        cls.student = User.objects.create_user(
            username="yaohu1", role="student", approval_status="approved", phone="13800000001"
        )
        cls.teacher = User.objects.create_user(
            username="yaohu2", role="teacher", approval_status="approved", phone="13800000002"
        )
        cls.category = FaultCategory.objects.create(name="照明")
        cls.dorm = Building.objects.get(name="2栋")
        cls.url = reverse("tickets:create")

    def test_repeat_import_preserves_existing_state(self):
        self.dorm.is_active = False
        self.dorm.save()
        call_command("seed_yaohu", stdout=StringIO())
        self.assertEqual(Building.objects.count(), 83)
        self.dorm.refresh_from_db()
        self.assertFalse(self.dorm.is_active)
        self.assertFalse(reportable_buildings(self.student).filter(pk=self.dorm.pk).exists())

    def test_dorm_rename_preserves_housing_and_disabled_state(self):
        housing = StudentHousing.objects.create(student=self.student, building=self.dorm)
        Building.objects.filter(pk=self.dorm.pk).update(name="第2栋", is_active=False)
        call_command("seed_yaohu", stdout=StringIO())
        housing.refresh_from_db()
        self.assertEqual(housing.building_id, self.dorm.pk)
        self.assertEqual(housing.building.name, "2栋")
        self.assertFalse(housing.building.is_active)
        self.assertEqual(Building.objects.count(), 83)

    def test_old_and_new_names_cannot_be_merged_silently(self):
        Building.objects.create(name="第2栋", building_type="dorm")
        with self.assertRaises(CommandError):
            call_command("seed_yaohu", stdout=StringIO())

    def test_conflict_is_not_silently_reclassified(self):
        Building.objects.filter(name="一食堂").update(building_type="dorm")
        with self.assertRaises(CommandError):
            call_command("seed_yaohu", stdout=StringIO())

    def test_housing_and_role_visibility(self):
        names = HousingForm().fields["building"].queryset.values_list("name", flat=True)
        self.assertEqual(list(names), [f"{i}栋" for i in range(1, 20)])
        self.assertEqual(reportable_buildings(self.student).count(), 64)
        StudentHousing.objects.create(student=self.student, building=self.dorm)
        self.client.force_login(self.student)
        response = self.client.get(self.url)
        self.assertContains(response, 'optgroup label="食堂"')
        self.assertContains(response, "长胜园（三食堂）")
        self.assertContains(response, "2栋")
        self.assertNotContains(response, "3栋")
        self.assertFalse(response.context["form"].is_bound)
        self.assertFalse(reportable_buildings(self.teacher).filter(building_type="dorm").exists())

    def submit(self, place, **kwargs):
        data = dict(building=Building.objects.get(name=place).pk, fault_category=self.category.pk,
                    title="灯具损坏", description="照明故障", location_kind="room", room_number="一区 203")
        return self.client.post(self.url, {**data, **kwargs})

    def test_room_snapshot_and_no_cross_dorm_access(self):
        self.client.force_login(self.student)
        StudentHousing.objects.create(student=self.student, building=self.dorm)
        self.assertEqual(self.submit("3栋").status_code, 200)
        self.assertEqual(self.submit("惟义楼").status_code, 302)
        ticket = Ticket.objects.get()
        self.assertEqual((ticket.building_name_snapshot, ticket.location_detail), ("惟义楼", "一区 203"))
        self.assertEqual(ticket.get_location_kind_display(), "教室")
        Building.objects.filter(pk=ticket.building_id).update(building_type="service")
        self.assertContains(self.client.get(reverse("tickets:detail", args=[ticket.pk])), "教室 · 一区 203")

    def test_labels_follow_location_on_form_errors_and_detail(self):
        self.client.force_login(self.student)
        StudentHousing.objects.create(student=self.student, building=self.dorm)
        for place, kind, label in [
            ("惟义楼", "教室", "教室号"), ("2栋", "宿舍", "宿舍号"), ("校医院", "室内", "室内位置")
        ]:
            with self.subTest(place=place):
                response = self.submit(place, room_number="")
                form = response.context["form"]
                self.assertEqual(form.fields["room_number"].label, label)
                self.assertEqual(dict(form.fields["location_kind"].choices)["room"], kind)
                self.assertContains(response, f"请填写{label}。")
                self.assertNotContains(response, "房间")
        response = self.submit("2栋", room_number="402")
        self.assertContains(self.client.get(response.url), "宿舍 · 402")

    def test_outdoor_detail_and_teacher_only_category(self):
        self.client.force_login(self.teacher)
        self.assertEqual(self.submit("正大门").status_code, 200)
        wrong = self.submit("正大门", location_kind="public_area", room_number="",
                            public_area=PublicAreaOption.objects.get(name="走廊").pk)
        self.assertIn("public_area", wrong.context["form"].errors)
        category = FaultCategory.objects.create(name="教学专用设备", is_teacher_only=True)
        self.assertEqual(self.submit("一食堂", fault_category=category.pk).status_code, 200)
        response = self.submit("正大门", location_kind="public_area", room_number="",
                               public_area=PublicAreaOption.objects.get(is_other=True).pk,
                               public_area_other="东侧入口路灯")
        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get()
        self.assertEqual(ticket.building_type_snapshot, "gate")
        self.assertIn("东侧入口路灯", ticket.location_detail)
