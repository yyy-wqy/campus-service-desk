import csv
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from locations.models import Building


CATALOG = Path(__file__).resolve().parents[2] / "data" / "yaohu.csv"


class Command(BaseCommand):
    help = "补充江西师范大学瑶湖校区地图中的报修地点，保留已有地点及其启停状态。"

    @transaction.atomic
    def handle(self, *args, **options):
        types = {label: key for key, label in Building.BUILDING_TYPE_CHOICES}
        places = {}
        with CATALOG.open(encoding="utf-8-sig", newline="") as source:
            for row in csv.DictReader(source):
                name = row["报修地点"].strip()
                kind = types.get(row["类别"])
                if not name or not kind or name in places:
                    raise CommandError(f"地图清单中的地点无效或重复：{name}")
                places[name] = kind

        total = len(places)
        # 旧清单的宿舍沿用原主键，避免重新建楼后丢失住宿关联。
        aliases = {f"第{name}": name for name, kind in places.items() if kind == "dorm"}
        renamed = []
        for place in Building.objects.filter(name__in=set(places) | set(aliases)):
            name = aliases.get(place.name, place.name)
            if places.pop(name, None) != place.building_type:
                raise CommandError(f"已有同名地点重复或类型冲突：{place.name}，请先核对。")
            if place.name != name:
                place.name = name
                renamed.append(place)

        Building.objects.bulk_update(renamed, ["name"])
        Building.objects.bulk_create([
            Building(name=name, building_type=kind) for name, kind in places.items()
        ])
        self.stdout.write(f"瑶湖校区共 {total} 处，新增 {len(places)} 处，更名 {len(renamed)} 处。")
