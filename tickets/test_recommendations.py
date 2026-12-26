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


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class RecommendationTests(TicketFixtureMixin, TestCase):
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
