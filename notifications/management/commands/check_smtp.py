from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import get_connection
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email


from notifications.smtp_setup import check_smtp_connection


class Command(BaseCommand):
    help = "检查 SMTP 配置和认证，可选向发件邮箱发送一封自测邮件。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--send-test", action="store_true",
            help="认证后向配置的 SMTP 登录邮箱发送一封自测邮件。",
        )

    def handle(self, *args, **options):
        if settings.EMAIL_BACKEND != "django.core.mail.backends.smtp.EmailBackend":
            raise CommandError("当前邮件后端未启用 SMTP。请检查 DJANGO_EMAIL_BACKEND。")
        if not settings.EMAIL_HOST or not settings.EMAIL_HOST_USER or not settings.EMAIL_HOST_PASSWORD:
            raise CommandError("请设置 SMTP 主机、登录账号和授权码。")
        if settings.EMAIL_USE_SSL == settings.EMAIL_USE_TLS:
            raise CommandError("请启用 SSL 或 STARTTLS 中的一种。QQ 邮箱 465 端口使用 SSL。")

        if options["send_test"]:
            try:
                validate_email(settings.EMAIL_HOST_USER)
            except ValidationError:
                raise CommandError("自测需要 SMTP 登录账号为完整邮箱地址。") from None

        check_smtp_connection(
            get_connection(),
            test_recipient=settings.EMAIL_HOST_USER if options["send_test"] else None,
        )

        self.stdout.write(self.style.SUCCESS("SMTP 连接和认证通过。"))
        if options["send_test"]:
            self.stdout.write("SMTP 已受理自测邮件，请在发件邮箱的收件箱或垃圾邮件中查收。")
