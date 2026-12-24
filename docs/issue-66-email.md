# #66 邮箱验证码与邮件服务

## 注册验证与密码找回

- #67 核实名单状态、学号、姓名和目标邮箱后调用 `accounts.email_verification.request_registration_code(student_number=..., name=..., email=...)`。先在数据库登记发码，再提交邮件。此调用应位于名单读取和写入事务之外。
- 验证码为六位数字，可包含前导零。发码后五分钟内有效，同一学号 60 秒后才可重发，改用其他邮箱也受该间隔限制。重发替换旧码，错误五次或成功使用后失效。数据库仅保存绑定和验证码的带密钥摘要。
- 结果包含 `status` 和 `resend_at`。没有状态表示冷却期未结束。明确拒绝会停用本轮码。结果未知时保留本轮码，若邮件到达且验证码仍有效，用户可继续验证。服务不在后台重发验证码。
- 提交注册时，在创建账号的同一事务中复核名单及邮箱并调用 `consume_registration_code(..., code=...)`。返回失败时让事务正常结束，以提交错误次数。验证成功后若建号失败，应回滚整个事务。未接入名单流程前，验证码服务只供应用内部调用。
- 密码找回复用同一邮件传输服务，保留既有账号限流、模板和统一响应。失败日志仅记录状态类别。

## 与 #65 联验

- 由 #65 确认事件、接收人、邮件偏好及发送权限后，在工单事务外调用 `notifications.mail_transport.send_business_mail`。传入已复核的 `destination`、来自部署配置的绝对通知中心地址 `portal_url` 和模板键。模板键为 `review`、`assigned`、`result` 和 `confirmation_reminder`，邮件仅包含事件类别和通知中心地址。
- 将服务返回的 `status`、`provider_reference` 和 `retry_after` 与 #65 已保存的投递标识关联。SMTP 成功返回 `accepted` 且没有可查询的服务商编号。明确临时拒绝和永久拒绝分别对应 `retryable_failure` 和 `permanent_failure`。发送过程中连接中断或超时返回 `unknown`，由投递层保留状态并等待证据。模拟发送返回 `simulated`，单独记录。
- 原生 SMTP 不提供按投递查询。如果供应商另有查询接口，由配置了该供应商账号的客户端提供 `query(account, attempt_key)`，将验证过的查询响应转换成 `ProviderEvidence`。查询必须按原发信账号和原尝试标识执行。只有唯一匹配且带编号的结果可补录编号。仅对结果未知的原尝试，查询确认临时拒绝后才可返回可重试及建议时间。不可用、错配或歧义时继续保留原状态。
- 回执在供应商客户端完成真实性验证后，再用 `receipt_matches` 核对账号、原尝试标识和已知编号。SMTP 受理及未经关联的回执均不能用于确认送达。
- #65 的数据库、邮件开关、偏好、作业和有限重试由其任务实现。本 PR 以模拟 SMTP 和查询接口验证 #66。真实送达以及接入 #65 模型后的业务联验各自记录。

## SMTP 部署与排查

生产环境设置 `DJANGO_DEBUG=False`、`DJANGO_EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend`，配置 `DJANGO_DEFAULT_FROM_EMAIL`、`DJANGO_EMAIL_HOST`、`DJANGO_EMAIL_PORT` 和 SMTP 认证账号。根据部署方要求启用 587 STARTTLS（`DJANGO_EMAIL_USE_TLS=True`）或 465 隐式 TLS（`DJANGO_EMAIL_USE_SSL=True`），两者互斥。将 `DJANGO_EMAIL_HOST_PASSWORD` 放在服务的密钥管理或受限进程环境中，测试和生产使用独立凭据。配置示例见 [.env.example](../.env.example)。

开发和测试可使用 `django.core.mail.backends.locmem.EmailBackend` 的进程内模拟邮箱。使用开发控制台或文件后端时，验证码和业务邮件转入进程内模拟邮箱。查看验证码仅在隔离测试进程中读取 `django.core.mail.outbox`。密码找回保留原有的开发控制台预览，生产环境须使用 SMTP。

排查明确拒绝时检查发件人授权、SMTP 账号、加密选项和配额。遇到未知结果时检查供应商侧记录，确认同一投递的结果后再交由 #65 决定重试。排查记录保留脱敏的状态、受理时间与可用的关联标识，避免记录验证码、重置链接、完整地址和 SMTP 响应正文。

## 迁移与回退

1. 按[运维说明](operations.md)备份，运行 `python manage.py migrate`。迁移 `accounts.0008` 仅新增注册验证码表。
2. 回退前暂停发码及注册核验，运行 `python manage.py migrate accounts 0007` 并恢复前一版本代码。已发验证码随表移除，已有账号和邮箱保留。再次升级时由申请人重新发码。

## 自测

`python manage.py test accounts.test_email_verification accounts.test_password_recovery notifications.test_mail_transport` 使用虚构地址、进程内模拟邮箱及模拟 SMTP/供应商响应，验证过期、并发与频率、重发、绑定、错误次数、重放、发送失败、接受和送达状态区别、查询不可用、回执错配及可信临时拒绝。
