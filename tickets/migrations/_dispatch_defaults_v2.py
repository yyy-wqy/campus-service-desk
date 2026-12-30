"""Frozen defaults for migration 0016. Introduce a new version for future changes."""

# 每项对应建议部门、所需资质、技能关键词。
DEFAULT_ROUTES = {
    "水管与排水": ("水电维修部", "v1.plumbing", "水管"),
    "供电与插座": ("水电维修部", "v1.electrical", "电路"),
    "照明灯具": ("水电维修部", "v1.electrical", "照明"),
    "门窗与锁具": ("综合维修部", "v1.facilities", "门窗"),
    "桌椅与家具": ("综合维修部", "v1.facilities", "家具"),
    "空调与风扇": ("设备维修部", "v1.equipment", "制冷通风"),
    "墙面与地面": ("综合维修部", "v1.facilities", "建筑维修"),
    "网络与通信": ("网络维修部", "v1.equipment", "网络"),
    "公共设施": ("综合维修部", "v1.facilities", "公共设施"),
    "教学多媒体设备": ("设备维修部", "v1.equipment", "多媒体"),
    "其他故障": ("综合维修部", "v1.facilities", "公共设施"),
}


def seed_defaults(
    apps, alias, *, fill_missing=False, enable_existing_rules=False,
    create_missing_departments=True,
):
    categories = apps.get_model("locations", "FaultCategory").objects.using(alias)
    departments = apps.get_model("locations", "MaintenanceDepartment").objects.using(alias)
    rules = apps.get_model("tickets", "DispatchRule").objects.using(alias)

    added = created_count = linked = rule_count = 0
    new_category_ids = set()
    if fill_missing or not categories.exists():
        # Category names are not unique. Never replace, merge or reactivate existing rows.
        existing = set(categories.values_list("name", flat=True))
        for name in DEFAULT_ROUTES:
            if name not in existing:
                category = categories.create(name=name, is_teacher_only=name == "教学多媒体设备")
                new_category_ids.add(category.pk)
                added += 1

    targets = {}
    for name in sorted({route[0] for route in DEFAULT_ROUTES.values()}):
        if create_missing_departments:
            targets[name], created = departments.get_or_create(name=name)
            created_count += int(created)
        else:
            # Upgrade migrations must not recreate a department that an
            # administrator renamed or removed. Only reuse existing rows.
            targets[name] = departments.filter(name=name).first()

    for category in categories.select_for_update().filter(
        name__in=DEFAULT_ROUTES, is_active=True,
    ).order_by("pk"):
        name, code, skill = DEFAULT_ROUTES[category.name]
        department = targets[name]
        if (
            department is None
            or not department.is_active
            or category.suggested_department_id not in (None, department.pk)
        ):
            continue
        if not category.suggested_department_id:
            category.suggested_department_id = department.pk
            category.save(using=alias, update_fields=["suggested_department"])
            linked += 1
        # Rules also gate manual assignments, independently of DispatchSwitch.
        # Preserve legacy eligibility until an administrator explicitly opts in.
        if (category.pk in new_category_ids or enable_existing_rules) and not rules.filter(
            category_id=category.pk,
        ).exists():
            rules.create(category_id=category.pk, code=code, skill=skill)
            rule_count += 1
    return added, created_count, linked, rule_count
