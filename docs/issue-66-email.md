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

生产环境设置 `DJANGO_DEBUG=False`、`DJANGO_EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend`，配置 `DJANGO_DEFAULT_FROM_EMAIL`、`DJANGO_EMAIL_HOST`、`DJANGO_EMAIL_PORT` 和 SMTP 认证账号。根据部署方要求启用 587 STARTTLS（`DJANGO_EMAIL_USE_TLS=True`）或 465 隐式 TLS（`DJANGO_EMAIL_USE_SSL=True`），两者互斥。将 `DJANGO_EMAIL_HOST_PASSWORD` 放在服务的密钥管理或受限进程环境中，测试和生产使用独立凭据。配置示例见 [.env.example](../.env.example)。

开发和测试可使用 `django.core.mail.backends.locmem.EmailBackend` 的进程内模拟邮箱。使用开发控制台或文件后端时，验证码和业务邮件转入进程内模拟邮箱。查看验证码仅在隔离测试进程中读取 `django.core.mail.outbox`。密码找回保留原有的开发控制台预览，生产环境须使用 SMTP。

排查明确拒绝时检查发件人授权、SMTP 账号、加密选项和配额。遇到未知结果时检查供应商侧记录，确认同一投递的结果后再交由 #65 决定重试。排查记录保留脱敏的状态、受理时间与可用的关联标识，避免记录验证码、重置链接、完整地址和 SMTP 响应正文。

## 迁移与回退

1. 按[运维说明](operations.md)备份，运行 `python manage.py migrate`。迁移 `accounts.0008` 仅新增注册验证码表。
2. 回退前暂停发码及注册核验，运行 `python manage.py migrate accounts 0007` 并恢复前一版本代码。已发验证码随表移除，已有账号和邮箱保留。再次升级时由申请人重新发码。

## 自测

`python manage.py test accounts.test_email_verification accounts.test_password_recovery notifications.test_mail_transport` 使用虚构地址、进程内模拟邮箱及模拟 SMTP 响应，验证验证码生命周期、业务投递、通知链接、偏好与未知结果处理。
