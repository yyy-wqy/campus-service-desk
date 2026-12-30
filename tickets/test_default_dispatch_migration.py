from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from accounts.models import User


class DefaultAutoDispatchMigrationTests(TransactionTestCase):
    before = ("tickets", "0014_ticket_details_edited_event")
    after = ("tickets", "0015_enable_default_auto_dispatch")

    def setUp(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([self.before])
        apps = executor.loader.project_state([self.before]).apps
        # The accounts schema stays at its latest migration; it is independent of
        # the tickets migration state under test.
        self.users = User.objects
        self.switches = apps.get_model("tickets", "DispatchSwitch").objects
        self.rules = apps.get_model("tickets", "DispatchRule").objects
        self.categories = apps.get_model("locations", "FaultCategory").objects
        self.departments = apps.get_model("locations", "MaintenanceDepartment").objects
        self.switches.all().delete()
        self.rules.all().delete()
        self.categories.all().delete()
        self.departments.all().delete()
        self.users.all().delete()

    def make_user(self, username, **overrides):
        values = {
            "role": "admin", "is_active": True, "approval_status": "approved",
            "password": "!",
        }
        values.update(overrides)
        return self.users.create_user(username=username, **values)

    def test_clean_install_without_an_admin_still_needs_explicit_enable(self):
        self.make_user("pending-admin", approval_status="pending")
        self.make_user("inactive-admin", is_active=False)
        MigrationExecutor(connection).migrate([self.after])

        self.assertEqual(self.categories.count(), 11)
        self.assertEqual(self.departments.count(), 4)
        self.assertEqual(self.rules.count(), 11)
        self.assertEqual(self.rules.values("category").distinct().count(), 11)
        other = self.rules.get(category__name="其他故障")
        self.assertEqual(other.category.suggested_department.name, "综合维修部")
        self.assertEqual((other.code, other.skill), ("v1.facilities", "公共设施"))
        self.assertFalse(self.switches.exists())

    def test_upgrade_adds_other_route_and_enables_unconfigured_categories(self):
        self.make_user("inactive-admin", is_active=False)
        self.make_user("pending-admin", approval_status="pending")
        self.make_user("student", role="student")
        admin = self.make_user("active-admin")
        custom_department = self.departments.create(name="校区专班")
        custom = self.categories.create(name="自建类别", suggested_department=custom_department)
        custom_rule = self.rules.create(category=custom, code="v1.facilities", skill="公共设施")
        offline = self.switches.create(category=custom, actor_id=admin.pk, enabled=False)
        lighting = self.categories.create(name="照明灯具")

        MigrationExecutor(connection).migrate([self.after])

        self.assertEqual(self.categories.count(), 12)
        self.assertEqual(self.departments.count(), 5)
        self.assertEqual(self.rules.count(), 12)
        self.assertEqual(self.switches.count(), 12)
        self.assertEqual(self.rules.get(category=lighting).code, "v1.electrical")
        self.assertEqual(self.categories.get(pk=lighting.pk).suggested_department.name, "水电维修部")
        self.assertTrue(self.rules.filter(category=custom, pk=custom_rule.pk).exists())
        self.assertEqual(self.switches.get(category=custom).pk, offline.pk)
        self.assertFalse(self.switches.get(category=custom).enabled)
        enabled = self.switches.exclude(category=custom)
        self.assertEqual(enabled.count(), 11)
        self.assertTrue(all(switch.enabled for switch in enabled))
        self.assertTrue(all(switch.actor_id == admin.pk for switch in self.switches.all()))

        other = self.categories.get(name="其他故障")
        self.assertEqual(other.suggested_department.name, "综合维修部")
        rule = self.rules.get(category=other)
        self.assertEqual((rule.code, rule.skill), ("v1.facilities", "公共设施"))
        self.assertTrue(self.switches.get(category=other).enabled)
