# 备份、恢复和日志

## 日常备份

以下命令供部署负责人使用。先确认当前进程指向预期的部署数据库及附件目录，再使用运行应用的操作系统账号执行。开发阶段请按文末步骤在隔离验收库中演练。

```powershell
.\.venv\Scripts\python.exe manage.py backup_site
```

默认输出在 `.runtime/backups/YYYY-MM-DD/`，含 SQLite 数据库、`media/`、`private_documents/` 及记录文件大小和 SHA256 的清单。请使用专用备份和日志目录。Windows 会将这些目录及已有内容的访问权限限制为运行账号的 SID 和 SYSTEM，并读回权限验证。Linux 的专用目录使用 0700。备份和日志目录不得与附件目录重叠或通过 Web 服务器公开。

备份先取得 SQLite 写入保留锁，再通过另一只读连接调用 SQLite backup API，并复制附件。上传和处置服务先取得数据库写锁，因而不能在该窗口替换材料。备份和恢复均校验哈希、数据库完整性及外键，并按快照数据库的记录检查所有尚未处置的私有附件。附件缺失或内容不符时，新快照不会替换已有快照。请使用包含维修资质表的项目数据库。

每天保留一个成功快照，同一天额外执行替换当天快照，既有日期仍计入保留期。第 8 个成功备份日清理最早一天。运行结果追加到 `executions.jsonl`。失败时命令返回非零，日志记录失败类型。

`.backup.lock` 防止两个备份并发发布；进程异常退出后可能留下锁。处理前核对锁中 PID、当前进程及执行记录，确认没有备份运行，再手动移除该单个锁文件，禁止在运行中移除。备份期间短暂持有写锁，应安排在低峰时段。

## 每日计划

在部署环境中先查看计划：

```powershell
.\tools\install_backup_task.ps1 -DescribeOnly
```

在管理员 PowerShell 中注册（默认每天 Windows 本地时间03:00，可用 `-At '02:30'` 调整）：

```powershell
.\tools\install_backup_task.ps1
Get-ScheduledTask -TaskName CampusServiceDeskDailyBackup
Start-ScheduledTask -TaskName CampusServiceDeskDailyBackup
Get-ScheduledTaskInfo -TaskName CampusServiceDeskDailyBackup
```

脚本不覆盖同名任务，不保存密码；使用当前账号 S4U、有限权限，补跑错过的执行，并在失败后间隔10分钟最多重试3次。系统需允许该账号作为批处理作业登录；注册被拒绝时由机器管理员配置权限。检查 LastTaskResult 为0，并核对备份清单和 `executions.jsonl` 中的成功事件，不能只检查任务是否存在。

注册前确认任务的工作目录和数据路径对应计划备份的部署实例。运行环境若使用自定义数据位置，需为任务配置同样的环境变量。若项目移位或虚拟环境重建，检查任务中的程序路径及工作目录。

## 隔离恢复

```powershell
.\.venv\Scripts\python.exe manage.py restore_site --source '.runtime\backups\2026-11-27' --destination 'D:\campus-recovery\run-restored'
```

目标必须不存在；不覆盖当前库或已有恢复目录。工具先完整校验，再复制，并再次校验。恢复后在独立进程中配置 `DJANGO_DATABASE_PATH`、`DJANGO_MEDIA_ROOT`、`DJANGO_PRIVATE_DOCUMENT_ROOT` 指向恢复目录，使用新的运行目录，检查账号、审核材料、历史关联及材料访问权限后再决定切换应用。

## 日志

默认 `.runtime/logs/application-YYYY-MM-DD.jsonl` 和 `security-YYYY-MM-DD.jsonl`。记录时间、事件、级别、路由名称、响应状态、处理耗时及可用的用户ID；登录失败账号只记录 SHA256 标识。应用错误保留异常类型；不序列化异常消息、原始请求路径和查询参数、POST、密码、邮件链接或附件内容。写入失败在进程标准错误输出安全的 `log_write_failed` 事件，业务请求继续执行。

按日期写文件，仅清理超过90天的指定日志文件，90天边界仍保留；业务历史模型和附件不受日志清理影响。清理在新日期首次写日志时执行，不保证精确删除到期当天。监控需检查日志文件最近更新时间、进程标准错误及备份退出码。不得将控制台邮件后端用于对外部署，以免在服务终端输出重置链接。

## 重新执行验收

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-validation.txt
$env:VALIDATION_ROOT=Join-Path (Get-Location).Path '.runtime\validation\run-new'
.\.venv\Scripts\python.exe -m tools.validation.prepare
$env:DJANGO_SETTINGS_MODULE='tools.validation.settings'
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8765 --noreload --insecure
```

另一个终端执行（以上服务器仅供本机验收）：

```powershell
.\.venv\Scripts\python.exe -m tools.validation.load --root .runtime/validation/run-new
```

`browser-executables.json` 是浏览器标签到实际浏览器 exe 路径的映射。使用测试当天官方当前稳定主版本和前一主版本的 Chrome、Edge，各一个独立副本，不修改系统浏览器版本。测试脚本会记录真实版本，不将 Chromium 冒充 Chrome 或 Edge。浏览器用合成账号完成网页提交，支持重复执行时应新建验收目录并重新准备数据。

在停止对隔离库的请求后，设置同一 `VALIDATION_ROOT`，执行 `python -m tools.validation.restore_drill`。恢复演练验证哈希、材料、审核和工单历史、页面及权限，输出恢复记录。验收数据及随机测试密码均在忽略的私有运行目录；提交报告仅保留脱敏结果。

## P1升级与发布

1. 停止写入并使用 `python manage.py backup_site` 备份升级前数据库和私有附件，确认执行记录成功，保留原配置及可恢复副本。
2. 部署P1应用，使用应用运行账号执行 `python manage.py migrate`。迁移包含照片、转派、评价、聊天、通知、提醒记录；聊天旧事件补偿遵循原接收人快照，新事件仅进入统一通知中心。细节见各issue文档。
3. 在启动服务前执行 `python manage.py prepare_ticket_photo_storage`，校验私有照片目录权限；失败时先处理错误。数据库与私有目录需属于同一实例。
4. 以实际应用账号配置每日备份任务和 `tools/install_confirmation_reminder_task.ps1` 小时任务。先用 `-DescribeOnly` 核对路径，再注册；脚本不会继承应用服务进程的环境变量。通过 Django 运行的命令会读取项目根目录的 `.env`。调度环境应与应用使用一致的 `DJANGO_DATABASE_PATH`、`DJANGO_PRIVATE_DOCUMENT_ROOT`、`DJANGO_OPERATIONS_ROOT` 等变量。
5. 执行 `python manage.py send_confirmation_reminders` 手工补跑；每轮一次最多补发一条，后续间隔按实际发送时间至少48小时，最多三条。确认/退回/终态即时停止旧轮。运行失败返回非零并记录安全日志。
6. 启动后使用真实管理员与测试业务账号检查照片私有读取、转派后权限、聊天通知、确认/评价、统计和分页。检查每日及小时任务的 `LastTaskResult=0`、最近执行时间与应用日志。此处由部署负责人执行，开发验收不注册机器计划任务。

回退优先恢复到独立目录并校验数据库、附件哈希及权限后切换。不得用旧库覆盖现库来保留“部分新记录”，也不能只回退schema而忽略已新增业务及附件。完整数据回退使用升级前快照，明确快照之后的数据处置。

照片和聊天保留至可信关闭时间至少12个月，照片不自动清理；期满处置须明确政策和审计。日志90天轮转不得删除工单、照片元数据、聊天、评价、通知、提醒和审核历史。全部新增模型随SQLite一致性备份保存，照片在私有附件树中保存，恢复两者并核对关联及权限。

P1联合验收复现：在独立 `run-*` 目录设置 `VALIDATION_ROOT`，使用 `tools.validation.settings`。执行 `python -m tools.validation.p1` 完成联合流程和全模型恢复；此命令拒绝覆盖已存在数据库。四浏览器新增交互用 `python -m tools.validation.p1_browsers --executables <本机浏览器映射JSON>`；P0浏览器与聊天端到端按既有脚本执行。性能测试先准备独立库并启动本机服务，再运行 `python -m tools.validation.load --root <隔离根> --base <本机地址> --p1`，固定20会话300秒。保留原始CSV、并发记录和汇总，不提交包含随机账号口令的fixture.json。

## 登录后修改密码验收（AC-P0-21）

执行 `python manage.py test accounts.test_password_change`。用两个独立浏览器会话登录同一测试账号，改密前申请一条重置链接。改密后核对当前会话仍能查看个人信息，另一会话刷新时转到登录页，旧重置链接无效，只有新密码可以登录。

改密失败计数使用 Django 默认缓存，按账号独立统计。开发环境的本地内存缓存只在单进程内生效，重启会清空。多进程部署时需配置支持原子递增的共享缓存，并跨进程验证限流和 Retry-After。该功能不新增数据表。

## P2 联合验收复现

恢复脚本已适配 `0016_enable_default_auto_dispatch`：隔离副本降级后重新升级时，先核对迁移生成的默认开关，再追加记录恢复降级前的有效开关配置；原先没有配置的类别恢复为关闭。不能再用“升级后不存在任何开关记录”作为成功条件，也不能删掉迁移记录来满足断言。演练仍要求先清空待分派队列并关闭开关，只操作新建恢复副本。修复与复测记录见[三项问题修复与复测](quality-fix-20261231.md)。

快速复核本次提交的结果可执行 `python -m tools.validation.check_p2_evidence`。脚本从仓库内的脱敏样本核算各场景请求数、失败比例和 p95，并检查浏览器版本及恢复结果。以下步骤用于重新产生一轮数据。

使用 Python 3.12 安装 `requirements-validation.txt`。在项目根目录准备私有的 `.runtime/browsers.json`，四个键分别标记 Chrome 和 Edge 的当前及前一主版本，值为对应可执行文件的绝对路径。保持映射文件、浏览器副本、账号口令及数据库在忽略目录。注册脚本会自启仅监听回环地址的服务，与测试进程共享模拟邮箱，无需单独启动服务器。每轮使用新的目录，禁止指向工作库。

```powershell
$env:DJANGO_SETTINGS_MODULE = 'tools.validation.settings'
$env:DJANGO_ALLOWED_HOSTS = '127.0.0.1,localhost,testserver'
$env:PYTHONUTF8 = '1'
$run = Get-Date -Format 'yyyyMMdd-HHmmss'
$env:VALIDATION_ROOT = Join-Path $PWD ".runtime/run-$run-ui"
python -m tools.validation.browsers --executables .runtime/browsers.json
if ($LASTEXITCODE -ne 0) { throw '浏览器验收未通过' }
python -m tools.validation.p2_recovery
$env:VALIDATION_ROOT = Join-Path $PWD ".runtime/run-$run-p1"
python -m tools.validation.p1
$env:VALIDATION_ROOT = Join-Path $PWD ".runtime/run-$run-p1-ui"
python -m tools.validation.p1_browsers --executables .runtime/browsers.json
$copies = Get-Content .runtime/browsers.json -Raw | ConvertFrom-Json
foreach ($browser in $copies.PSObject.Properties) {
    $env:VALIDATION_ROOT = Join-Path $PWD ".runtime/run-$run-chat-$($browser.Name)"
    python -m tools.validation.chat --browser-path $browser.Value
    if ($LASTEXITCODE -ne 0) { throw $browser.Name }
}
$env:VALIDATION_ROOT = Join-Path $PWD ".runtime/run-$run-load"
python -m tools.validation.p2_load
Remove-Item Env:DJANGO_SETTINGS_MODULE, Env:VALIDATION_ROOT
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test --noinput
node --test tests/js/*.cjs
```

请用独立终端运行。Windows 旧版浏览器若无法创建配置，可将当前终端的 `TEMP` 与 `TMP` 指向执行账号可写的独立临时目录。P1 表单脚本使用本机 8776 端口。不要使用 Python 优化模式，验收脚本依赖断言。输出包括浏览器检查点、逐消息延迟、逐请求 CSV 和恢复记录。发布证据时剔除用户名、机器路径、口令、验证码、收件地址和业务原文。结果见[任务 44 验收报告](issue-70-p2-acceptance.md)。

## P2 报修验收与部署准备

1. 部署前暂停写入和后台作业，保留同一时点的旧版代码、数据库、媒体、私有附件及配置。用 `backup_site` 备份并在隔离目录验证恢复。使用正式运行账号安装 `requirements.txt`，执行 `python manage.py migrate`、`python manage.py prepare_ticket_photo_storage` 和 `python manage.py check --deploy`，逐项处理部署警告。
2. 核对管理员的维修材料审核权限、部门成员和类别规则。先以授权测试账号验证名单、注册验证码、密码找回、工单、转派后的撤权及汇总 CSV。确认业务事件只产生站内通知并可在通知中心按权限查看，再确认迁移后的自动派单开关符合预期：有效管理员存在时，启用、有规则、有启用中的建议部门且尚无开关历史的类别默认开启，管理员主动关闭的类别保持关闭。业务邮件通知已移除，不再配置业务邮件开关、用户业务邮件偏好或外部发送提供方。
3. 核对备份、确认提醒、派单、自动派单和统计文件清理的运行账号、路径、频率及失败告警。每小时执行 `python manage.py cleanup_statistics_exports`，到期拒绝下载并清理内容、保留审计。业务邮件投递队列及 `send_notification_deliveries` 定时任务已移除，部署环境不应再注册该任务；从旧版本升级时按[移除业务邮件通知](#移除业务邮件通知)先停止并移除旧任务。逐个核对最近一次结果。
4. 回退时关闭自动派单、停止新入队和定时任务。只回退 0016 到 0015 前必须先保留各类别开关的关闭记录，再执行迁移回退；逆向迁移不会自动关闭仍开启的类别。通过正常分派或取消流程清空待分派队列，仍有无处理人的待处理记录时不可恢复旧约束。暂停写入，保存当前快照。优先在独立目录恢复配套旧版快照，核查快照后新增工单、名单与附件的处置方案，再切换服务。任务 44 脚本的降级步骤只允许在新建演练副本执行，不能用于生产数据保留。

按[任务 35 资源说明](issue-59-p2-baseline.md#外部资源及应用边界)区分开发验证与正式启用。使用合成名单、模拟资质材料和测试邮箱。业务消息只验证站内通知的生成、权限、已读和重复事件处理；账号邮件只验证注册验证码和密码找回的模板、验证码生命周期、SMTP 受理结果与实际收信。开发机不注册业务邮件投递计划任务，不备份个人文件。业务邮件的历史实现见[任务38投递说明](issue-65-notification-delivery.md)；账号邮件和 SMTP 配置见[任务40账号邮件说明](issue-66-email.md)。


正式导入名单前核实学院授权、维护人、访问范围和保留期限。仅授权管理员可导入。SMTP 由部署负责人单独配置测试与正式凭据、发信地址、加密方式和配额。凭据和真实名单不得提交到仓库。记录脱敏投递结果与失败原因。账号邮件异常时排查 SMTP 配置和发送配额，禁止绕过注册验证或重放失效验证码。

学院学生名单由管理员在“事务管理 → 学院学生名单”（`/accounts/student-roster/`）维护：下载最新 Excel 模板、导入并查看逐行错误、手工增改、停用/恢复和查看注册状态。错误行不覆盖已有有效名单；仅管理员可查看或下载。学生注册先核对有效名单的学号、姓名和注册状态，再按预留邮箱优先、自填邮箱兜底获取 #66 验证码；名单修改不会自动重绑已有账号。冒用或异常通过名单详情的“登记异常/冒用”人工复核并记录，可同时停用关联学生账号。实现、模板和回退步骤见[任务43学院名单说明](issue-67-student-roster.md)。升级前备份并执行 `python manage.py migrate`（`accounts.0009` 仅新增表）；回退前暂停名单和注册，执行 `python manage.py migrate accounts 0008` 会删除名单与审计数据。部署须安装更新后的 `requirements.txt`（新增 `openpyxl==3.1.5`）。演示只用虚构名单，真实名单授权和有效期限由学院确认后再导入。

自动派单默认对所有符合条件的启用类别开启。`tickets.0016_enable_default_auto_dispatch` 只为已有且启用、仍使用默认名称和默认建议部门的标准类别补齐缺失规则（不限于「其他故障」），不重建已改名或缺失的类别、部门；并在库中已有已批准且启用的管理员时，为启用、有规则、有启用中的建议部门且尚无开关历史的类别开启自动派单；管理员已有的开关（包括主动关闭）保持不变。全新数据库迁移时还没有管理员，先由项目维护者创建有效管理员，再执行 `python manage.py seed_fault_categories --enable-auto-dispatch` 开启尚未配置且满足条件的类别。升级后先运行 `python manage.py dispatch_tickets --dry-run` 预览，再按需在「工单管理 → 自动派单」关闭或重新开启类别；部署环境定期运行 `python manage.py dispatch_tickets`。接管、异常处理、定时任务和回退步骤见[任务 42 操作说明](issue-64-auto-dispatch.md)。按 #60 先迁移队列约束，回退队列约束前停止入队并处理待分派记录。#70 在隔离环境验证附件、权限、数据归属和版本回退，生产部署检查与模拟验收分别留证。

### 移除业务邮件通知

升级前停止并移除旧的业务邮件投递定时任务（例如 `send_notification_deliveries`），并备份数据库，再运行 `python manage.py migrate`。`notifications.0005` 移除业务邮件偏好、投递队列及尝试记录三张表，历史站内通知和账号邮件相关数据保留。旧的 `DJANGO_NOTIFICATION_EMAIL_*` 和 `DJANGO_NOTIFICATION_PORTAL_ORIGIN` 环境变量可删除。回退迁移只能重建空表，恢复历史业务邮件记录需要备份。
