# Issue #45 工单文字聊天

## 开发前决策

- 使用1秒短轮询，单次最多100条，游标按数据库消息ID递增；积压立即续取。兼容Django/SQLite，不引入WebSocket服务。
- 每条消息最多2000个Unicode字符；去除首尾空白后空消息拒绝。客户端为一次发送生成UUID，失败重试保留UUID；同工单、同发送人、同UUID至多一条，同UUID不同内容拒绝。
- 仅已分派工单的报修人与当前维修人员可读；管理员不参与聊天。每个轮询和发送请求重新查询账号启用、审核与维修资质。转派后新人员可读全部历史，旧人员立即失权；前端撤去历史并停用发送。
- 待处理、处理中、待报修人确认可发；取消待审沿用冻结规则，仅可读。完成、取消、不予受理仅可读（仍须具有参与者权限且曾分派）。消息不更新工单状态和维修版本。
- 消息使用追加式记录和PROTECT外键，不提供删除、撤回或修改接口。至少保留关闭后12个月；本版本不自动清理任何聊天。SQLite全库备份包含聊天及通知中心数据，日志清理不处理业务数据。
- 已合入#53（通知中心），新消息保存后在工单同一写事务内调用 `notifications.events.notify_chat_message(message)`。通知持久化失败则消息一起回滚，不使用 `transaction.on_commit`，不再创建第二套聊天通知事件。

## 通知接入与升级

唯一事件机制为 `notifications.NotificationEvent` 与 `Notification`，标识 `chat.chatmessage:<message_id>`。仅通知发送时另一参与者，通知摘要固定，不含聊天正文。重复消息请求直接返回原消息，重复适配器调用也不会重复通知或扩展原接收人。通知详情及跳转重新鉴权，旧维修人员保留通用提醒但不能经通知查看失权工单或聊天。

升级前备份数据库及附件，再运行 `python manage.py migrate`。`chat/0002_unify_chat_notifications` 依赖notifications/0001：将旧 `ChatNotificationEvent` 按原保存接收人补偿为统一通知，不能按升级时当前处理人重算；已存在的统一事件不扩展接收人、不重复投递，停用接收人不生成新投递。消息与评分不被修改，迁移成功后将旧事件表改名为 LegacyChatNotificationEvent，只保留原接收人与时间的历史归档，不再创建或消费归档事件；运行时仅有通知中心一条投递路径。补偿与归档改名同事务，异常回滚后可重新迁移。schema回退会恢复旧表及原归档行；已投递的统一通知不撤销，再升级按相同事件键去重。涉及完整业务数据回退仍应使用升级前备份。

`tools.validation.chat_upgrade` 使用全新隔离库实际演练从旧schema升级，覆盖转派后的旧接收人、已投递事件和停用接收人。旧消息若没有旧事件或统一事件，本次不额外群发历史通知。

## 普通HTTP兼容

普通HTTP内网域名中 `crypto.randomUUID()` 可能不存在。前端优先使用原生UUID，否则使用仍可用的 `crypto.getRandomValues()` 构造符合RFC4122的随机UUID v4，不退回Math.random。随机源不可用或生成异常时明确显示“发送未开始，草稿已保留”，不发送请求；网络失败后的重试继续使用原UUID。

## 验证

```powershell
# 在已安装 requirements.txt 的Python环境中运行
python manage.py test chat notifications --noinput
python manage.py test --noinput
python manage.py makemigrations --check --dry-run
node --test tests/js/register.test.cjs tests/js/chat-id.test.cjs
# 真实双会话验证：依赖 requirements-validation.txt 和本机Edge
python -m tools.validation.chat
python -m tools.validation.chat_upgrade
```

浏览器脚本只创建新的 `.runtime/validation/run-chat-*` 隔离数据库，默认拒绝覆盖已有数据库；恢复到同级新目录。`result.json` 记录环境、浏览器、40条双向端到端样本与P95，`chat.png` 为页面证据。可通过 `--browser-path` 指定其他Chromium浏览器路径。开发账号口令随机生成，仅存在于脚本进程，不写交付文档。

接口 `GET /chat/<ticket_id>/messages/?after=<id>` 返回消息、是否有后续分页及当前可发送状态；`POST` 仅接收content、client_id、CSRF。真实发送人由会话确定。相同UUID已成功提交的请求，在参与者仍有读取权限时可返回原消息作为确认，即使当前已冻结或终态也不新增消息；新的发送请求会被拒绝。

前端仅在原有会话仍有权限时渲染文字；拒绝访问或登录重定向后停止轮询、清空历史、禁用输入。请求失败保留草稿与消息UUID；重新点击发送安全重试。页面刷新会重新加载历史，未提交的草稿不写入浏览器持久化存储。

### 初版验证记录

- 2026-12-03：聊天测试12项通过；全量Django测试368项通过（不含仍独立审核的#43分支）；系统检查、迁移一致性检查通过。
- 现有JavaScript测试7项通过。全量测试中有既有DATABASES覆盖提醒，无测试失败。
- 随后合入主分支3004abf（#43评价），保留详情页聊天与评价两个入口及上下文；聊天、评价、转派合计35项回归测试通过，迁移一致性检查通过。
- Windows 11、Python 3.14、Django 5.2.18、Edge无头模式，本机回环HTTP且禁用后台计时节流：初版40条交替双向消息从点击发送到对方页面DOM可见，P95为1435.73ms，满足本环境95%≤3秒；最新联调样本见下文。未将接口响应时间当作端到端耗时。
- 浏览器实测通过：服务端提交成功但响应丢失后重试仅一条消息；脚本文字不执行；刷新历史完整；转派使原会话停轮询并清空历史；新人员可见旧历史；取消待审冻结、驳回恢复、正式确认完成后双方只读；停用账号已有会话清空历史。
- 将合成工单关闭时间及首条消息时间设为330天前，实际执行日志轮转、`create_backup`、`restore_backup`，在独立恢复进程确认42条消息、42条通知事件及当前人员权限完整，原维修人员仍被拒绝。无聊天清理任务，超过12个月也不自动删除。

### 审核修改后的联合验证

- 已补充真实HTTP收发接口联测，验证双方通知列表、通知跳转、重复发送、通知数据库失败回滚，以及实际转派后旧人员的通知详情/跳转/聊天全部被拒绝。
- 聊天、通知与既有迁移回退测试30项通过；JavaScript测试10项通过（包含普通HTTP UUID回退、1000个随机UUID唯一性与随机源失败）。旧数据升级演练通过，3条消息与3个统一事件保留，2条通知送达原启用接收人，无重复或错误扩展；schema回退保留原归档行，再升级不重复投递。
- 完成本轮修改后的全量Django测试393项通过（406.966秒），系统检查与迁移一致性检查通过，原有DATABASES覆盖提醒不影响结果。
- 真正非安全HTTP域名 `campus-chat.test` 映射本机，浏览器断言 `isSecureContext=false` 且原生 `crypto.randomUUID` 不存在，40条双向UI发送全部通过，P95为1032.15ms；随机源失败保留草稿、丢失响应重试、转派/冻结/终态、330天消息与统一通知备份恢复全部通过。样本见 [浏览器记录](validation/issue-45-chat-browser.json)，旧schema迁移证据见 [升级记录](validation/issue-45-chat-upgrade.json)。
- 端到端性能仅代表脚本记录的本机正常网络环境，部署环境须按同一标准复测。
- 交叉审核者：yyy-wqy，本轮修改需独立复审。
