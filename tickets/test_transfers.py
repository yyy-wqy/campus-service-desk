from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from accounts.models import MaintenanceApplication
from .cancellations import submit_cancellation, review_cancellation
from .models import Ticket, TicketHistory
from .photo_services import read_photo
from .repair_services import (RepairConflict, add_repair_progress, start_repair,
                              submit_repair_result, confirm_repair_result)
from .services import accept_and_assign_ticket
from .tests import TicketFixtureMixin
from .test_photos import image_upload
from .transfer_services import transfer_ticket


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class TransferTests(TicketFixtureMixin, TestCase):
    def assigned(self, **kwargs):
        return accept_and_assign_ticket(ticket=self.create_valid_ticket(**kwargs),
                                        actor=self.admin, worker=self.maintenance)

    def transfer(self, ticket, **kwargs):
        values = dict(ticket_id=ticket.pk, actor=self.admin, worker=self.other_maintenance,
                      reason="更换值班人员", version=ticket.repair_version)
        values.update(kwargs)
        return transfer_ticket(**values)

    def test_filtered_task_count_follows_the_current_assignment(self):
        ticket = self.assigned()
        url = reverse("tickets:tasks")
        filters = {"q": ticket.number, "status": Ticket.Status.PENDING_WORK}
        self.client.force_login(self.maintenance)
        self.assertEqual(self.client.get(url, filters).context["page_obj"].paginator.count, 1)

        self.transfer(ticket)
        old_worker = self.client.get(url, {**filters, "current_assignee": self.other_maintenance.pk})
        self.assertEqual(old_worker.context["page_obj"].paginator.count, 0)
        self.assertEqual(list(old_worker.context["tickets"]), [])
        self.assertNotIn(
            (ticket.building_name_snapshot, ticket.building_name_snapshot),
            old_worker.context["query_form"].fields["building"].choices,
        )
        self.client.force_login(self.other_maintenance)
        new_worker = self.client.get(url, filters)
        self.assertEqual(new_worker.context["page_obj"].paginator.count, 1)
        self.assertEqual(list(new_worker.context["tickets"]), [ticket])

    def test_pending_and_in_progress_preserve_status_snapshots_and_records(self):
        for processing in (False, True):
            ticket = self.assigned()
            if processing:
                ticket = start_repair(ticket_id=ticket.pk, actor=self.maintenance,
                                      version=ticket.repair_version)
                ticket = add_repair_progress(ticket_id=ticket.pk, actor=self.maintenance,
                                             version=ticket.repair_version, content="已检查线路")
            before = ticket.repair_version
            updated = self.transfer(ticket)
            self.assertEqual(updated.status, ticket.status)
            self.assertEqual(updated.title, ticket.title)
            self.assertEqual(updated.building_name_snapshot, ticket.building_name_snapshot)
            self.assertEqual(updated.repair_version, before + 1)
            event = updated.history.get(event_type="transferred")
            self.assertEqual(event.actor, self.admin)
            self.assertEqual(event.metadata["previous_assignee_id"], self.maintenance.pk)
            self.assertEqual(event.metadata["assignee_id"], self.other_maintenance.pk)
            self.assertEqual(event.metadata["reason"], "更换值班人员")
            if processing:
                self.assertTrue(updated.repair_progress.filter(worker=self.maintenance).exists())

    def test_invalid_states_reasons_same_worker_and_roles(self):
        ticket = self.assigned()
        for reason in ("", "  ", "x" * 1001, None):
            with self.subTest(reason=reason), self.assertRaises(ValidationError):
                self.transfer(ticket, reason=reason)
        with self.assertRaises(ValidationError):
            self.transfer(ticket, worker=self.maintenance)
        for actor in (self.student, self.teacher, self.maintenance):
            with self.subTest(actor=actor.pk), self.assertRaises(PermissionDenied):
                self.transfer(ticket, actor=actor)
        for state in ("pending_acceptance", "pending_confirmation", "completed", "cancelled", "rejected"):
            Ticket.objects.filter(pk=ticket.pk).update(
                status=state, current_assignee=None if state in {"pending_acceptance", "rejected"} else self.maintenance)
            with self.subTest(state=state), self.assertRaises(RepairConflict):
                self.transfer(ticket)
        self.assertFalse(ticket.history.filter(event_type="transferred").exists())

    def test_missing_or_stale_version_cannot_reassign(self):
        ticket = self.assigned()
        for version in (None, -1, True, "0"):
            with self.assertRaises(ValidationError): self.transfer(ticket, version=version)
        self.transfer(ticket)
        with self.assertRaises(RepairConflict): self.transfer(ticket)
        self.assertEqual(ticket.history.filter(event_type="transferred").count(), 1)

    def test_target_and_manager_are_rechecked_from_database(self):
        ticket = self.assigned()
        type(self.other_maintenance).objects.filter(pk=self.other_maintenance.pk).update(is_active=False)
        with self.assertRaises(ValidationError): self.transfer(ticket)
        type(self.other_maintenance).objects.filter(pk=self.other_maintenance.pk).update(is_active=True)
        MaintenanceApplication.objects.filter(worker=self.other_maintenance).update(status="pending")
        with self.assertRaises(ValidationError): self.transfer(ticket)
        with self.assertRaises(ValidationError): self.transfer(ticket, worker=self.student)
        type(self.admin).objects.filter(pk=self.admin.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied): self.transfer(ticket)

    def test_cancel_pending_freezes_and_rejection_restores_with_new_version(self):
        ticket = self.assigned()
        application = submit_cancellation(ticket=ticket, actor=self.student)
        ticket.refresh_from_db()
        with self.assertRaises(RepairConflict): self.transfer(ticket)
        review_cancellation(application=application, actor=self.admin, decision="rejected", reason="继续维修")
        with self.assertRaises(RepairConflict): self.transfer(ticket)
        ticket.refresh_from_db()
        self.assertEqual(self.transfer(ticket).current_assignee_id, self.other_maintenance.pk)

    def test_history_failure_rolls_back_owner_and_version(self):
        ticket = self.assigned()
        before = ticket.repair_version
        with patch.object(TicketHistory.objects, "create", side_effect=RuntimeError("failure")):
            with self.assertRaises(ValidationError): self.transfer(ticket)
        ticket.refresh_from_db()
        self.assertEqual(ticket.current_assignee_id, self.maintenance.pk)
        self.assertEqual(ticket.repair_version, before)

    def test_form_and_http_permissions_csrf_and_forged_fields(self):
        ticket = self.assigned()
        url = reverse("tickets:transfer", args=[ticket.pk])
        data = dict(worker=self.other_maintenance.pk, reason="值班变动", version=ticket.repair_version)
        self.client.force_login(self.student)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertContains(self.client.get(reverse("tickets:detail", args=[ticket.pk])), "确认转派")
        self.assertEqual(self.client.post(url, {**data, "status": "completed"}).status_code, 403)
        from django.test import Client
        secured = Client(enforce_csrf_checks=True); secured.force_login(self.admin)
        self.assertEqual(secured.post(url, data).status_code, 403)
        self.assertContains(self.client.post(url, {**data, "reason": ""}), "这个字段是必填项")
        self.assertEqual(self.client.post(url, data).status_code, 302)

    def test_old_worker_loses_all_current_access_and_new_worker_continues(self):
        with TemporaryDirectory() as folder, override_settings(
            PRIVATE_DOCUMENT_ROOT=Path(folder)/"private", MEDIA_ROOT=Path(folder)/"media"
        ):
            ticket = self.assigned(photos=[image_upload()])
            ticket = start_repair(ticket_id=ticket.pk, actor=self.maintenance, version=ticket.repair_version)
            old_version = ticket.repair_version
            ticket = self.transfer(ticket)
            with self.assertRaises(PermissionDenied):
                submit_repair_result(ticket_id=ticket.pk, actor=self.maintenance,
                                     version=old_version, content="旧页面结果")
            with self.assertRaises(PermissionDenied):
                read_photo(photo_id=ticket.photos.get().pk, actor=self.maintenance)
            for user, code in ((self.maintenance, 404), (self.other_maintenance, 200)):
                self.client.force_login(user)
                self.assertEqual(self.client.get(reverse("tickets:detail", args=[ticket.pk])).status_code, code)
                self.assertEqual(self.client.get(reverse("tickets:photo_read", args=[ticket.photos.get().pk])).status_code, code)
                listing = self.client.get(reverse("tickets:tasks"))
                self.assertEqual(ticket in list(listing.context["tickets"]), code == 200)
            ticket = submit_repair_result(ticket_id=ticket.pk, actor=self.other_maintenance,
                                          version=ticket.repair_version, content="新人员完成维修")
            self.assertEqual(ticket.status, "pending_confirmation")

    def test_conflict_preserves_reason_and_pending_hides_entry(self):
        ticket = self.assigned()
        self.client.force_login(self.admin)
        ticket = start_repair(ticket_id=ticket.pk, actor=self.maintenance, version=ticket.repair_version)
        response = self.client.post(reverse("tickets:transfer", args=[ticket.pk]), {
            "worker": self.other_maintenance.pk, "version": ticket.repair_version - 1,
            "reason": "需要保留的原因草稿"})
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "需要保留的原因草稿", status_code=409)
        submit_cancellation(ticket=ticket, actor=self.student)
        response = self.client.get(reverse("tickets:detail", args=[ticket.pk]))
        self.assertContains(response, "取消申请待审核，暂不能转派")
        self.assertNotContains(response, "确认转派")

    def test_multi_round_results_survive_and_assignment_time_uses_latest_transfer(self):
        ticket = self.assigned()
        ticket = start_repair(ticket_id=ticket.pk, actor=self.maintenance, version=ticket.repair_version)
        ticket = submit_repair_result(ticket_id=ticket.pk, actor=self.maintenance,
                                     version=ticket.repair_version, content="第一轮结果")
        result = ticket.repair_results.get()
        ticket = confirm_repair_result(ticket_id=ticket.pk, actor=self.student, version=ticket.repair_version,
                                      result_id=result.pk, decision="unresolved", reason="仍有故障")
        ticket = self.transfer(ticket)
        ticket = self.transfer(ticket, worker=self.maintenance)
        self.client.force_login(self.maintenance)
        listed = list(self.client.get(reverse("tickets:tasks")).context["tickets"])[0]
        latest = ticket.history.filter(event_type="transferred").last()
        self.assertEqual(listed.latest_assigned_at, latest.created_at)
        self.assertEqual(ticket.repair_results.get().content, "第一轮结果")
        self.assertTrue(result.confirmation.reason)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class TransferConcurrencyTests(TransactionTestCase, TicketFixtureMixin):
    def setUp(self):
        super().setUp()
        TicketFixtureMixin.setUpTestData.__func__(type(self))
        self.ticket = accept_and_assign_ticket(ticket=self.create_valid_ticket(),
                                              actor=self.admin, worker=self.maintenance)

    def race(self, first, second):
        barrier = Barrier(2)
        def call(action):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                action()
                return True
            except (ValidationError, PermissionDenied): return False
            finally: close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(call, [first, second]))

    def transfer(self):
        return transfer_ticket(ticket_id=self.ticket.pk, actor=self.admin, worker=self.other_maintenance,
                               reason="更换人员", version=self.ticket.repair_version)

    def test_duplicate_transfers_only_one_succeeds(self):
        self.assertEqual(sorted(self.race(self.transfer, self.transfer)), [False, True])
        self.assertEqual(self.ticket.history.filter(event_type="transferred").count(), 1)

    def test_start_and_transfer_cannot_both_use_old_version(self):
        results = self.race(self.transfer, lambda: start_repair(
            ticket_id=self.ticket.pk, actor=self.maintenance, version=self.ticket.repair_version))
        self.assertEqual(sorted(results), [False, True])

    def test_cancellation_and_transfer_leave_consistent_owner_and_freeze(self):
        results = self.race(self.transfer, lambda: submit_cancellation(ticket=self.ticket, actor=self.student))
        self.assertTrue(results[1])
        self.ticket.refresh_from_db()
        self.assertTrue(self.ticket.cancellation_pending)
        self.assertEqual(self.ticket.current_assignee_id,
                         self.other_maintenance.pk if results[0] else self.maintenance.pk)

    def test_result_and_transfer_cannot_both_use_old_version(self):
        self.ticket = start_repair(ticket_id=self.ticket.pk, actor=self.maintenance,
                                   version=self.ticket.repair_version)
        outcomes = self.race(self.transfer, lambda: submit_repair_result(
            ticket_id=self.ticket.pk, actor=self.maintenance,
            version=self.ticket.repair_version, content="维修结果"))
        self.assertEqual(sorted(outcomes), [False, True])
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.repair_results.count(), 0 if outcomes[0] else 1)

    def test_cancellation_review_invalidates_old_transfer_form(self):
        application = submit_cancellation(ticket=self.ticket, actor=self.student)
        self.ticket.refresh_from_db()
        outcomes = self.race(self.transfer, lambda: review_cancellation(
            application=application, actor=self.admin, decision="rejected", reason="继续维修"))
        self.assertEqual(outcomes, [False, True])
        self.ticket.refresh_from_db()
        self.assertFalse(self.ticket.cancellation_pending)
        self.assertEqual(self.ticket.current_assignee_id, self.maintenance.pk)
