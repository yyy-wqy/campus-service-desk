from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, transaction

from accounts.models import User
from tickets.default_dispatch import enable_unconfigured_auto_dispatch
from tickets.migrations._dispatch_defaults_v2 import seed_defaults


class Command(BaseCommand):
    help = (
        "空表初始化报修类别和派单规则，为已有标准类别补齐维修部门；默认保留已有类别的分派规则。"
        "可选择为尚无开关的合格类别开启自动派单。"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--enable-existing-rules", action="store_true",
            help="核对人员资质后，为已有标准类别补齐默认规则；即使自动派单关闭，也会影响人工分派资格。",
        )
        parser.add_argument(
            "--enable-auto-dispatch", action="store_true",
            help=(
                "为尚无开关、有推荐规则且有启用建议部门的启用类别开启自动派单"
                "（补齐规则并使用最早的有效管理员）；"
                "已有开关保持不变，无有效管理员时拒绝执行。"
            ),
        )

    @transaction.atomic
    def handle(self, *args, **options):
        actor = None
        if options["enable_auto_dispatch"]:
            actor = User.objects.filter(
                role=User.Role.ADMIN,
                is_active=True,
                approval_status=User.ApprovalStatus.APPROVED,
            ).order_by("pk").first()
            if actor is None:
                raise CommandError(
                    "未找到已批准且启用的管理员，无法开启自动派单；请先创建管理员后重试。"
                )
        added, departments, linked, rules = seed_defaults(
            apps, DEFAULT_DB_ALIAS,
            enable_existing_rules=options["enable_existing_rules"] or options["enable_auto_dispatch"],
        )
        self.stdout.write(f"新增故障类别 {added} 个，新增维修部门 {departments} 个，"
                          f"补齐建议部门 {linked} 项，新增规则 {rules} 条。")
        if actor is not None:
            enabled = enable_unconfigured_auto_dispatch(actor)
            self.stdout.write(f"自动派单已开启 {enabled} 个类别。")
