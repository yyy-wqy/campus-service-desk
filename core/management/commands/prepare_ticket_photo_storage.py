from django.core.management.base import BaseCommand, CommandError
from tickets.photo_services import prepare_photo_storage


class Command(BaseCommand):
    help = "部署、升级或隔离恢复后显式修复照片目录及既有文件的私有权限。"

    def handle(self, *args, **options):
        try:
            path = prepare_photo_storage()
        except Exception as exc:
            raise CommandError("无法确认照片目录的私有权限，禁止继续部署。") from exc
        self.stdout.write(self.style.SUCCESS(str(path)))
