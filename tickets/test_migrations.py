from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from locations.models import Building, FaultCategory

from .models import Ticket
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

        MigrationExecutor(connection).migrate([self.after])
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
        queued.refresh_from_db()
        self.assertTrue(queued.awaiting_assignment)
        application = submit_cancellation(ticket=queued, actor=self.student)
        review_cancellation(application=application, actor=self.admin, decision="approved")
        MigrationExecutor(connection).migrate([self.before])
        self.assertEqual(historical.objects.get(pk=queued.pk).status, Ticket.Status.CANCELLED)
        self.assertEqual(list(existing.history.order_by("pk").values_list("pk", flat=True)), history)
