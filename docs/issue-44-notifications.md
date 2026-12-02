# 任务29（Issue #44）持久化站内通知

依据需求说明书 V1.0 §3.14 FR-NTF-002、AC-P1-07，以及2026-12-02需求提出者确认的接收人与受限账号规则。

## 接收人矩阵

| 来源事件 | 接收人 | 去重标识 |
| --- | --- | --- |
| 教师审核结果 | 申请人 | TeacherReview模型标签与主键 |
| 维修人员审核结果（含补件） | 申请人 | MaintenanceReview模型标签与主键 |
| 工单受理 | 报修人 | TicketHistory主键 |
| 工单分派 | 当前维修人员 | TicketHistory主键 |
| 转派 | 报修人、新旧维修人员 | TicketHistory主键 |
| 维修进度、维修结果 | 报修人 | TicketHistory主键 |
| 反馈未解决 | 当前维修人员 | TicketHistory主键 |
| 取消申请 | 启用且审核通过的业务管理员、当前维修人员 | TicketHistory主键 |
| 取消审核结果 | 报修人、当前维修人员 | TicketHistory主键 |
| 新聊天消息 | 另一参与者 | 消息模型标签与主键 |

操作人不通知自己，停用账号不接收新通知。首次投递冻结接收人集合，重复回调不会按后来处理人重新扩展旧事件。摘要只包含固定事件提示，不保存姓名、位置、联系方式、工单描述、申请原因或聊天正文。转派的旧维修人员仍可看到本人收到的通用提醒，但不能查看通知详情或跳转原工单。

## 页面与权限

- `/notifications/`：本人通知，分页、全部/未读筛选。
- `GET /notifications/unread-count/`：本人未读数；公共导航同步显示数量。
- `GET /notifications/<id>/`：本人通知详情，并重新验证关联工单权限。
- `GET /notifications/<id>/open/`：再次验证当前权限后跳转固定业务路由，不接受自定义跳转地址。
- `POST /notifications/<id>/read/`：CSRF保护，幂等标记本人通知已读；GET不修改已读或工单状态。

启用、角色及审核状态有效的待审核/待补充/未通过账号可登录受限区域查看本人通知；其工单、审核管理等业务门禁保持原规则。维修待提交/待补件仍保留原资质页面登录引导；其他受限登录忽略业务next参数，进入通知中心。停用账号、异常角色或异常审核状态禁止访问。通知详情中的审核说明仅展示本人当前状态并进行HTML转义。

## 事务与失败处理

`TicketHistory.save()`、`TeacherReview.save()`、`MaintenanceReview.save()` 将业务来源记录与通知发布放在同一事务内，业务服务原有外层事务继续涵盖完整操作。没有提交前异步投递或丢失回调窗口；通知持久化失败时整个业务操作失败并回滚，修复故障后重试原业务请求即可补偿，不返回业务成功提示。

`NotificationEvent.event_key` 全局唯一，`Notification(event, recipient)` 数据库唯一；并发回调对SQLite短暂锁冲突有限重试。事件及接收人同事务写入，回滚无幽灵通知，重试不重复。运行日志记录 `notification_persist_failed` 和 `notification_event_key`，不记录业务正文。既有升级前历史不会自动群发通知。

## 任务30聊天接入契约

真实聊天模块目前仍是骨架，通知任务不代做聊天收发功能。任务30在持有工单事务锁、完成消息保存后，在同一写事务中调用：

```python
from notifications.events import notify_chat_message

# message为chat应用内已持久化模型，提供pk、ticket_id、sender_id。
# 与消息创建同事务，不能放在transaction.on_commit中。
notify_chat_message(message)
```

适配器重新读取消息与当前处理人，检查真实发送人权限，只通知另一参与者，不读取消息正文。重复调用幂等。事务必须覆盖消息创建和通知；任务30应继续执行发送状态校验、消息长度/重复发送等自身规则。

契约测试使用隔离的临时聊天模型验证实际保存、双方通知、去重及回滚；这不替代任务30正式消息接口与通知中心的联合验收。待真实接口合入后，由 #45、#49 完成该项联调。

## 升级与验证

先备份数据库及附件，再运行 `python manage.py migrate`，新增notifications/0001，不向旧账号或旧历史自动发送通知。通知表随现有SQLite完整备份恢复，通知不是运行日志，不随日志轮转清除。

```powershell
python manage.py test notifications --noinput
python manage.py test --noinput
python manage.py check
python manage.py makemigrations --check --dry-run
node --test tests/js/register.test.cjs
```

覆盖真实受理、分派、转派、维修、取消、教师审核流程，以及维修审核、聊天适配器、事务故障及回滚、重复并发回调、重登持久化、对象越权、转派后失权、停用账号与CSRF。待确认定时提醒由任务31负责，本任务不发送短信、邮件或微信通知。
