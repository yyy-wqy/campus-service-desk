from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from locations.models import Building, FaultCategory

from .models import ExportAudit, StatisticsExport, Ticket
from .cancellations import review_cancellation, submit_cancellation
from .services import accept_and_assign_ticket
from .tests import TicketFixtureMixin


class TicketAssignmentConstraintMigrationTests(TransactionTestCase):
    migrate_from = ("tickets", "0001_initial")
    migrate_to = ("tickets", "0002_ticket_assignment_state_constraints")

    def test_legacy_accepted_ticket_without_assignee_is_recoverable(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([self.migrate_from])
        HistoricalTicket = executor.loader.project_state(
            [self.migrate_from]
        ).apps.get_model("tickets", "Ticket")

        reporter = get_user_model().objects.create_user(
            username="legacy-ticket-reporter",
            password="test-password",
            role="student",
            approval_status="approved",
        )
        building = Building.objects.create(
            name="旧数据迁移测试楼",
            building_type="teach",
        )
        category = FaultCategory.objects.create(name="旧数据迁移测试类别")
        ticket = HistoricalTicket.objects.create(
            number="CS202611140001",
            reporter_id=reporter.pk,
            building_id=building.pk,
            fault_category_id=category.pk,
            title="旧版已受理但未分派工单",
            description="验证升级时不会因新增约束而失败。",
            location_kind=Ticket.LocationKind.ROOM,
            location_detail="A101",
            contact_name_snapshot="迁移测试用户",
            contact_phone_snapshot="13800138000",
            reporter_role_snapshot="student",
            building_name_snapshot=building.name,
            building_type_snapshot=building.building_type,
            category_name_snapshot=category.name,
            category_teacher_only_snapshot=False,
            status=Ticket.Status.PENDING_WORK,
            current_assignee=None,
        )

        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_to])

        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.PENDING_ACCEPTANCE)
        self.assertIsNone(ticket.current_assignee)


class DepartmentQueueMigrationTests(TicketFixtureMixin, TransactionTestCase):
    before = ("tickets", "0007_ticketrating_ratingmoderation_and_more")
    after = ("tickets", "0008_remove_ticket_ticket_processing_status_has_assignee_and_more")

    def test_upgrade_keeps_legacy_data_and_rollback_requires_drained_queue(self):
        TicketFixtureMixin.setUpTestData.__func__(type(self))
        existing = accept_and_assign_ticket(
            ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance,
        )
        history = list(existing.history.order_by("pk").values_list("pk", flat=True))
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([self.before])
        historical = executor.loader.project_state([self.before]).apps.get_model("tickets", "Ticket")
        with self.assertRaises(IntegrityError), transaction.atomic():
            historical.objects.filter(pk=existing.pk).update(current_assignee=None)

        # Run the remaining schema upgrades too: this test uses current
        # models below, which include fields added after 0008.
        MigrationExecutor(connection).migrate(latest)
        existing.refresh_from_db()
        self.assertEqual(existing.current_assignee_id, self.maintenance.pk)
        self.assertIsNone(existing.department_id)
        self.assertEqual(list(existing.history.order_by("pk").values_list("pk", flat=True)), history)
        self.assertEqual(existing.building_name_snapshot, self.teaching_building.name)
        queued = accept_and_assign_ticket(
            ticket=self.create_valid_ticket(), actor=self.admin, worker=None, department=self.department,
        )
        for status in (Ticket.Status.IN_PROGRESS, Ticket.Status.PENDING_CONFIRMATION, Ticket.Status.COMPLETED):
            with self.subTest(status=status), self.assertRaises(IntegrityError), transaction.atomic():
                Ticket.objects.filter(pk=queued.pk).update(status=status)
        with self.assertRaisesRegex(RuntimeError, "清空待分派队列"):
            MigrationExecutor(connection).migrate([self.before])
        # The rejected rollback stops at 0008. Restore the latest schema before
        # using current models again for the cancellation checks.
        MigrationExecutor(connection).migrate(latest)
        queued.refresh_from_db()
        self.assertTrue(queued.awaiting_assignment)
        application = submit_cancellation(ticket=queued, actor=self.student)
        review_cancellation(application=application, actor=self.admin, decision="approved")
        MigrationExecutor(connection).migrate([self.before])
        self.assertEqual(historical.objects.get(pk=queued.pk).status, Ticket.Status.CANCELLED)
        self.assertEqual(list(existing.history.order_by("pk").values_list("pk", flat=True)), history)


class StatisticsExportMigrationTests(TransactionTestCase):
    before = ("tickets", "0009_maintenance_recommendations")
    after = ("tickets", "0010_statistics_exports")

    def test_upgrade_rollback_and_reupgrade_recreate_usable_export_tables(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        export_table = StatisticsExport._meta.db_table
        audit_table = ExportAudit._meta.db_table
        executor.migrate([self.before])
        tables = set(connection.introspection.table_names())
        self.assertNotIn(export_table, tables)
        self.assertNotIn(audit_table, tables)

        reporter = get_user_model().objects.create_user(
            username="statistics-migration-owner", password="test-password",
            role="admin", approval_status="approved",
        )
        executor = MigrationExecutor(connection)
        executor.migrate([self.after])
        tables = set(connection.introspection.table_names())
        self.assertIn(export_table, tables)
        self.assertIn(audit_table, tables)
        state = executor.loader.project_state([self.after])
        Export = state.apps.get_model("tickets", "StatisticsExport")
        Audit = state.apps.get_model("tickets", "ExportAudit")
        export = Export.objects.create(
            owner_id=reporter.pk, filters={"start_date": "2026-12-26"},
            expires_at=timezone.now() + timedelta(hours=1),
        )
        Audit.objects.create(
            actor_id=reporter.pk, action="generate", result="ready",
            export_id_requested=export.pk, filters={"snapshot_at": "2026-12-26T00:00:00+00:00"},
        )
        self.assertEqual(Audit.objects.get().export_id_requested, export.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Export.objects.create(
                owner_id=reporter.pk, filters={},
                expires_at=timezone.now() + timedelta(hours=1),
            )

        MigrationExecutor(connection).migrate([self.before])
        tables = set(connection.introspection.table_names())
        self.assertNotIn(export_table, tables)
        self.assertNotIn(audit_table, tables)
        MigrationExecutor(connection).migrate([self.after])
        tables = set(connection.introspection.table_names())
        self.assertIn(export_table, tables)
        self.assertIn(audit_table, tables)
        state = MigrationExecutor(connection).loader.project_state([self.after])
        self.assertEqual(state.apps.get_model("tickets", "StatisticsExport").objects.count(), 0)
        self.assertEqual(state.apps.get_model("tickets", "ExportAudit").objects.count(), 0)
