import smtplib

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage, get_connection
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email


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

        backend = get_connection()
        stage = "连接或认证"
        try:
            backend.open()
            if options["send_test"]:
                stage = "自测邮件提交"
                sent = EmailMessage(
                    "校园智办 · SMTP 投递自测",
                    "这是部署人员从校园智办发出的 SMTP 配置自测邮件。",
                    to=[settings.EMAIL_HOST_USER],
                    connection=backend,
                ).send()
                if sent != 1:
                    raise CommandError("自测邮件的受理结果未知，请在收件箱核查。")
        except smtplib.SMTPAuthenticationError as error:
            raise CommandError(f"SMTP 认证被拒绝（{error.smtp_code}），请核对账号和授权码。") from None
        except smtplib.SMTPResponseException as error:
            raise CommandError(f"SMTP {stage}失败（{error.smtp_code}），请核对发件人授权和服务器配置。") from None
        except OSError as error:
            raise CommandError(f"SMTP {stage}出错（{type(error).__name__}），请核对网络、端口和加密配置。") from None
        finally:
            try:
                backend.close()
            except OSError:
                pass

        self.stdout.write(self.style.SUCCESS("SMTP 连接和认证通过。"))
        if options["send_test"]:
            self.stdout.write("SMTP 已受理自测邮件，请在发件邮箱的收件箱或垃圾邮件中查收。")
