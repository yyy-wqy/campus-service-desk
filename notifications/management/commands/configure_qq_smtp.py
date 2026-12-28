import sys
import warnings
from getpass import GetPassWarning, getpass

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.mail.backends.smtp import EmailBackend
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email

from notifications.smtp_setup import business_portal_origin, check_smtp_connection, update_environment_file


class Command(BaseCommand):
    help = "配置团队的 QQ 发件邮箱，验证后将配置写入本机项目的 .env。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--work-order-origin",
            help="同时开启工单邮件并设置通知链接使用的站点源地址。",
        )

    def handle(self, *args, **options):
        origin = options["work_order_origin"]
        if origin is not None:
            try:
                origin = business_portal_origin(origin).geturl().rstrip("/")
            except ImproperlyConfigured as error:
                raise CommandError(str(error)) from None
        if not sys.stdin.isatty():
            raise CommandError("请在交互终端运行，授权码仅在终端的隐藏提示中输入。")

        sender = input("团队发件 QQ 邮箱地址：").strip()
        try:
            validate_email(sender)
        except ValidationError:
            raise CommandError("请输入完整的团队发件邮箱地址。") from None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                authorization = getpass("发件邮箱的 SMTP 授权码（隐藏输入）：").strip()
        except GetPassWarning:
            raise CommandError("当前终端不能隐藏输入，请换用交互终端。") from None
        if not authorization or "\r" in authorization or "\n" in authorization:
            raise CommandError("请粘贴完整的 SMTP 授权码。")

        smtp = EmailBackend(
            host="smtp.qq.com", port=465, username=sender, password=authorization,
            use_ssl=True, use_tls=False, timeout=settings.EMAIL_TIMEOUT,
        )
        check_smtp_connection(smtp)
        values = {
            "DJANGO_EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "DJANGO_EMAIL_HOST": "smtp.qq.com",
            "DJANGO_EMAIL_PORT": "465",
            "DJANGO_EMAIL_HOST_USER": sender,
            "DJANGO_DEFAULT_FROM_EMAIL": sender,
            "DJANGO_EMAIL_HOST_PASSWORD": authorization,
            "DJANGO_EMAIL_USE_SSL": "True",
            "DJANGO_EMAIL_USE_TLS": "False",
        }
        if origin is not None:
            values.update(
                DJANGO_NOTIFICATION_EMAIL_ENABLED="True",
                DJANGO_NOTIFICATION_EMAIL_PROVIDER="notifications.mail_transport.SmtpNotificationProvider",
                DJANGO_NOTIFICATION_PORTAL_ORIGIN=origin,
            )
        update_environment_file(settings.BASE_DIR / ".env", values)
        self.stdout.write(self.style.SUCCESS("QQ SMTP 认证通过，配置已保存至本机 .env。请重启应用。"))
        if origin is not None:
            self.stdout.write("触发工单事件后运行 python manage.py send_notification_deliveries 投递邮件。")
