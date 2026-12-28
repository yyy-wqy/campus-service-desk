import smtplib
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMessage
from django.core.management.base import CommandError
from dotenv import set_key


def check_smtp_connection(backend, *, test_recipient=None):
    stage = "连接或认证"
    try:
        backend.open()
        if test_recipient:
            stage = "自测邮件提交"
            sent = EmailMessage(
                "校园智办 · SMTP 投递自测",
                "这是部署人员从校园智办发出的 SMTP 配置自测邮件。",
                to=[test_recipient],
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


def business_portal_origin(value):
    try:
        origin = urlsplit(value)
        # Validate explicit ports as well as the host.
        origin.port
    except ValueError:
        raise ImproperlyConfigured("请配置有效的工单通知站点源地址。") from None
    if (origin.scheme not in {"http", "https"} or not origin.hostname
            or origin.username or origin.password or origin.path not in {"", "/"}
            or origin.query or origin.fragment):
        raise ImproperlyConfigured("工单通知地址只包含协议、主机和可选端口。")
    return origin


def update_environment_file(path, settings):
    if path.is_symlink():
        raise CommandError("项目 .env 是链接，请在其实际位置更新 SMTP 配置。")
    temp_path = None
    try:
        previous = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".env.smtp-",
            newline="\n", delete=False,
        ) as temp:
            temp_path = Path(temp.name)
            temp.write(previous)
        for key, value in settings.items():
            set_key(temp_path, key, value, quote_mode="always", encoding="utf-8")
        temp_path.replace(path)
    except (OSError, UnicodeError):
        raise CommandError("写入项目 .env 失败。请检查文件编码和当前账号权限。") from None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
