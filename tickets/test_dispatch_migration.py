from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class DispatchDefaultsMigrationTests(TransactionTestCase):
    before = ("tickets", "0012_ai_request_quota")
    after = ("tickets", "0013_seed_dispatch_defaults")

    def setUp(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([self.before])
        apps = executor.loader.project_state([self.before]).apps
        self.rules = apps.get_model("tickets", "DispatchRule").objects
        self.switches = apps.get_model("tickets", "DispatchSwitch").objects
        self.categories = apps.get_model("locations", "FaultCategory").objects
        self.departments = apps.get_model("locations", "MaintenanceDepartment").objects
        self.rules.all().delete()
        self.categories.all().delete()
        self.departments.all().delete()

    def test_clean_install_and_reapply_preserve_shared_rows(self):
        MigrationExecutor(connection).migrate([self.after])
        self.assertEqual(self.categories.count(), 11)
        self.assertEqual(self.departments.count(), 4)
        self.assertEqual(self.rules.count(), 10)
        self.assertTrue(self.categories.get(name="教学多媒体设备").is_teacher_only)
        self.assertFalse(self.switches.exists())
        rule = self.rules.get(category__name="空调与风扇")
        self.assertEqual(rule.category.suggested_department.name, "设备维修部")
        self.assertEqual((rule.code, rule.skill), ("v1.equipment", "制冷通风"))
        ids = set(self.rules.values_list("pk", flat=True))
        MigrationExecutor(connection).migrate([self.before])
        self.assertEqual(set(self.rules.values_list("pk", flat=True)), ids)
        MigrationExecutor(connection).migrate([self.after])
        self.assertEqual(set(self.rules.values_list("pk", flat=True)), ids)
        self.assertEqual(self.categories.count(), 11)
        self.assertEqual(self.departments.count(), 4)

    def test_upgrade_fills_gaps_and_preserves_overrides(self):
        department = self.departments.create(name="校区维修组")
        self.departments.create(name="综合维修部", is_active=False)
        custom = self.categories.create(name="空调与风扇", suggested_department=department)
        disabled = self.categories.create(name="供电与插座", is_active=False)
        lighting = self.categories.create(name="照明灯具")
        self.rules.create(category=lighting, code="v1.electrical", skill="校区照明")
        MigrationExecutor(connection).migrate([self.after])
        self.assertEqual(self.categories.count(), 11)
        self.assertEqual(self.categories.get(pk=custom.pk).suggested_department_id, department.pk)
        self.assertFalse(self.categories.get(pk=disabled.pk).is_active)
        self.assertFalse(self.departments.get(name="综合维修部").is_active)
        self.assertFalse(self.rules.filter(category__name__in=["空调与风扇", "供电与插座", "门窗与锁具"]).exists())
        self.assertEqual(self.rules.get(category=lighting).skill, "校区照明")
        self.assertEqual(self.rules.get(category__name="网络与通信").skill, "网络")
