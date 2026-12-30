from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .models import Ticket
from .services import accept_and_assign_ticket
from .tests import TicketFixtureMixin
from .transfer_services import assign_queued_ticket
from .workflow_forms import DepartmentAssignmentForm, QueueAssignmentForm


class DispatchDefaultsMigrationTests(TicketFixtureMixin, TransactionTestCase):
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
        self.clear_dispatch_defaults()

    def clear_dispatch_defaults(self):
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
        legacy = self.categories.create(name="水管与排水")
        duplicate = self.categories.create(name="水管与排水")
        self.rules.create(category=lighting, code="v1.electrical", skill="校区照明")
        MigrationExecutor(connection).migrate([self.after])
        self.assertEqual(self.categories.count(), 12)
        self.assertEqual(self.categories.get(pk=custom.pk).suggested_department_id, department.pk)
        self.assertFalse(self.categories.get(pk=disabled.pk).is_active)
        self.assertFalse(self.departments.get(name="综合维修部").is_active)
        self.assertFalse(self.rules.filter(category__name__in=["空调与风扇", "供电与插座", "门窗与锁具"]).exists())
        self.assertEqual(self.rules.get(category=lighting).skill, "校区照明")
        self.assertEqual(self.rules.get(category__name="网络与通信").skill, "网络")
        self.assertFalse(self.rules.filter(category_id__in=[legacy.pk, duplicate.pk]).exists())
        # A rollback and reapply must not opt these existing categories in either.
        MigrationExecutor(connection).migrate([self.before])
        MigrationExecutor(connection).migrate([self.after])
        self.assertFalse(self.rules.filter(category_id__in=[legacy.pk, duplicate.pk]).exists())

    def test_upgrade_keeps_legacy_manual_assignment_with_dispatch_disabled(self):
        # Legacy services create tickets with the current model, so use the
        # latest schema while reproducing a pre-defaults non-standard category.
        # Then roll back to 0012 and migrate forward again so 0013 also runs.
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        MigrationExecutor(connection).migrate(latest)
        self.clear_dispatch_defaults()
        TicketFixtureMixin.setUpTestData.__func__(type(self))
        self.department.name = "水电维修部"
        self.department.save(update_fields=["name"])
        # Use a non-standard category so the default-dispatch migration leaves
        # it untouched and the legacy no-rule manual assignment path still
        # applies. Standard categories get default rules and are auto-enabled.
        self.category.name = "历史报修类别"
        self.category.save(update_fields=["name"])

        # This approved legacy worker has no structured certificate. The existing
        # manual gate permits assignment before the defaults migration.
        before = accept_and_assign_ticket(
            ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance,
        )
        self.assertEqual(before.current_assignee_id, self.maintenance.pk)
        pending = self.create_valid_ticket()
        queued = accept_and_assign_ticket(
            ticket=self.create_valid_ticket(), actor=self.admin, worker=None,
        )

        MigrationExecutor(connection).migrate([self.before])
        MigrationExecutor(connection).migrate(latest)
        # Standard categories are enabled by 0016. This non-standard category
        # has no rule or switch, so the legacy worker can still be assigned.
        self.assertFalse(self.switches.filter(category_id=self.category.pk).exists())
        self.assertFalse(self.switches.filter(category_id=self.teacher_category.pk).exists())
        self.assertTrue(self.switches.get(category__name="照明灯具").enabled)
        for form in (DepartmentAssignmentForm(ticket=pending), QueueAssignmentForm(ticket=queued)):
            self.assertTrue(form.fields["worker"].queryset.filter(pk=self.maintenance.pk).exists())
        assigned = accept_and_assign_ticket(
            ticket=pending, actor=self.admin, worker=self.maintenance,
        )
        self.assertEqual(assigned.current_assignee_id, self.maintenance.pk)
        assigned = assign_queued_ticket(
            ticket_id=queued.pk, actor=self.admin, worker=self.maintenance,
            version=queued.repair_version,
        )
        self.assertEqual(assigned.current_assignee_id, self.maintenance.pk)

        new_ticket = self.create_valid_ticket()
        self.assertEqual(new_ticket.status, Ticket.Status.PENDING_ACCEPTANCE)
        self.assertFalse(new_ticket.dispatch_records.exists())
        assigned = accept_and_assign_ticket(
            ticket=new_ticket, actor=self.admin, worker=self.maintenance,
        )
        self.assertEqual(assigned.current_assignee_id, self.maintenance.pk)
