from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import DEFAULT_DB_ALIAS, transaction

from tickets.migrations._dispatch_defaults_v1 import seed_defaults


class Command(BaseCommand):
    help = "空表初始化报修类别和派单规则，为已有标准类别补齐维修部门；默认保留已有类别的分派规则。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--enable-existing-rules", action="store_true",
            help="核对人员资质后，为已有标准类别补齐默认规则；即使自动派单关闭，也会影响人工分派资格。",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        added, departments, linked, rules = seed_defaults(
            apps, DEFAULT_DB_ALIAS, enable_existing_rules=options["enable_existing_rules"],
        )
        self.stdout.write(f"新增故障类别 {added} 个，新增维修部门 {departments} 个，"
                          f"补齐建议部门 {linked} 项，新增规则 {rules} 条。")
