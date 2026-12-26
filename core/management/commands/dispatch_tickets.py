from django.core.management.base import BaseCommand, CommandError

from locations.models import FaultCategory
from tickets.auto_dispatch import preview_dispatch, run_dispatch


class Command(BaseCommand):
    help = "处理已开启类别的待分派队列。--dry-run 可在开启前预览。"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--category", type=int, help="故障类别 ID")
        parser.add_argument("--limit", type=int, default=100)

    def handle(self, *args, **options):
        limit = options["limit"]
        category = options["category"]
        if limit < 1:
            raise CommandError("每批工单数必须大于零。")
        if options["dry_run"]:
            categories = [category] if category is not None else FaultCategory.objects.values_list("pk", flat=True)
            rows = preview_dispatch(categories, limit=limit)
            for row in rows:
                snapshot = row["snapshot"]
                choice = snapshot.candidates[0]["id"] if snapshot and snapshot.candidates else "人工"
                self.stdout.write(f"预览 {row['ticket'].number} → {choice}　{row['reason']}")
            self.stdout.write(f"只读预览 {len(rows)} 单。")
            return
        records = run_dispatch(category_id=category, limit=limit)
        for record in records:
            self.stdout.write(f"{record.ticket.number}　{record.get_outcome_display()}")
        self.stdout.write(f"共处理 {len(records)} 单。")
