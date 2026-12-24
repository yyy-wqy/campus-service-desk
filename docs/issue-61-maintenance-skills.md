# #61 维修技能登记与资质人工审核

## 使用与验收

- 维修人员在「维修资质申请」填写专业方向和技能，上传工作关系证明与专业资质证明。可在未绑定维修部门时提交。每类 1 至 3 份，每份最多 5 MB，支持 PDF、JPEG 和 PNG。
- 专业资质可填写证书名称、类别、编号、发证机构、发证日期、截止日期或长期有效。选择结构化资质代码时须补齐匹配字段。初版代码覆盖电气、给排水、设施维修和设备维修。
- 具有审核权限的管理员在「维修资质审核」核对原件，选择通过、要求补充或拒绝。要求补充、拒绝、退回已结案申请和标记单项失效都需要原因。退回补录会暂停整份申请的维修资格，重新提交生成新版本。各轮审核保留当时关联的材料。
- 审核页显示证书期限和失效记录。单项失效记录操作者、时间、原因和审核版本。停用后的材料继续受私有存储和 180 天最低保留期保护。
- 页面实时读取 #60 的部门成员关系。经过部门编辑接口变更人员归属后，申请、审核版本和附件权限继续按同一维修账号判定。
- #63 可从 `MaintenanceMaterial.objects.eligible_for_recommendation()` 获取合格材料，再按业务类型和故障分类筛选。材料须通过当前版本审核、字段齐全、类别已知且未被撤销。有效期按上海自然日计算，发证日和截止日均计入，长期有效须经人工审核。缺项的历史材料可退回补录。#60 的工单人工分派继续遵循现有账号和部门资格规则。

## 迁移与回退

1. 按[运维说明](operations.md)备份数据库及私有材料，执行 `python manage.py migrate`。迁移 `accounts.0007` 增加技能、资质代码、单项失效记录及应用审核权限。旧申请、原件、版本和审核记录直接保留。新字段默认为空，由申请人按实情补录。
2. 为承担审核职责的已启用、已批准管理员授予 `accounts.review_maintenance_material`。可通过 `python manage.py shell` 为指定账号授予权限，也可通过 Django 权限组统一配置。

   ```python
   from django.contrib.auth.models import Permission
   from accounts.models import User

   reviewer = User.objects.get(
       username="指定审核账号", role=User.Role.ADMIN,
       is_active=True, approval_status=User.ApprovalStatus.APPROVED,
   )
   permission = Permission.objects.get(
       content_type__app_label="accounts",
       content_type__model="maintenanceapplication",
       codename="review_maintenance_material",
   )
   reviewer.user_permissions.add(permission)
   ```

3. 回退前暂停资质写入并备份数据库及原件。执行 `python manage.py migrate accounts 0006` 后恢复旧版代码。回退会移除技能、资质代码和单项失效记录，备份用于保留这些内容。旧版的授权管理员范围遵循旧版规则。现有申请状态、审核历史和材料关联保留。

## 自测

- `python manage.py test accounts.test_maintenance_skills accounts.test_maintenance_qualifications tickets.test_departments` 使用虚构人员和模拟材料覆盖无部门提交、通过和驳回、旧版本拒绝、日期边界、失效、部门变更、附件访问、文件大小、停用后保留和日志脱敏。
- 使用隔离 SQLite 数据库验证升级和回退时保留旧申请、材料及审核关联。
