import logging

from django.core.management.base import BaseCommand, CommandError

from notifications.delivery import NotificationEmailDisabled, dispatch_due_deliveries

OUTCOME_LABELS = {
    "accepted": "已受理",
    "delivered": "已送达",
    "retryable_failure": "待重试",
    "unknown": "结果未知",
    "permanent_failure": "永久失败",
    "suppressed": "无需发送",
    "deferred": "限流等待",
    "expired": "已到期",
    "not_due": "未到期",
    "skipped": "已跳过",
    "channel_disabled": "通道未启用",
}


class Command(BaseCommand):
    help = "扫描已提交的普通业务邮件投递意图，在业务事务之外调用配置的发送方。"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=None, help="本次最多处理的到期投递数。")

    def handle(self, *args, **options):
        try:
            summary = dispatch_due_deliveries(limit=options["limit"])
        except NotificationEmailDisabled as exc:
            logging.getLogger("operations").warning("notification_delivery_disabled", extra={
                "event": "notification_delivery_disabled",
            })
            raise CommandError(str(exc)) from exc
        except Exception as exc:
            logging.getLogger("operations").exception("notification_delivery_scan_failed", extra={
                "event": "notification_delivery_scan_failed",
            })
            raise CommandError("业务邮件投递扫描失败，请检查运行日志后重试。") from exc

        self.stdout.write(f"已处理 {summary['processed']} 条投递，恢复中断 {summary['recovered']} 条。")
        outcomes = summary.get("outcomes") or {}
        if outcomes:
            rows = [
                f"{OUTCOME_LABELS.get(name, name)} {count} 条"
                for name, count in sorted(outcomes.items())
            ]
            self.stdout.write("；".join(rows) + "。")
