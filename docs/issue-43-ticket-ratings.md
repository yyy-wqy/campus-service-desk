# Issue #43：一次性服务评价与隐藏审计

## 实施决策

- 每单评价归属于该单服务，维修人员归属取已完成工单的最终处理人，提交时保存快照。转派前的维修人员不属于评价可见范围；不扩大现有工单列表、详情、照片或历史权限。
- 仅启用且审核通过的报修人可评价本人已完成工单；1至5星，评语选填，最多2000字。不评价不影响完成。
- 评价记录只能追加，不提供修改、删除接口；OneToOne数据库唯一约束防重复，数据库检查约束限制评分。共用工单写锁和事务，兼容SQLite锁重试。
- 隐藏通过独立的追加式记录实现，理由必填（最多1000字），保留管理员、时间。评分、原文不被改写，不提供恢复或改写审计接口。
- 普通详情只接收安全投影，隐藏后不传原文，即使管理员也需进入专用审计页查看。所有用户文本使用Django自动转义。
- 审计原文访问方式：已启用、审核通过的业务管理员访问 `GET /tickets/<pk>/rating/audit/`，响应禁止缓存；普通用户和维修人员均被拒绝。该页面不需要Django staff身份。

## 接口

- `POST /tickets/<pk>/rating/`：stars、comment（可选）、CSRF。
- `POST /tickets/<pk>/rating/hide/`：reason、CSRF，仅业务管理员。
- `GET /tickets/<pk>/rating/audit/`：仅业务管理员。
- 普通详情含评价表单、评分、可见评语及管理员隐藏入口。评价提交和隐藏接口拒绝额外字段及非POST方法。

## 验证命令

```powershell
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
.\.venv\Scripts\python.exe manage.py test tickets.test_ratings --noinput
.\.venv\Scripts\python.exe manage.py test --noinput
node --test tests/js/register.test.cjs
```

## 本地验证结果（2026-12-02）

- 独立 `.venv` 按 requirements.txt 安装依赖，新工作目录空数据库迁移全部成功。
- 新增评价测试8项通过，包含真实HTTP表单、CSRF、转派权限、隐藏原文、数据保留、数据库约束及双线程并发唯一。
- 全量Django测试364项通过（245秒），系统检查无问题；现有测试产生DATABASES覆盖提醒，不影响通过结果。
- JavaScript测试7项通过；迁移一致性与 `git diff --check` 通过。
- 自动测试使用合成数据，未执行人工浏览器验收；代码尚未提交或推送，需交叉审核者独立验收。
