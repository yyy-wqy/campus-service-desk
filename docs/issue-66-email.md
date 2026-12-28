# #66 邮箱验证码与邮件服务

## 注册验证与密码找回

- #67 核实名单状态、学号、姓名和目标邮箱后调用 `accounts.email_verification.request_registration_code(student_number=..., name=..., email=...)`。先在数据库登记发码，再提交邮件。此调用应位于名单读取和写入事务之外。
- 验证码为六位数字，可包含前导零。发码后五分钟内有效，同一学号 60 秒后才可重发，改用其他邮箱也受该间隔限制。重发替换旧码，错误五次或成功使用后失效。数据库仅保存绑定和验证码的带密钥摘要。
- 结果包含 `status` 和 `resend_at`。没有状态表示冷却期未结束。明确拒绝会停用本轮码。结果未知时保留本轮码，若邮件到达且验证码仍有效，用户可继续验证。服务不在后台重发验证码。
- 提交注册时，在创建账号的同一事务中复核名单及邮箱并调用 `consume_registration_code(..., code=...)`。返回失败时让事务正常结束，以提交错误次数。验证成功后若建号失败，应回滚整个事务。未接入名单流程前，验证码服务只供应用内部调用。
- 密码找回复用同一邮件传输服务，保留既有账号限流、模板和统一响应。失败日志仅记录状态类别。

## 与 #65 联验

启用业务邮件后，将 `DJANGO_NOTIFICATION_EMAIL_PROVIDER` 设为 `notifications.mail_transport.SmtpNotificationProvider`，将 `DJANGO_NOTIFICATION_PORTAL_ORIGIN` 设为用户可访问的站点源地址（例如 `https://campus.example.edu`）。投递作业使用共享契约的 generic_update 模板和通知详情相对路径生成邮件。SMTP 接受后记录 accepted，最终应答丢失时记录 unknown。标准 SMTP 不支持投递查询或幂等重发，未知结果需人工核实。

## SMTP 部署与排查

### 组内共用发件邮箱

组内可指定同一个 QQ 邮箱作为统一发件邮箱。选定演示电脑后，只在那台电脑配置发件账号和为该部署生成的 SMTP 授权码。多人用独立本机实例演示时，各实例配置同一个发件账号及各自获准使用的授权码。无需为每个实例注册新邮箱。成员访问同一套运行中的应用时，共用服务器上的配置。

在演示电脑安装项目依赖后运行：

```text
python manage.py configure_qq_smtp
```

命令会交互式询问团队发件地址和授权码，隐藏授权码输入，并在 QQ SMTP 认证通过后更新项目根目录的 `.env`。原有数据库、域名和其他项目配置会保留。失败时可根据提示检查账号、授权码或网络，无需先手工修改配置。已有的进程环境变量优先，请在启动脚本或平台中清理冲突的变量后重启 Django。

需要演示工单邮件时，在配置时传入访问该站点的源地址。仅在本机演示时可使用：

```text
python manage.py configure_qq_smtp --work-order-origin http://127.0.0.1:8000
```

从其他电脑访问时应改用演示者能访问的地址。启用后重启 Django，用已绑定邮箱并开启业务邮件偏好的账号触发工单事件，再在同一部署中运行 `python manage.py send_notification_deliveries`。持续运行的部署用系统调度器重复执行该命令。注册验证码和密码找回在各自请求中发送。

### 手工配置和验收

在实际运行 Django 的 Windows 或 Linux 服务器上执行 `python -m pip install -r requirements.txt`。将 [.env.example](../.env.example) 复制为项目根目录下的 `.env`，启用 QQ 邮箱配置段。也可以由部署平台注入相同变量。进程环境变量优先，已有的控制台邮件配置需要在部署平台中清除或切换为 SMTP。修改配置后重启 Django，与其共用发信配置的通知作业也要使用更新后的环境。

| 设置 | QQ 邮箱 |
| --- | --- |
| `DJANGO_EMAIL_BACKEND` | `django.core.mail.backends.smtp.EmailBackend` |
| `DJANGO_EMAIL_HOST` / `DJANGO_EMAIL_PORT` | `smtp.qq.com` / `465` |
| `DJANGO_EMAIL_USE_SSL` / `DJANGO_EMAIL_USE_TLS` | `True` / `False` |
| `DJANGO_EMAIL_HOST_USER` / `DJANGO_DEFAULT_FROM_EMAIL` | 同一个完整的发件 QQ 邮箱地址 |
| `DJANGO_EMAIL_HOST_PASSWORD` | 发件邮箱的 SMTP 授权码 |

每台独立运行 Django 的服务器都需要有效的发信配置及到 `smtp.qq.com:465` 的出站连接。若组员访问同一套部署，只需在该服务器配置。正式环境使用 `DJANGO_DEBUG=False`、独立的 `DJANGO_SECRET_KEY` 和实际站点域名。授权码由部署平台的密钥管理提供，或保存在仅部署账号可读的本地 `.env`。测试和生产使用独立凭据；`.env` 不应提交或随代码分发。

执行 `python manage.py check_smtp` 检查当前服务配置、连接和认证。这条命令不发信。需要验收真实投递时，执行 `python manage.py check_smtp --send-test`，它只向配置的发件邮箱发送一封自测邮件。命令显示 SMTP 已受理后，在该邮箱的收件箱或垃圾邮件中查收「校园智办 · SMTP 投递自测」。再从真实站点提交一次注册发码或为已绑定邮箱的账号找回密码，检查实际收信和重置链接。

开发和测试可使用 `django.core.mail.backends.locmem.EmailBackend` 的进程内模拟邮箱。使用开发控制台或文件后端时，验证码和业务邮件转入进程内模拟邮箱。查看验证码仅在隔离测试进程中读取 `django.core.mail.outbox`。密码找回保留原有的开发控制台预览，生产环境须使用 SMTP。

排查明确拒绝时检查发件人授权、SMTP 账号、加密选项和配额。遇到未知结果时检查供应商侧记录，确认同一投递的结果后再交由 #65 决定重试。排查记录保留脱敏的状态、受理时间与可用的关联标识，避免记录验证码、重置链接、完整地址和 SMTP 响应正文。

## 迁移与回退

1. 按[运维说明](operations.md)备份，运行 `python manage.py migrate`。迁移 `accounts.0008` 仅新增注册验证码表。
2. 回退前暂停发码及注册核验，运行 `python manage.py migrate accounts 0007` 并恢复前一版本代码。已发验证码随表移除，已有账号和邮箱保留。再次升级时由申请人重新发码。

## 自测

`python manage.py test accounts.test_email_verification accounts.test_password_recovery notifications.test_mail_transport` 使用虚构地址、进程内模拟邮箱及模拟 SMTP 响应，验证验证码生命周期、业务投递、通知链接、偏好与未知结果处理。
