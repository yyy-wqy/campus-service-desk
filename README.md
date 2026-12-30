# 校园智办

校园智办是一个面向校园设施报修的服务工单平台。学生和教师提交问题，管理员受理并分派，维修人员记录处理过程，最后由报修人确认结果。项目希望让报修从“发出消息等回复”变成有责任人、有进度、可追溯的服务流程。

第一版聚焦**宿舍楼与教学楼设施报修**，采用 Django 开发。项目仍在迭代，功能交付情况请查看 [Issues](https://github.com/yyy-wqy/campus-service-desk/issues) 和 [Pull Requests](https://github.com/yyy-wqy/campus-service-desk/pulls)。

## P2 交付与验收

P2 增加学院名单和学生邮箱核验、维修资质人工审核、部门协作、人员推荐、可接管的自动派单与统计汇总导出。自动派单默认对所有符合条件的启用类别开启，管理员可按类别关闭或人工接管；业务消息通过站内通知提供，邮件仅用于验证码和密码找回。

查看[分角色使用手册](docs/p2-user-guide.md)、[部署及复现步骤](docs/operations.md#p2-联合验收复现)和[任务 44 联合验收报告](docs/issue-70-p2-acceptance.md)。本地模拟邮箱不能向真实地址发送验证码，正式开放注册前需配置名单和邮件服务。

## 功能概览

以下是项目第一版的功能范围，具体交付进度见 GitHub Issues。

| 模块 | 功能 |
| --- | --- |
| 账号与身份 | 学生、教师、维修人员注册；账号密码登录；个人资料、密码找回；管理员审核教师及维修人员身份与资质。登录时无需选择角色。 |
| 地点与分类 | 维护宿舍楼、教学楼、公共区域和故障类别；根据角色、住宿信息及地点限制可提交的报修范围。 |
| 报修工单 | 填写地点、故障描述等信息；生成工单编号；查看本人或负责的工单、进度和历史。 |
| 受理与维修 | 管理员受理、设置优先级和分派；维修人员更新进度并提交结果；报修人确认解决或退回继续处理。 |
| 协作与反馈 | 取消申请、工单转派、现场照片、工单内文字沟通、服务评价与站内通知。 |
| 管理与统计 | 用户审核、基础资料管理、工单管理，以及按状态、地点和类别查看统计概览。 |

核心流程：

```text
提交报修 → 管理员受理与分派 → 维修人员处理 → 报修人确认 → 工单完成
                                  ↑             │
                                  └── 未解决 ────┘
```

工单的关键变化会记录在历史中。维修人员提交结果后，只有报修人确认解决，工单才算完成。

## 用户角色

| 角色 | 主要操作 | 工单可见范围 |
| --- | --- | --- |
| 学生 | 提交本人宿舍及教学楼的普通设施报修，查看进度并确认结果 | 本人提交的工单 |
| 教师 | 提交教学楼普通设施和教师专用设备报修，查看进度并确认结果 | 本人提交的工单 |
| 维修人员 | 查看分派任务、更新进度、提交维修结果 | 当前分派给自己的工单 |
| 管理员 | 审核身份、维护基础资料、受理和分派工单、管理取消申请 | 全部工单 |

学生、教师和维修人员在注册时选择身份；管理员账号由项目维护者创建。业务权限由服务端依据真实账号角色及工单归属判断。

## 技术栈

- 后端：Python 3.12、Django 5.2
- 页面：Django Templates、CSS、原生 JavaScript
- 数据库：SQLite（本地开发）
- 测试：Django 测试框架、Node.js 内置测试运行器

## 快速开始

需要 Python 3.12。以下命令以 Windows PowerShell 为例：

```powershell
git clone https://github.com/yyy-wqy/campus-service-desk.git
cd campus-service-desk
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

打开 <http://127.0.0.1:8000/>。如果 PowerShell 不允许激活虚拟环境，可将后续命令中的 `python` 换成 `.\.venv\Scripts\python.exe`。

全新数据库首次迁移时还没有管理员，因此不会提前创建自动派单开关。由项目维护者先创建已批准且启用的管理员，再运行 `python manage.py seed_fault_categories --enable-auto-dispatch`，即可为尚无开关、有规则且有启用中的建议部门的启用类别开启自动派单。已有有效管理员时，升级迁移会自动完成这一步，但不会为缺少或停用建议部门的类别开启。

macOS / Linux 使用 `source .venv/bin/activate` 激活虚拟环境，其余命令相同。

项目读取进程环境变量及项目根目录下的 `.env`，进程环境变量优先。[.env.example](.env.example) 列出了可配置项。部署前须设置独立密钥、关闭调试模式，并配置数据库、邮件及附件存储。需要在服务器上真实发信时，按 [SMTP 部署与排查](docs/issue-66-email.md#smtp-部署与排查) 运行 `python manage.py configure_qq_smtp` 或手工配置，并用 `python manage.py check_smtp` 核验。

## 项目结构

```text
accounts/    账号、认证与身份审核
locations/   楼栋、地点与故障类别
tickets/     报修工单、权限与处理流程
chat/        工单内沟通
core/        首页与公共页面
config/      Django 项目配置
templates/   页面模板
static/      CSS 与 JavaScript
docs/        需求与设计文档
```

## 测试

```powershell
python manage.py check
python manage.py test --noinput
node --test tests/js/*.cjs
```

数据库结构更新后运行 `python manage.py migrate`。提交代码前可执行 `python manage.py makemigrations --check --dry-run` 检查是否遗漏迁移文件。

## 备份、日志和交付验收

开发验收使用独立数据库和合成附件，复现步骤与结果见 [运维说明](docs/operations.md#重新执行验收) 和 [Issue #25 验收记录](docs/issue-25-validation.md)。

部署负责人可在选定的部署环境中按 [每日计划说明](docs/operations.md#每日计划) 配置自动备份。


## V1.0 P1交付

本轮纳入照片、工单聊天、管理员转派、一次性评价及隐藏审计、站内通知、48小时待确认提醒、快照统计、组合筛选与分页。完整范围与证据见 [P1联合验收记录](docs/issue-49-p1-acceptance.md)，正式需求见 [软件需求规格说明书](docs/校园智办_软件需求规格说明书_V1.0.md) 和 [需求决策](docs/需求决策与待统一事项.md)。旧版Word设计稿作为历史材料保留。

升级执行迁移、准备照片私有权限并启用小时提醒及每日备份计划；步骤和发布限制见 [运维说明](docs/operations.md#p1升级与发布)。本地验收通过不代表部署环境的计划任务已启用。
