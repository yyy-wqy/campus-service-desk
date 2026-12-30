from django.test import TestCase
from django.urls import reverse

from .models import Ticket
from .repair_ui import workflow_summary
from .repair_services import start_repair, submit_repair_result, confirm_repair_result
from . import test_query_history as fixtures


class ProgressSummaryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        fixtures.TicketQueryHistoryTests.setUpTestData.__func__(cls)

    def test_stage_and_terminal_states(self):
        for status, index in [("pending_acceptance", 0), ("pending_work", 1),
                              ("in_progress", 2), ("pending_confirmation", 3),
                              ("completed", 4)]:
            with self.subTest(status=status):
                self.second.status = status
                summary = workflow_summary(self.second)
                self.assertEqual(summary["workflow_steps"][index]["state"], "current")
                self.assertEqual(sum(s["state"] == "current" for s in summary["workflow_steps"]), 1)
        for status in ("cancelled", "rejected"):
            self.second.status = status
            self.assertEqual(workflow_summary(self.second)["workflow_steps"], [])

    def test_queue_and_cancellation_are_not_reported_as_active_repair(self):
        self.second.refresh_from_db()
        self.second.current_assignee = None
        self.assertIn("等待分派", workflow_summary(self.second)["workflow_hint"])
        self.second.cancellation_pending = True
        self.assertIn("暂时冻结", workflow_summary(self.second)["workflow_hint"])

    def test_shared_layout_for_all_roles_and_closed_record_disclosures(self):
        for name, ticket in [("student_a", self.second), ("teacher", self.teacher_ticket),
                             ("worker_a", self.second), ("manager", self.second)]:
            with self.subTest(role=name):
                self.client.force_login(self.users[name])
                response = self.client.get(reverse("tickets:detail", args=[ticket.pk]))
                self.assertContains(response, 'aria-current="step"', count=1)
                self.assertContains(response, '<details class="record-disclosure">', count=3)
                self.assertNotContains(response, '<details class="record-disclosure" open')
                self.assertLess(response.content.index(b'id="workflow-heading"'),
                                response.content.index(b'class="detail-grid"'))

    def test_completed_ticket_hides_unavailable_action_cards(self):
        Ticket.objects.filter(pk=self.second.pk).update(status="completed")
        self.client.force_login(self.users["student_a"])
        response = self.client.get(reverse("tickets:detail", args=[self.second.pk]))
        self.assertContains(response, "报修人已确认解决，本工单已完成。")
        self.assertNotContains(response, 'id="repair-actions"')
        self.assertNotContains(response, '<h2>追加说明</h2>')
        self.assertContains(response, 'id="ticket-records"')

    def test_pending_result_and_rework_reason_are_visible_above_history(self):
        ticket = start_repair(ticket_id=self.second.pk, actor=self.users["worker_a"], version=0)
        ticket = submit_repair_result(ticket_id=ticket.pk, actor=self.users["worker_a"],
                                      version=ticket.repair_version, content="更换门锁后试用正常")
        self.client.force_login(self.users["student_a"])
        url = reverse("tickets:detail", args=[ticket.pk])
        response = self.client.get(url)
        self.assertContains(response, "去确认维修结果")
        html = response.content.decode()
        self.assertLess(html.index("更换门锁后试用正常"), html.index('id="ticket-records"'))
        confirm_repair_result(ticket_id=ticket.pk, actor=self.users["student_a"],
                              version=ticket.repair_version, result_id=ticket.repair_results.get().pk,
                              decision="unresolved", reason="门锁仍无法打开")
        response = self.client.get(url)
        self.assertContains(response, "已退回维修人员继续处理")
        html = response.content.decode()
        self.assertLess(html.index("门锁仍无法打开"), html.index('id="ticket-records"'))
