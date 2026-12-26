from datetime import timedelta

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import MaintenanceMaterial, MaintenanceReview
from locations.models import MaintenanceDepartment
from .models import DispatchRule, Ticket, WorkerAvailability
from .recommendations import record_recommendation
from .services import accept_and_assign_ticket
from .tests import TicketFixtureMixin
from .transfer_services import assign_queued_ticket, transfer_ticket


class RecommendationFixtureMixin(TicketFixtureMixin):
    def setUp(self):
        self.ticket = self.create_valid_ticket()
        self.rule = DispatchRule.objects.create(category=self.category, skill="线路",
                                               code=MaintenanceMaterial.Code.ELECTRICAL)
        self.materials = {}
        for worker in (self.maintenance, self.other_maintenance):
            application = worker.qualification_application
            material = MaintenanceMaterial.objects.create(
                application=application, qualification_code=self.rule.code, skills="线路检测",
                name="模拟资质", category="qualification", direction="电气", issuer="模拟机构",
                certificate_number="模拟编号", issued_on=timezone.localdate() - timedelta(days=10),
                expires_on=timezone.localdate() + timedelta(days=10), storage_name=str(worker.pk), size=1,
            )
            review = MaintenanceReview.objects.create(application=application, reviewer=self.admin,
                                                      version=application.version, result="approved")
            review.materials.add(material)
            self.materials[worker.pk] = material


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class RecommendationTests(RecommendationFixtureMixin, TestCase):
    def recommend(self):
        return record_recommendation(self.ticket, self.department, self.admin)

    def test_order_department_and_historical_evidence(self):
        tied = self.recommend()
        self.assertEqual([row["id"] for row in tied.candidates],
                         sorted([self.maintenance.pk, self.other_maintenance.pk]))
        self.assertEqual(tied.candidates, self.recommend().candidates)
        accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin,
                                 worker=self.maintenance, department=self.department)
        result = self.recommend()
        self.assertEqual([(r["id"], r["load"]) for r in result.candidates],
                         [(self.other_maintenance.pk, 0), (self.maintenance.pk, 1)])
        other = MaintenanceDepartment.objects.create(name="其他部门")
        self.assertEqual(record_recommendation(self.ticket, other, self.admin).candidates, [])
        DispatchRule.objects.create(category=self.category, code=self.rule.code, skill="机械维修")
        self.assertFalse(self.recommend().candidates)
        result.refresh_from_db()
        self.assertEqual(result.rule_id, self.rule.pk)
        self.assertEqual(len(result.candidates), 2)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, Ticket.Status.PENDING_ACCEPTANCE)
        self.assertIsNone(self.ticket.current_assignee_id)

    def test_stale_pages_and_manual_queue(self):
        self.assertEqual(len(self.recommend().candidates), 2)
        self.maintenance.is_active = False
        self.maintenance.save()
        with self.assertRaises(ValidationError):
            accept_and_assign_ticket(ticket=self.ticket, actor=self.admin, worker=self.maintenance)
        material = self.materials[self.other_maintenance.pk]
        material.expires_on = timezone.localdate() - timedelta(days=1)
        material.save()
        ticket = accept_and_assign_ticket(ticket=self.ticket, actor=self.admin, worker=None)
        for action in (
            lambda: assign_queued_ticket(ticket_id=ticket.pk, actor=self.admin,
                                         worker=self.other_maintenance, version=ticket.repair_version),
            lambda: transfer_ticket(ticket_id=ticket.pk, actor=self.admin, worker=self.other_maintenance,
                                    reason="模拟转派", version=ticket.repair_version),
        ):
            with self.assertRaises(ValidationError):
                action()
        self.assertFalse(self.recommend().candidates)
        ticket.refresh_from_db()
        self.assertTrue(ticket.awaiting_assignment)

    def test_public_entry_permissions_and_availability(self):
        WorkerAvailability.objects.create(worker=self.maintenance, accepting=False)
        url = reverse("tickets:recommend", args=[self.ticket.pk])
        self.client.force_login(self.student)
        self.assertEqual(self.client.post(url, {"department": self.department.pk}).status_code, 403)
        self.assertFalse(self.ticket.recommendations.exists())
        self.client.force_login(self.admin)
        response = self.client.post(url, {"department": self.department.pk}, follow=True)
        self.assertContains(response, self.rule.skill)
        self.assertEqual([r["id"] for r in self.ticket.recommendations.get().candidates],
                         [self.other_maintenance.pk])

    def test_higher_load_choice_requires_reason_and_records_version(self):
        accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin,
                                 worker=self.maintenance, department=self.department)
        with self.assertRaises(ValidationError):
            accept_and_assign_ticket(ticket=self.ticket, actor=self.admin, worker=self.maintenance)
        self.assertFalse(self.ticket.recommendations.exists())
        result = accept_and_assign_ticket(ticket=self.ticket, actor=self.admin, worker=self.maintenance,
                                          selection_reason="需要延续现场处理")
        metadata = result.history.get(event_type="assigned").metadata
        self.assertEqual(metadata["rule_version"], self.rule.pk)
        self.assertEqual(metadata["selection_reason"], "需要延续现场处理")
        self.assertEqual(metadata["recommendation_id"], result.recommendations.get().pk)

    def test_confirmation_counts_toward_load(self):
        assigned = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin,
                                            worker=self.maintenance)
        Ticket.objects.filter(pk=assigned.pk).update(status=Ticket.Status.PENDING_CONFIRMATION)
        self.assertEqual([(r["id"], r["load"]) for r in self.recommend().candidates],
                         [(self.other_maintenance.pk, 0), (self.maintenance.pk, 1)])

    def test_effective_assignment_history_breaks_load_ties(self):
        a, b = self.maintenance, self.other_maintenance
        first = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=a)
        Ticket.objects.filter(pk=first.pk).update(status=Ticket.Status.COMPLETED)
        rows = self.recommend().candidates
        self.assertEqual([r["id"] for r in rows], [b.pk, a.pk])
        self.assertIsNone(rows[0]["last_assignment"])
        queued = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=None)
        moved = transfer_ticket(ticket_id=queued.pk, actor=self.admin, worker=b, reason="转派",
                                version=queued.repair_version)
        Ticket.objects.filter(pk=moved.pk).update(status=Ticket.Status.COMPLETED)
        rows = self.recommend().candidates
        self.assertEqual([r["id"] for r in rows], [a.pk, b.pk])
        self.assertLess(rows[0]["last_assignment"], rows[1]["last_assignment"])

        # A department-only change for A must not move A behind B.
        Ticket.objects.filter(pk=first.pk).update(status=Ticket.Status.PENDING_WORK)
        other = MaintenanceDepartment.objects.create(name="协作部门")
        other.members.add(a)
        transfer_ticket(ticket_id=first.pk, actor=self.admin, worker=a, department=other,
                        reason="部门调整", version=first.repair_version)
        Ticket.objects.filter(pk=first.pk).update(status=Ticket.Status.COMPLETED)
        self.assertEqual(self.recommend().candidates, rows)

    def test_zero_candidate_reasons_are_saved_and_rendered(self):
        for worker in (self.maintenance, self.other_maintenance):
            WorkerAvailability.objects.create(worker=worker, accepting=False)
        paused = self.recommend()
        WorkerAvailability.objects.update(accepting=True)
        MaintenanceMaterial.objects.update(expires_on=timezone.localdate() - timedelta(days=1))
        expired = self.recommend()
        self.assertEqual(paused.candidates, expired.candidates)
        self.assertEqual(expired.candidates, [])
        self.client.force_login(self.admin)
        response = self.client.get(reverse("tickets:detail", args=[self.ticket.pk]))
        self.assertContains(response, "暂停接单：2 人")
        self.assertContains(response, "缺少当前有效的所需资质（含过期或已撤销）：2 人")
        self.assertNotIn("暂停接单", expired.explanation)

    def check_tied_override(self, *, queued):
        previous = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin,
                                            worker=self.maintenance)
        Ticket.objects.filter(pk=previous.pk).update(status=Ticket.Status.COMPLETED)
        ticket = self.ticket
        if queued:
            ticket = accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=None)
        candidates = self.recommend().candidates
        self.assertEqual([(row["id"], row["load"]) for row in candidates],
                         [(self.other_maintenance.pk, 0), (self.maintenance.pk, 0)])
        url = reverse("tickets:assign_queued" if queued else "tickets:accept", args=[ticket.pk])
        self.client.force_login(self.admin)
        data = {"worker": self.maintenance.pk, "version": ticket.repair_version}
        if not queued:
            data["department"] = self.department.pk
        response = self.client.post(url, {**data, "selection_reason": "  "}, follow=True)
        self.assertContains(response, "跳过本次推荐首选时，请填写分派原因")
        ticket.refresh_from_db()
        self.assertIsNone(ticket.current_assignee_id)
        self.assertEqual(ticket.repair_version, data["version"])
        self.assertFalse(ticket.history.filter(event_type="assigned").exists())
        self.client.post(url, {**data, "selection_reason": "熟悉现场线路"})
        ticket.refresh_from_db()
        self.assertEqual(ticket.current_assignee_id, self.maintenance.pk)
        self.assertEqual(ticket.history.get(event_type="assigned").metadata["selection_reason"],
                         "熟悉现场线路")

    def test_first_assignment_skipping_tied_first_choice_requires_reason(self):
        self.check_tied_override(queued=False)

    def test_queue_assignment_skipping_tied_first_choice_requires_reason(self):
        self.check_tied_override(queued=True)
