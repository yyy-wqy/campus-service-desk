from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from accounts.models import User
from tickets.migrations._dispatch_defaults_v1 import seed_defaults as seed_legacy_defaults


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
        # Recreate the real 0013 baseline: eleven categories, four departments
        # and ten existing rules (the historical defaults left 其他故障 manual).
        seed_legacy_defaults(apps, connection.alias, fill_missing=True)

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
        lighting = self.categories.get(name="照明灯具")
        # Simulate a pre-upgrade standard category that still has no rule.
        self.rules.filter(category=lighting).delete()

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

    def test_upgrade_does_not_recreate_a_renamed_standard_category(self):
        admin = self.make_user("active-admin")
        lighting = self.categories.get(name="照明灯具")
        original_rule = self.rules.get(category=lighting)
        category_ids = set(self.categories.values_list("pk", flat=True))
        lighting.name = "灯具照明"
        lighting.save(update_fields=["name"])

        MigrationExecutor(connection).migrate([self.after])

        self.assertEqual(set(self.categories.values_list("pk", flat=True)), category_ids)
        self.assertEqual(self.categories.count(), 11)
        self.assertFalse(self.categories.filter(name="照明灯具").exists())
        self.assertEqual(self.categories.get(pk=lighting.pk).name, "灯具照明")
        self.assertEqual(self.rules.get(category_id=lighting.pk).pk, original_rule.pk)
        self.assertEqual(self.categories.get(pk=lighting.pk).suggested_department.name, "水电维修部")
        switch = self.switches.get(category_id=lighting.pk)
        self.assertTrue(switch.enabled)
        self.assertEqual(switch.actor_id, admin.pk)

    def test_upgrade_does_not_recreate_a_renamed_department(self):
        self.make_user("active-admin")
        department = self.departments.get(name="水电维修部")
        department.name = "水电维修科"
        department.save(update_fields=["name"])

        MigrationExecutor(connection).migrate([self.after])

        self.assertEqual(self.departments.count(), 4)
        self.assertFalse(self.departments.filter(name="水电维修部").exists())
        lighting = self.categories.get(name="照明灯具")
        self.assertEqual(lighting.suggested_department_id, department.pk)
        self.assertEqual(lighting.suggested_department.name, "水电维修科")
        self.assertTrue(self.switches.get(category_id=lighting.pk).enabled)

    def test_existing_standard_category_without_rule_gets_default_rule(self):
        admin = self.make_user("active-admin")
        furniture = self.categories.get(name="桌椅与家具")
        self.rules.filter(category=furniture).delete()
        self.assertFalse(self.rules.filter(category=furniture).exists())

        MigrationExecutor(connection).migrate([self.after])

        rule = self.rules.get(category=furniture)
        self.assertEqual((rule.code, rule.skill), ("v1.facilities", "家具"))
        switch = self.switches.get(category=furniture)
        self.assertTrue(switch.enabled)
        self.assertEqual(switch.actor_id, admin.pk)

    def test_upgrade_only_enables_categories_with_an_active_suggested_department(self):
        self.make_user("active-admin")
        active_department = self.departments.create(name="校区专班")
        inactive_department = self.departments.create(name="已停用专班", is_active=False)
        available = self.categories.create(name="有可用部门类别", suggested_department=active_department)
        missing = self.categories.create(name="无建议部门类别")
        disabled = self.categories.create(name="建议部门停用类别", suggested_department=inactive_department)
        for category in (available, missing, disabled):
            self.rules.create(category=category, code="v1.facilities", skill="公共设施")

        MigrationExecutor(connection).migrate([self.after])

        enabled_ids = set(
            self.switches.filter(enabled=True).values_list("category_id", flat=True)
        )
        self.assertIn(available.pk, enabled_ids)
        self.assertNotIn(missing.pk, enabled_ids)
        self.assertNotIn(disabled.pk, enabled_ids)
        self.assertFalse(self.switches.filter(category_id__in=[missing.pk, disabled.pk]).exists())
        self.assertEqual(self.switches.count(), 12)
        self.assertEqual(self.switches.filter(enabled=True).count(), 12)

    def test_rollback_keeps_switches_so_categories_need_explicit_closing_first(self):
        admin = self.make_user("active-admin")
        MigrationExecutor(connection).migrate([self.after])
        lighting = self.categories.get(name="照明灯具")
        other = self.categories.get(name="其他故障")
        self.assertTrue(self.switches.get(category_id=lighting.pk).enabled)
        # The documented rollback step: explicitly close the category before
        # reverting the data migration.
        closed = self.switches.create(category_id=lighting.pk, actor_id=admin.pk, enabled=False)

        MigrationExecutor(connection).migrate([self.before])

        latest = {}
        for switch in self.switches.order_by("pk"):
            latest[switch.category_id] = switch
        self.assertEqual(len(latest), 11)
        self.assertEqual(latest[lighting.pk].pk, closed.pk)
        self.assertFalse(latest[lighting.pk].enabled)
        self.assertTrue(latest[other.pk].enabled)
        self.assertEqual(self.rules.count(), 11)

        # Re-upgrading respects the preserved switch history and does not
        # silently turn the closed category back on.
        MigrationExecutor(connection).migrate([self.after])
        self.assertEqual(
            self.switches.filter(category_id=lighting.pk).order_by("pk").last().pk,
            closed.pk,
        )
        self.assertFalse(
            self.switches.filter(category_id=lighting.pk).order_by("pk").last().enabled
        )
        self.assertFalse(self.switches.filter(category_id=lighting.pk, pk__gt=closed.pk).exists())
