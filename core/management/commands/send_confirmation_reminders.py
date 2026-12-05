import logging

from django.core.management.base import BaseCommand, CommandError

from notifications.confirmation_reminders import run_due_reminders


class Command(BaseCommand):
    help = "为到期且仍待确认的维修轮次发送站内提醒。可定时执行或手动补跑。"

    def handle(self, *args, **options):
        try:
            sent, failed = run_due_reminders()
        except Exception as exc:
            logging.getLogger("operations").exception("confirmation_reminder_scan_failed", extra={
                "event": "confirmation_reminder_scan_failed",
            })
            raise CommandError("提醒扫描失败，请检查运行日志后重试。") from exc

        self.stdout.write(f"已发送 {sent} 条，失败 {failed} 项。")
        if failed:
            raise CommandError("部分提醒处理失败，请检查运行日志后补跑。")
