from django.core.management.base import BaseCommand
from django.db import transaction

from locations.models import FaultCategory


class Command(BaseCommand):
    help = "仅在故障类别表为空时初始化校园报修类别。"

    @transaction.atomic
    def handle(self, *args, **options):
        if FaultCategory.objects.exists():
            self.stdout.write("已有故障类别，保留现有配置。")
            return
        categories = [
            FaultCategory(name=name) for name in (
                "水管与排水", "供电与插座", "照明灯具", "门窗与锁具",
                "桌椅与家具", "空调与风扇", "墙面与地面", "网络与通信",
                "公共设施", "其他故障",
            )
        ]
        categories.append(FaultCategory(name="教学多媒体设备", is_teacher_only=True))
        FaultCategory.objects.bulk_create(categories)
        self.stdout.write(f"已新增 {len(categories)} 个故障类别。")
