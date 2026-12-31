from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models, transaction
from django.db.models.functions import Lower, Trim
from django.utils import timezone

from .contact_validation import normalize_email, normalize_phone


SHANGHAI = ZoneInfo("Asia/Shanghai")


class User(AbstractUser):
    class Role(models.TextChoices):
        STUDENT = "student", "学生"
        TEACHER = "teacher", "教师"
        MAINTENANCE = "maintenance", "维修人员"
        ADMIN = "admin", "管理员"

    class ApprovalStatus(models.TextChoices):
        DRAFT = "draft", "待提交"
        PENDING = "pending", "待审核"
        NEEDS_MORE = "needs_more", "待补充"
        APPROVED = "approved", "已通过"
        REJECTED = "rejected", "未通过"

    role = models.CharField(
        "角色", max_length=20, choices=Role.choices, default=Role.STUDENT
    )
    real_name = models.CharField("姓名", max_length=50, blank=True)
    phone = models.CharField("联系方式", max_length=30, blank=True)
    department = models.CharField("院系/部门", max_length=100, blank=True)
    organization_number = models.CharField("所属单位编号", max_length=100, blank=True)
    profile_college = models.CharField("学院", max_length=100, blank=True, null=True)
    profile_major = models.CharField("专业", max_length=100, blank=True, null=True)
    profile_class_name = models.CharField("班级", max_length=100, blank=True, null=True)
    profile_grade = models.CharField("年级", max_length=30, blank=True, null=True)
    approval_status = models.CharField(
        "审核状态",
        max_length=20,
        choices=ApprovalStatus.choices,
        default=ApprovalStatus.PENDING,
    )
    approval_reason = models.TextField("审核说明", blank=True)

    class Meta:
        verbose_name = "用户"
        verbose_name_plural = "用户"
        constraints = [
            models.UniqueConstraint(
                Trim("phone"), condition=~models.Q(phone=""),
                name="accounts_unique_nonempty_phone",
            ),
            models.UniqueConstraint(
                Lower(Trim("email")), condition=~models.Q(email=""),
                name="accounts_unique_nonempty_email",
            ),
        ]

    def save(self, *args, **kwargs):
        self.phone = normalize_phone(self.phone)
        self.email = normalize_email(self.email)
        return super().save(*args, **kwargs)

    @property
    def has_valid_approval_status(self):
        if self.approval_status in {self.ApprovalStatus.DRAFT, self.ApprovalStatus.NEEDS_MORE}:
            return self.role == self.Role.MAINTENANCE
        return self.approval_status in self.ApprovalStatus.values

    @property
    def can_handle_maintenance(self):
        return (
            self.role == self.Role.MAINTENANCE and self.is_active
            and self.approval_status == self.ApprovalStatus.APPROVED
            and MaintenanceApplication.objects.filter(worker=self, status=MaintenanceApplication.Status.APPROVED).exists()
        )


class TeacherReview(models.Model):
    teacher = models.ForeignKey(User, on_delete=models.PROTECT, related_name="review_history")
    reviewer = models.ForeignKey(User, on_delete=models.PROTECT, related_name="reviews_performed")
    result = models.CharField(max_length=20, choices=[
        (status.value, status.label) for status in (
            User.ApprovalStatus.PENDING, User.ApprovalStatus.APPROVED, User.ApprovalStatus.REJECTED,
        )
    ])
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            result = super().save(*args, **kwargs)
            from notifications.events import publish_review
            publish_review(self)
            return result


class LoginProtection(models.Model):
    username = models.CharField(max_length=150, unique=True)
    failures = models.PositiveIntegerField(default=0)
    window_started_at = models.DateTimeField(null=True)
    locked_until = models.DateTimeField(null=True)


class MaintenanceApplication(models.Model):
    Status = User.ApprovalStatus

    worker = models.OneToOneField(User, on_delete=models.PROTECT, related_name="qualification_application")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    version = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        permissions = [("review_maintenance_material", "审核维修资质并访问原件")]


class MaintenanceMaterialQuerySet(models.QuerySet):
    def eligible_for_recommendation(self, on_date=None):
        day = on_date or timezone.localdate(timezone=SHANGHAI)
        return self.filter(
            category="qualification", active=True, disposed_at__isnull=True,
            qualification_code__in=MaintenanceMaterial.Code.values,
            application__worker__role=User.Role.MAINTENANCE,
            application__worker__is_active=True,
            application__worker__approval_status="approved", application__status="approved",
            maintenancereview__application_id=models.F("application_id"),
            maintenancereview__result="approved",
            maintenancereview__version=models.F("application__version"),
            issued_on__lte=day, revocation__isnull=True,
        ).filter(
            models.Q(permanent=True, expires_on__isnull=True)
            | models.Q(permanent=False, expires_on__gte=day)
        ).exclude(skills="").exclude(issuer="").exclude(certificate_number="").exclude(
            direction=""
        ).exclude(name="").distinct()


class MaintenanceMaterial(models.Model):
    class Code(models.TextChoices):
        ELECTRICAL = "v1.electrical", "电气"
        PLUMBING = "v1.plumbing", "给排水"
        FACILITIES = "v1.facilities", "设施维修"
        EQUIPMENT = "v1.equipment", "设备维修"

    objects = MaintenanceMaterialQuerySet.as_manager()
    skills = models.CharField("技能", max_length=250, blank=True)
    qualification_code = models.CharField("专业资质代码", max_length=30, choices=Code.choices, blank=True)

    class Category(models.TextChoices):
        EMPLOYMENT = "employment", "工作关系证明"
        QUALIFICATION = "qualification", "专业资质证明"

    application = models.ForeignKey(MaintenanceApplication, on_delete=models.PROTECT, related_name="materials")
    category = models.CharField(max_length=20, choices=Category.choices)
    name = models.CharField("资质名称", max_length=150, blank=True)
    direction = models.CharField("专业方向", max_length=150, blank=True)
    certificate_category = models.CharField("证书类别", max_length=100, default="其他")
    certificate_number = models.CharField("证书编号", max_length=100, blank=True)
    issuer = models.CharField("发证机构", max_length=150, blank=True)
    issued_on = models.DateField("发证日期", null=True, blank=True)
    expires_on = models.DateField("有效期至", null=True, blank=True)
    permanent = models.BooleanField("长期有效", default=False)
    storage_name = models.CharField(max_length=200, unique=True)
    original_name = models.CharField(max_length=200)
    content_type = models.CharField(max_length=100)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    active = models.BooleanField(default=True)
    disposed_at = models.DateTimeField(null=True)

    @property
    def validity_label(self):
        if hasattr(self, "revocation"):
            return "已标记失效"
        today = timezone.localdate(timezone=SHANGHAI)
        if self.expires_on and self.expires_on < today:
            return "已过期"
        if self.issued_on and self.issued_on > today:
            return "尚未生效"
        if not self.issued_on or not (self.permanent or self.expires_on):
            return "有效期信息待补录"
        return "有效期内"


class MaterialRevocation(models.Model):
    material = models.OneToOneField(MaintenanceMaterial, on_delete=models.PROTECT, related_name="revocation")
    reviewer = models.ForeignKey(User, on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)


class MaintenanceReview(models.Model):
    application = models.ForeignKey(MaintenanceApplication, on_delete=models.PROTECT, related_name="reviews")
    reviewer = models.ForeignKey(User, on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    result = models.CharField(max_length=20, choices=MaintenanceApplication.Status.choices)
    reason = models.TextField(blank=True)
    materials = models.ManyToManyField(MaintenanceMaterial)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            result = super().save(*args, **kwargs)
            from notifications.events import publish_review
            publish_review(self)
            return result


class MaintenanceDeactivation(models.Model):
    worker = models.ForeignKey(User, on_delete=models.PROTECT, related_name="deactivation_events")
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="deactivations_performed")
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)


class MaterialDisposal(models.Model):
    worker = models.ForeignKey(User, on_delete=models.PROTECT)
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="material_disposals")
    materials = models.ManyToManyField(MaintenanceMaterial)
    reason = models.TextField()
    policy_reference = models.CharField(max_length=200)
    status = models.CharField(max_length=20, default="started", choices=[("started", "处理中"), ("completed", "已完成"), ("failed", "失败待核验")])
    failure_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

class RegistrationEmailCode(models.Model):
    """One issuance record per registration identity, with a resend cooldown."""

    identity_key = models.CharField(max_length=64, primary_key=True)
    binding = models.CharField(max_length=64)
    digest = models.CharField(max_length=64)
    sent_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    generation = models.UUIDField()
    failures = models.PositiveSmallIntegerField(default=0)
    usable = models.BooleanField(default=True)


class StudentRosterEntry(models.Model):
    student_number = models.CharField("学号", max_length=12, unique=True)
    name = models.CharField("姓名", max_length=50)
    college = models.CharField("学院", max_length=100, blank=True)
    major = models.CharField("专业", max_length=100, blank=True)
    class_name = models.CharField("班级", max_length=100, blank=True)
    grade = models.CharField("年级", max_length=30, blank=True)
    reserved_email = models.EmailField("预留邮箱", max_length=254, blank=True)
    active = models.BooleanField("启用", default=True)
    review_required = models.BooleanField("待人工复核", default=False)
    review_reason = models.TextField("复核说明", blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("student_number", "pk")
        verbose_name = "学院学生名单"
        verbose_name_plural = "学院学生名单"
        constraints = [
            models.UniqueConstraint(
                Lower(Trim("reserved_email")),
                condition=~models.Q(reserved_email=""),
                name="student_roster_unique_reserved_email",
            ),
        ]


class RosterImportBatch(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="roster_imports")
    source_name = models.CharField(max_length=200, blank=True)
    total_rows = models.PositiveIntegerField(default=0)
    created_count = models.PositiveIntegerField(default=0)
    updated_count = models.PositiveIntegerField(default=0)
    unchanged_count = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    errors = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")


class StudentRosterAudit(models.Model):
    class Action(models.TextChoices):
        CREATE = "create", "手工新增"
        UPDATE = "update", "手工修改"
        IMPORT_CREATE = "import_create", "导入新增"
        IMPORT_UPDATE = "import_update", "导入更新"
        DEACTIVATE = "deactivate", "停用名单"
        REACTIVATE = "reactivate", "恢复名单"
        REVIEW_OPEN = "review_open", "登记异常/冒用"
        REVIEW_RESOLVE = "review_resolve", "解除异常标记"
        ACCOUNT_DISABLED = "account_disabled", "停用关联账号"
        ACCOUNT_ENABLED = "account_enabled", "恢复关联账号"

    entry = models.ForeignKey(StudentRosterEntry, on_delete=models.PROTECT, related_name="audit_logs")
    student_number = models.CharField(max_length=12)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="roster_audits")
    action = models.CharField(max_length=30, choices=Action.choices)
    detail = models.TextField(blank=True)
    batch = models.ForeignKey(RosterImportBatch, null=True, blank=True, on_delete=models.SET_NULL, related_name="audits")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
