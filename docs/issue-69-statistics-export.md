# 任务 41 · 维修统计汇总导出

对应 Issue #69。管理员在「工作概览」选择上海自然日范围和承办部门，点击「查看统计」，再点击「导出当前范围 CSV」。导出沿用已展示的筛选条件，采集时点以生成审计为准。两次请求之间发生业务变更时，以各自采集结果为准。

每行按汇总维度区分。首行数据为全范围指标，随后为创建日、楼栋与类别快照、校园设施报修业务分组，最后为各独立维度的小计。不同维度的小计不能相加。人员按当前承办人编号区分，同名人员不会合并，未分派单列。取消待审独立计数。星级取已完成工单的唯一评分，隐藏评语不改变评分。历史已完成记录缺少起止事件时，平均维修时长显示“暂无数据”。

单次导出最多 31 个自然日、10000 行（含表头）、10 MiB。私有文件存入数据库，生成后 24 小时内仅发起人以启用、审核通过的管理员身份可下载。UTF-8 BOM CSV 使用标准引号转义，对公式前缀与起始控制字符做文本处理。

部署时运行 `python manage.py migrate`，再在部署目录运行 `tools/install_statistics_cleanup_task.ps1` 安装每小时清理任务。也可直接运行 `python manage.py cleanup_statistics_exports`。到期立即拒绝下载，清理时移除文件内容，保留任务与审计。超过 10 分钟仍未结束的生成任务标记中断，可重新提交；旧任务不能覆盖重新生成的结果。生成完成与发布文件在同一事务，下载放行前先写审计。

生成与下载记录可在 Django shell 查询 `tickets.models.ExportAudit`，按 `export_id_requested` 关联文件、发起人、下载人和筛选条件，成功生成记录的 filters.snapshot_at 保存采集时间。回退前暂停生成与清理，备份数据库并保全审计，再运行 `python manage.py migrate tickets 0009` 并部署旧代码。该回退删除统计文件及其审计表，工单数据保留。

验收命令为 `python manage.py test tickets.test_statistics tickets.test_statistics_exports tickets.test_departments`。
