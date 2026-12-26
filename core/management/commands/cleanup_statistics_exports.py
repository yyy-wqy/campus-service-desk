from django.core.management.base import BaseCommand
from django.utils import timezone

from tickets.statistics_exports import cleanup


class Command(BaseCommand):
    help = "清理过期统计文件并释放中断任务"

    def handle(self, *args, **options):
        cleanup(timezone.now())
