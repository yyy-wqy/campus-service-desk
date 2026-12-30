from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from locations.models import MaintenanceDepartment
from notifications.models import Notification, NotificationEvent
from .auto_dispatch import configure_dispatch, dispatch_one, run_dispatch, set_takeover
from .cancellations import review_cancellation, submit_cancellation
from .models import DispatchRecord, DispatchRule, DispatchSwitch, Ticket, WorkerAvailability
from .repair_services import RepairConflict
from .services import accept_and_assign_ticket, set_ticket_priority
from .test_recommendations import RecommendationFixtureMixin
from .transfer_services import assign_queued_ticket, transfer_ticket


class DispatchFixture(RecommendationFixtureMixin):
    def queue(self, ticket):
        return accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=None)

    def enable(self):
        self.switch = configure_dispatch(category_id=self.category.pk, actor=self.admin,
                                         enabled=True, expected=0)
        self.queued = self.queue(self.ticket)
        self.trigger = dict(ticket_id=self.ticket.pk, version=self.queued.repair_version,
                            switch_id=self.switch.pk)

    def assert_one_assignment(self):
        self.ticket.refresh_from_db()
        self.assertIsNotNone(self.ticket.current_assignee_id)
        history = self.ticket.history.get(event_type="assigned")
        event = NotificationEvent.objects.get(ticket=self.ticket, kind="assigned")
        self.assertEqual(event.event_key, f"ticket_history:{history.pk}")
        self.assertEqual(Notification.objects.get(event=event).recipient_id, self.ticket.current_assignee_id)
        return history


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SubmissionDispatchTests(RecommendationFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.switch = configure_dispatch(category_id=self.category.pk, actor=self.admin,
                                         enabled=True, expected=0)

    def test_student_form_assigns_immediately_and_balances_load(self):
        self.client.force_login(self.student)
        response = self.client.post(reverse("tickets:create"), {
            "building": self.teaching_building.pk, "fault_category": self.category.pk,
            "title": "走廊灯具故障", "description": "教室前门灯具无法点亮。",
            "location_kind": "room", "room_number": "A301",
            "current_assignee": self.other_maintenance.pk,
        }, follow=True)
        self.assertContains(response, "已自动分派维修人员")
        first = Ticket.objects.latest("pk")
        self.assertEqual(first.status, Ticket.Status.PENDING_WORK)
        self.assertEqual(first.department, self.department)
        self.assertEqual(first.current_assignee, self.maintenance)
        self.assertTrue(first.history.get(event_type="status_changed").metadata["automatic"])
        self.assertTrue(first.history.get(event_type="assigned").metadata["automatic"])
        self.assertEqual(first.dispatch_records.get().outcome, "assigned")
        self.assertEqual(Notification.objects.get(event__ticket=first, event__kind="assigned").recipient,
                         self.maintenance)
        second = self.create_valid_ticket()
        self.assertEqual(second.current_assignee, self.other_maintenance)
        self.assertEqual(run_dispatch(), [])

    def test_no_match_holds_for_manual_processing(self):
        DispatchRule.objects.create(category=self.category, code=self.rule.code, skill="家具")
        ticket = self.create_valid_ticket()
        self.assertTrue(ticket.awaiting_assignment)
        self.assertEqual(ticket.dispatch_records.get().outcome, "manual")
        self.assertEqual(run_dispatch(), [])
        self.assertFalse(NotificationEvent.objects.filter(ticket=ticket, kind="assigned").exists())

    def test_missing_department_requires_manual_acceptance(self):
        self.category.suggested_department = None
        self.category.save()
        ticket = self.create_valid_ticket()
        self.assertEqual(ticket.status, Ticket.Status.PENDING_ACCEPTANCE)
        self.assertEqual(ticket.dispatch_records.get().outcome, "manual")
        self.assertIsNone(ticket.current_assignee_id)

    def test_teacher_assigns_and_disabled_category_stays_manual(self):
        teacher = self.create_valid_ticket(reporter=self.teacher)
        self.assertEqual(teacher.status, Ticket.Status.PENDING_WORK)
        self.assertIsNotNone(teacher.current_assignee_id)
        configure_dispatch(category_id=self.category.pk, actor=self.admin, enabled=False,
                           expected=self.switch.pk)
        self.assertEqual(self.create_valid_ticket().status, Ticket.Status.PENDING_ACCEPTANCE)
        self.assertEqual(DispatchRecord.objects.count(), 1)

    def test_revoked_authorization_prevents_automatic_acceptance(self):
        self.admin.is_active = False
        self.admin.save()
        ticket = self.create_valid_ticket()
        self.assertIn("权限", ticket.dispatch_records.get().reason)
        self.assertEqual(ticket.status, Ticket.Status.PENDING_ACCEPTANCE)
        self.assertIsNone(ticket.current_assignee_id)

    def test_acceptance_failure_preserves_submission(self):
        with self.assertLogs("tickets.auto_dispatch", "ERROR"), patch(
            "tickets.auto_dispatch._attempt", side_effect=RuntimeError
        ):
            ticket = self.create_valid_ticket()
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.PENDING_ACCEPTANCE)
        self.assertIsNone(ticket.current_assignee_id)
        self.assertEqual(ticket.history.get().event_type, "created")
        self.assertFalse(NotificationEvent.objects.filter(ticket=ticket, kind="accepted").exists())


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AutoDispatchTests(DispatchFixture, TestCase):
    def test_disabled_preview_and_web_controls(self):
        self.queue(self.ticket)
        self.assertEqual(run_dispatch(), [])
        url = reverse("tickets:dispatch")
        control = reverse("tickets:dispatch_action", args=[self.category.pk])
        self.client.force_login(self.admin)
        response = self.client.get(url, {"category": self.category.pk})
        self.assertContains(response, "已关闭")
        self.assertContains(response, self.maintenance.username)
        output = StringIO()
        call_command("dispatch_tickets", "--dry-run", stdout=output)
        self.assertIn(self.ticket.number, output.getvalue())
        self.assertFalse(self.ticket.recommendations.exists())
        self.assertFalse(DispatchRecord.objects.exists())
        self.assertFalse(NotificationEvent.objects.filter(kind="assigned").exists())
        self.client.post(control, {"action": "enable", "expected": 0})
        switch = DispatchSwitch.objects.get()
        self.assertTrue(switch.enabled)
        self.client.post(control, {"action": "disable", "expected": 0})
        self.assertEqual(DispatchSwitch.objects.count(), 1)
        self.client.post(control, {"action": "run", "expected": switch.pk})
        self.assertTrue(self.assert_one_assignment().metadata["automatic"])
        self.assertContains(self.client.get(url), "自动分派成功")
        detail = self.client.get(reverse("tickets:detail", args=[self.ticket.pk]))
        self.assertContains(detail, "自动派单与接管记录")
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get(reverse("tickets:detail", args=[self.ticket.pk])),
                               "自动派单与接管记录")

    def test_permissions_and_missing_rule(self):
        with self.assertRaises(ValidationError):
            configure_dispatch(category_id=self.teacher_category.pk, actor=self.admin,
                               enabled=True, expected=0)
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse("tickets:dispatch")).status_code, 403)
        for name, pk in (("dispatch_action", self.category.pk), ("takeover", self.ticket.pk)):
            self.assertEqual(self.client.post(reverse(f"tickets:{name}", args=[pk])).status_code, 403)
        with self.assertRaises(PermissionDenied):
            configure_dispatch(category_id=self.category.pk, actor=self.student, enabled=True, expected=0)
        self.assertFalse(DispatchSwitch.objects.exists())

    def test_switch_revocation_and_manual_assignment(self):
        self.enable()
        off = configure_dispatch(category_id=self.category.pk, actor=self.admin, enabled=False,
                                 expected=self.switch.pk)
        self.assertEqual(run_dispatch(), [])
        self.assertIsNone(dispatch_one(**self.trigger))
        configure_dispatch(category_id=self.category.pk, actor=self.admin, enabled=True, expected=off.pk)
        self.assertIsNone(dispatch_one(**self.trigger))
        assign_queued_ticket(ticket_id=self.ticket.pk, actor=self.admin, worker=self.maintenance,
                             version=self.queued.repair_version)
        self.assertEqual(run_dispatch(), [])
        self.assert_one_assignment()

    def test_order_load_idempotency_and_transfer(self):
        second = self.create_valid_ticket()
        self.enable()
        second = self.queue(second)
        set_ticket_priority(ticket=second, actor=self.admin, priority="urgent")
        first, last = run_dispatch()
        self.assertEqual([first.ticket_id, last.ticket_id], [second.pk, self.ticket.pk])
        self.assertEqual(last.snapshot.candidates[0]["id"], self.other_maintenance.pk)
        self.assertEqual(dispatch_one(**self.trigger), last)
        self.assertEqual(run_dispatch(), [])
        metadata = self.assert_one_assignment().metadata
        self.assertEqual(metadata["recommendation_id"], self.ticket.recommendations.get().pk)
        self.assertEqual(metadata["rule_version"], self.rule.pk)
        self.assertEqual(metadata["selection_reason"], last.reason)
        moved = transfer_ticket(ticket_id=self.ticket.pk, actor=self.admin, worker=self.maintenance,
                                reason="现场调整", version=self.ticket.repair_version)
        self.assertEqual(moved.current_assignee, self.maintenance)
        self.assertEqual(run_dispatch(), [])
        self.assertEqual(moved.history.filter(event_type="transferred").count(), 1)

    def test_takeover_survives_cancellation_rejection_and_stale_release(self):
        self.enable()
        self.client.force_login(self.admin)
        url = reverse("tickets:takeover", args=[self.ticket.pk])
        response = self.client.post(url, {"version": 1, "action": "takeover"}, follow=True)
        self.assertContains(response, "恢复自动排队")
        self.assertIsNone(dispatch_one(**self.trigger))
        application = submit_cancellation(ticket=self.queued, actor=self.student)
        self.assertEqual(run_dispatch(), [])
        review_cancellation(application=application, actor=self.admin, decision="rejected", reason="继续")
        self.assertEqual(run_dispatch(), [])
        self.client.post(url, {"version": 2, "action": "release"})
        self.assertEqual(run_dispatch(), [])
        self.ticket.refresh_from_db()
        self.client.post(url, {"version": self.ticket.repair_version, "action": "release"})
        call_command("dispatch_tickets", stdout=StringIO())
        self.assert_one_assignment()

    def test_skip_non_queue_frozen_and_terminal(self):
        pending = self.create_valid_ticket()
        orphan = self.create_valid_ticket()
        self.enable()
        Ticket.objects.filter(pk=orphan.pk).update(status="pending_work", department=self.department)
        application = submit_cancellation(ticket=self.queued, actor=self.student)
        self.assertIsNone(dispatch_one(**self.trigger))
        self.assertEqual(run_dispatch(), [])
        review_cancellation(application=application, actor=self.admin, decision="approved")
        self.assertEqual(run_dispatch(), [])
        pending.refresh_from_db()
        self.assertEqual(pending.status, "pending_acceptance")
        self.assertFalse(DispatchRecord.objects.exists())

    def test_changed_department_requeues_but_old_trigger_cannot_assign(self):
        self.enable()
        new = MaintenanceDepartment.objects.create(name="新部门")
        new.members.add(self.other_maintenance)
        transfer_ticket(ticket_id=self.ticket.pk, actor=self.admin, worker=None,
                        department=new, version=1, reason="调整部门")
        self.assertIsNone(dispatch_one(**self.trigger))
        self.assertEqual(run_dispatch()[0].snapshot.department, new)
        self.assert_one_assignment()
        self.assertEqual(self.ticket.current_assignee, self.other_maintenance)

    def test_new_rule_zero_pool_stays_manual_until_release(self):
        self.enable()
        updated = DispatchRule.objects.create(category=self.category, code=self.rule.code, skill="家具")
        record = dispatch_one(**self.trigger)
        self.assertEqual(record.outcome, "manual")
        self.assertEqual(record.rule_id, updated.pk)
        self.assertEqual(record.snapshot.candidates, [])
        self.assertEqual(dispatch_one(**self.trigger), record)
        DispatchRule.objects.create(category=self.category, code=self.rule.code, skill="线路")
        self.assertEqual(run_dispatch(), [])
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.awaiting_assignment)
        set_takeover(ticket_id=self.ticket.pk, actor=self.admin, takeover=False,
                     version=self.ticket.repair_version)
        self.assertEqual(run_dispatch()[0].outcome, "assigned")

    def test_dependency_failure_rolls_back_assignment_but_saves_evidence(self):
        self.enable()
        with self.assertLogs("tickets.auto_dispatch", "ERROR"), patch(
            "notifications.events.publish_history", side_effect=RuntimeError("private error")
        ):
            record = dispatch_one(**self.trigger)
        self.assertTrue(record.ticket.awaiting_assignment)
        self.assertEqual(record.outcome, "manual")
        self.assertNotIn("private error", record.reason)
        self.assertEqual(len(record.snapshot.candidates), 2)
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.awaiting_assignment)
        self.assertFalse(self.ticket.history.filter(event_type="assigned").exists())
        self.assertFalse(NotificationEvent.objects.filter(kind="assigned").exists())
        self.assertEqual(run_dispatch(), [])
        assign_queued_ticket(ticket_id=self.ticket.pk, actor=self.admin, worker=self.maintenance,
                             version=self.ticket.repair_version)
        self.assert_one_assignment()

    def test_recommendation_failure_and_revoked_authority(self):
        second = self.create_valid_ticket()
        self.enable()
        with self.assertLogs("tickets.auto_dispatch", "ERROR"), patch(
            "tickets.auto_dispatch.record_recommendation", side_effect=RuntimeError
        ):
            result = dispatch_one(**self.trigger)
        self.assertEqual(result.rule_id, self.rule.pk)
        self.assertEqual(result.outcome, "manual")
        second = self.queue(second)
        self.admin.is_active = False
        self.admin.save()
        result, = run_dispatch()
        self.assertEqual(result.ticket, second)
        self.assertIn("权限", result.reason)
        self.assertFalse(NotificationEvent.objects.filter(kind="assigned").exists())

    def test_candidate_rechecked_on_commit(self):
        self.enable()
        from .recommendations import record_recommendation

        def pause_after_ranking(*args):
            snapshot = record_recommendation(*args)
            WorkerAvailability.objects.create(worker=self.maintenance, accepting=False)
            return snapshot

        with patch("tickets.auto_dispatch.record_recommendation", side_effect=pause_after_ranking):
            record = dispatch_one(**self.trigger)
        self.assertEqual(record.outcome, "manual")
        self.assertEqual(record.snapshot.candidates[0]["id"], self.maintenance.pk)
        self.assertFalse(NotificationEvent.objects.filter(kind="assigned").exists())

    def test_manual_when_disabled_and_immediate_run_audits_actual_manager(self):
        second = self.create_valid_ticket()
        self.enable()
        second = self.queue(second)
        manager = type(self.admin).objects.create_user(
            username="second-admin", role="admin", approval_status="approved",
        )
        record, = run_dispatch(limit=1, initiated_by=manager)
        self.assertEqual(record.actor, manager)
        self.assertEqual(record.switch.actor, self.admin)
        self.assertEqual(self.assert_one_assignment().actor, manager)
        configure_dispatch(category_id=self.category.pk, actor=manager, enabled=False,
                           expected=self.switch.pk)
        self.assertEqual(run_dispatch(), [])
        result = assign_queued_ticket(ticket_id=second.pk, actor=manager, worker=self.other_maintenance,
                                      version=second.repair_version)
        self.assertEqual(result.current_assignee, self.other_maintenance)

    def test_disabled_department_and_removed_worker_without_department_change(self):
        assigned = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin,
                                            worker=self.maintenance)
        self.enable()
        transfer_ticket(ticket_id=assigned.pk, actor=self.admin, worker=None,
                        version=assigned.repair_version, reason="暂时撤下处理人")
        self.department.is_active = False
        self.department.save()
        record, = run_dispatch()
        self.assertEqual(record.ticket_id, self.ticket.pk)
        self.assertIn("部门已停用", record.reason)
        self.assertEqual(record.outcome, "manual")


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AutoDispatchConcurrencyTests(DispatchFixture, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()
        self.enable()

    def race(self, other):
        barrier = Barrier(2)

        def run(action):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return action()
            except RepairConflict:
                return None
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, [lambda: dispatch_one(**self.trigger), other]))

    def test_two_jobs_return_same_result(self):
        one, two = self.race(lambda: dispatch_one(**self.trigger))
        self.assertEqual(one, two)
        self.assertEqual(DispatchRecord.objects.count(), 1)
        self.assert_one_assignment()

    def test_race_manual_assignment(self):
        self.race(lambda: assign_queued_ticket(ticket_id=self.ticket.pk, actor=self.admin,
                                              version=1, worker=self.other_maintenance,
                                              selection_reason="现场值班"))
        self.assert_one_assignment()

    def test_race_takeover(self):
        self.race(lambda: set_takeover(ticket_id=self.ticket.pk, actor=self.admin,
                                      version=1, takeover=True))
        result = DispatchRecord.objects.get()
        if result.outcome == "takeover":
            self.assertEqual(run_dispatch(), [])
            self.assertFalse(NotificationEvent.objects.filter(kind="assigned").exists())
        else:
            self.assert_one_assignment()

    def test_race_cancellation(self):
        result, application = self.race(lambda: submit_cancellation(ticket=self.ticket, actor=self.student))
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.cancellation_pending)
        self.assertEqual(application.decision, "pending")
        self.assertEqual(run_dispatch(), [])
        if result:
            self.assert_one_assignment()
        else:
            self.assertTrue(self.ticket.awaiting_assignment)
            self.assertFalse(NotificationEvent.objects.filter(kind="assigned").exists())

    def test_race_department_change(self):
        new = MaintenanceDepartment.objects.create(name="新部门")
        result, moved = self.race(lambda: transfer_ticket(
            ticket_id=self.ticket.pk, actor=self.admin, worker=None,
            version=1, department=new, reason="改由新部门承办",
        ))
        if moved:
            self.assertIsNone(result)
            self.assertEqual(moved.department, new)
            self.assertTrue(moved.awaiting_assignment)
            self.assertFalse(NotificationEvent.objects.filter(kind="assigned").exists())
        else:
            self.assert_one_assignment()
            self.assertEqual(self.ticket.department, self.department)
