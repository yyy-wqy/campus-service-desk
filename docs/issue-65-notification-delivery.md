# 任务38（Issue #65）站内通知与邮件投递管理

> 历史实现记录。业务邮件通知已移除，本文的投递命令、配置和接口不再适用。当前业务消息使用站内通知，邮件仅用于验证码和密码找回。升级步骤见 [运维说明](operations.md#移除业务邮件通知)。

依据 [#59 需求基线](issue-59-p2-baseline.md)的 FR-P2-NTF-001、AC-P2-06 与[五阶段任务清单](p2-issue-plan.md)。本任务交付普通业务邮件的投递意图、去重、状态、回执关联和有限重试；真实 SMTP 适配、注册验证码与密码找回邮件由任务40（#66）实现。开发验收只使用模拟发送方，不代表真实送达。

## 范围与边界

- 保留既有站内通知、未读计数、权限复核和通知详情；站内通知继续与业务事务一起提交或回滚。
- 新增普通业务邮件开关 `NOTIFICATION_EMAIL_ENABLED`，默认关闭。关闭时发送任务拒绝执行，已登记的意图不发送、不丢弃；重新开启后继续扫描。
- 用户可在“通知中心 → 邮件通知设置”（`/notifications/preferences/`）关闭或重新开启普通业务邮件。关闭后仍保留站内通知。注册验证和密码找回邮件不走本任务偏好，由 #66 独立限流和处理。
- 普通业务通知只携带通用事件说明和需登录的站内入口。`DeliveryRequest` 不含工单标题、描述、聊天正文、私有材料、联系方式或凭据；投递记录也不保存收件地址或邮件正文。

## 与 #66 共用的投递接口

实现位于 `notifications/contracts.py`，替代 #72 历史版本中尚需修订的示例；#66 直接从通知应用复用，不再复制第二份契约文件。

```python
from notifications.contracts import (
    DeliveryKey, DeliveryRequest, DeliveryResult, DeliveryStatus,
    NotificationProvider, VerifiedDeliveryLookup,
)
```

- `DeliveryKey(event_id, recipient_id, channel)`：逻辑投递身份。同一事件、原接收人和渠道唯一；重放不得扩大接收人。
- `DeliveryStatus`：`accepted`（服务商已受理）、`delivered`（有送达证据）、`retryable_failure`（明确未接受的临时失败）、`permanent_failure`、`unknown`（结果未知）。
- `DeliveryResult`：包含上述状态、可选的服务商引用、建议重试时间和稳定的失败代码。`repr` 隐藏收件地址；`matches_receipt` 只接受逻辑键与服务商引用同时匹配的回执。`reconcile_lookup` 只接受可信查询：未知结果可被确认成临时拒绝并保留建议重试时间；已受理/已送达不会被旧查询降为可重试；证据不足时保持原状态。
- `NotificationProvider`：`send(request)` 必须保留逻辑键，区分受理与送达；`lookup(delivery)` 必须核对原服务商账号和逻辑键，无法唯一确认时返回 `None`。明确承诺幂等重放的适配器可设置 `idempotent_retry_supported = True`。
- 发送方通过 `NOTIFICATION_EMAIL_PROVIDER` 配置为可导入类路径，实例须提供 `send`（以及用于查询的 `lookup`）。任务 38 提供 `notifications.providers.SimulatedNotificationProvider` 仅用于开发/验收，它只返回带 `sim-` 前缀的“已受理”，不能证明真实送达。
- 回执由适配器完成认证后调用 `notifications.delivery.apply_delivery_receipt(receipt)`。标识或服务商引用不匹配会抛出 `DeliveryReceiptMismatch` 且不修改任何记录；重复回执幂等。可用 `reconcile_delivery(delivery_id, provider)` 主动应用一次可信查询。

## 持久化与状态

新增 `notifications/0003_notificationpreference_notificationdelivery.py` 和 `0004_notificationdeliveryattempt.py`：

- `NotificationPreference`：每个用户一条普通业务邮件偏好，默认开启。
- `NotificationDelivery`：事件、原接收人、渠道唯一，保存 `status`、`attempts`、首次/最近尝试时间、下次重试时间、到期时间、失败代码、人工核对标记和服务商引用。状态包括 `pending`、`sending`、`accepted`、`delivered`、`retryable_failure`、`permanent_failure`、`unknown`、`suppressed`。
- `NotificationDeliveryAttempt`：每次领取发送时记录一次真实尝试时间，供每收件人小时/日配额计数；失败重试同样占用额度。
- 业务写入（如 `TicketHistory`、审核记录、确认提醒）调用现有 `notifications.services.deliver()` 时，站内事件、站内通知和邮件意图在同一事务登记。事务回滚不会留下任何意图，因而不可能发信。
- 发送任务按创建时间先进先出选择到期的少量记录，避免新通知以空的重试时间永久插队，耗尽额度后才轮到受限旧通知。领取在短事务内复核并完成（`sending`），同时写入一次尝试记录占用配额；事务结束后才调用发送方。发送方 I/O 不持有工单事务锁；领取状态用条件更新防止并发重复发送。
- 进程在领取后异常退出时，超时（默认 5 分钟）的 `sending` 记录会恢复为 `unknown`，再尝试可信查询；不能确认时进入人工核对，不盲目重发。
- 发送前在领取事务内复核：渠道开关、当前邮箱绑定与格式、账号启用及有效审核状态、用户退订偏好、站内通知存在性和当前对象访问权限。工单已转派给他人时，旧处理人的通知不会发信，用 `permission_lost` 记录；站内提醒仍按其原有规则保留。

## 去重、重试与配额

- 去重身份是“事件 + 原接收人 + 渠道”。重复业务回调不会新增接收人或第二封邮件；数据库唯一约束兜底。
- 明确临时失败（`retryable_failure`）最多重试 3 次，间隔 1、5、30 分钟；有明确 `Retry-After` 时取两者较晚时间。首次尝试起 24 小时到期，超时不再重试。
- 永久拒绝不自动重试。`accepted` 只表示服务商受理，不当作送达；缺少服务商编号时仍保持已受理，只有可信查询才能补录编号或确认送达。
- `unknown` 优先调用适配器查询。查询不可用、结果模糊或服务商不支持去重时，记录为结果未知并标记人工核对，不自动重发；只有适配器明确声明幂等重放时才用同一逻辑键有限重试。
- 回执只能把未知/已受理等状态推进到已受理、已送达或永久失败；已送达不会被旧回执或旧查询降级。回执错配不会影响其他投递。
- 普通业务邮件应用侧上限为每收件人每小时 5 条、每日 20 条，按实际发送尝试计数；重试和当前记录此前的尝试都计入，本次领取在发送前占用一次额度。超限进入受限队列，记录 `rate_limited` 和下次可尝试时间。从未实际尝试的通知不提前启动 24 小时到期计时，待额度释放后按创建时间公平发送；首次真实尝试后的重试窗口到期仍无法完成时才记录失败并转人工。正式额度按应用与供应方的较小值执行。
- 失败原因只保存经过限定的稳定代码（如 `preference_disabled`、`permission_lost`、`provider_exception`、`result_unknown`、`retry_exhausted`、`rate_limit_expired`），不保存邮件正文、验证码或服务商原始响应。

## 运行与检查

```powershell
python manage.py migrate
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py send_notification_deliveries
```

部署负责人可按重试间隔在部署环境中配置周期任务执行 `send_notification_deliveries`；开发机不注册计划任务。可使用 `tools/install_notification_delivery_task.ps1` 在部署机注册每 1 分钟扫描任务，先用 `-DescribeOnly` 核对路径，且任务环境须明确配置 `DJANGO_DATABASE_PATH`、`DJANGO_OPERATIONS_ROOT` 等变量。执行前需配置 `DJANGO_NOTIFICATION_EMAIL_ENABLED=True` 和任务 40 提供的 `DJANGO_NOTIFICATION_EMAIL_PROVIDER`，并确认任务环境与 Web 进程一致。命令只输出数量和状态，不输出收件地址、正文或凭据。

升级前先备份数据库，再执行迁移。迁移只新增表和索引，不修改既有通知与历史。回退前关闭邮件任务并备份；若确定删除新表，可执行 `python manage.py migrate notifications 0002`，这会丢弃投递记录与用户偏好，但不删除既有站内通知、事件和业务历史。上线前先关闭通道、排查配置与未知投递，禁止用重放绕过注册验证。

## 验收与证据

本任务的自动化测试位于 `notifications/test_contracts.py`、`notifications/test_delivery.py`，并保留既有 `notifications` 测试。主要覆盖：

- 逻辑键去重、回滚无意图、提交后即使未在进程内发送仍可由任务扫描；提交失败与进程退出后的恢复。
- 发送方在领取事务提交后调用；发送前复核偏好、邮箱、账号与对象权限。
- 首次结果未知、可信查询确认临时拒绝并保留建议重试时间、查询不可用进入人工核对、显式幂等重放同一逻辑键。
- 重试 1/5/30 分钟与三次上限、`Retry-After`、24 小时到期、每收件人小时/日配额延迟恢复。
- 持续新增通知时受限旧通知不被插队饿死；从未尝试的受限通知不提前到期；重试实际调用同样受小时/日配额限制。
- 已受理/已送达不被旧查询或回执降级；回执错配只影响自身；站内通知与工单状态不受邮件失败影响。
- 通用模板不含业务私密内容；邮件偏好页面与发送命令行为。

当前验证命令：

```powershell
python manage.py test notifications --noinput
python manage.py test --noinput
node --test tests/js/*.cjs
```

2026-12-24 审核修改并合并当前 main 后，在可写临时目录的本地环境执行 `python manage.py test --noinput`，472 项全部通过；`node --test tests/js/*.cjs` 15 项通过；`manage.py check` 无问题，`makemigrations --check --dry-run` 无遗漏。另在隔离临时库完成 `migrate notifications 0002 → 0004 → 0002` 的升级和回退演练，迁移依赖、建表和逆向删除均成功，演练库随后删除。测试使用独立的 Django 测试库和进程内模拟发送方。未配置真实 SMTP、未注册系统计划任务，真实投递证据由 #66/#70 补充。与 #60 待分派队列的接入不需要新接口：队列受理或分派仍调用既有业务写入，站内事件登记后会自动生成邮件意图。
