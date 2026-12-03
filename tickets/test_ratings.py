from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, close_old_connections, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from .models import RatingModeration, Ticket, TicketRating
from .rating_services import hide_comment, submit_rating, visible_ratings
from .services import accept_and_assign_ticket
from .tests import TicketFixtureMixin
from .transfer_services import transfer_ticket


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class RatingTests(TicketFixtureMixin, TestCase):
    def completed(self, transfer=False):
        ticket = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance)
        if transfer:
            ticket = transfer_ticket(ticket_id=ticket.pk, actor=self.admin, worker=self.other_maintenance,
                                     reason="换班", version=ticket.repair_version)
        Ticket.objects.filter(pk=ticket.pk).update(status=Ticket.Status.COMPLETED)
        ticket.refresh_from_db()
        return ticket

    def submit(self, ticket, **kwargs):
        values = dict(ticket_id=ticket.pk, actor=self.student, stars=5, comment="<script>alert(1)</script>")
        values.update(kwargs)
        return submit_rating(**values)

    def test_once_optional_comment_and_database_constraints(self):
        ticket = self.completed()
        rating = self.submit(ticket, comment="")
        self.assertEqual(rating.worker, self.maintenance)
        with self.assertRaises(ValidationError): self.submit(ticket)
        for stars in (0, 6, True, "5", None):
            with self.subTest(stars=stars), self.assertRaises(ValidationError): self.submit(ticket, stars=stars)
        for values in (dict(ticket=ticket, stars=5), dict(ticket=self.completed(), stars=6)):
            with self.assertRaises(IntegrityError), transaction.atomic():
                TicketRating.objects.create(reporter=self.student, worker=self.maintenance, **values)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.COMPLETED)
        self.assertFalse(hasattr(self.completed(), "rating"))

    def test_incomplete_other_reporter_and_revoked_account_denied(self):
        with self.assertRaises(PermissionDenied): self.submit(self.create_valid_ticket())
        ticket = self.completed()
        for actor in (self.teacher, self.maintenance, self.admin):
            with self.subTest(actor=actor.pk), self.assertRaises(PermissionDenied): self.submit(ticket, actor=actor)
        type(self.student).objects.filter(pk=self.student.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied): self.submit(ticket)

    def test_immutable_and_hide_preserves_original_with_audit(self):
        ticket = self.completed()
        rating = self.submit(ticket)
        with self.assertRaises(ValidationError): rating.save()
        with self.assertRaises(ValidationError): rating.delete()
        with self.assertRaises(ValidationError): TicketRating.objects.filter(pk=rating.pk).update(stars=1)
        with self.assertRaises(ValidationError): TicketRating.objects.all().delete()
        for reason in ("", "  ", None, "x" * 1001):
            with self.assertRaises(ValidationError): hide_comment(ticket_id=ticket.pk, actor=self.admin, reason=reason)
        with self.assertRaises(PermissionDenied): hide_comment(ticket_id=ticket.pk, actor=self.student, reason="不当内容")
        audit = hide_comment(ticket_id=ticket.pk, actor=self.admin, reason="不当内容")
        self.assertEqual(audit.actor, self.admin)
        self.assertIsNotNone(audit.created_at)
        rating.refresh_from_db()
        self.assertEqual(rating.stars, 5)
        self.assertIn("<script>", rating.comment)
        with self.assertRaises(ValidationError): audit.delete()
        with self.assertRaises(ValidationError): hide_comment(ticket_id=ticket.pk, actor=self.admin, reason="再次隐藏")

    def test_transfer_visibility_details_lists_and_direct_requests(self):
        ticket = self.completed(transfer=True)
        rating = self.submit(ticket)
        for actor in (self.student, self.other_maintenance, self.admin):
            self.assertTrue(visible_ratings(actor).filter(pk=rating.pk).exists())
            self.client.force_login(actor)
            response = self.client.get(reverse("tickets:detail", args=[ticket.pk]))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "&lt;script&gt;")
        for actor in (self.teacher, self.maintenance):
            self.assertFalse(visible_ratings(actor).exists())
            self.client.force_login(actor)
            self.assertEqual(self.client.get(reverse("tickets:detail", args=[ticket.pk])).status_code, 404)
            self.assertNotContains(self.client.get(reverse("tickets:list")), "alert(1)")
            self.assertEqual(self.client.post(reverse("tickets:rating_submit", args=[ticket.pk]), {"stars": 1}).status_code, 404)
            self.assertEqual(self.client.get(reverse("tickets:rating_audit", args=[ticket.pk])).status_code, 403)

    def test_hidden_text_not_in_ordinary_context_even_for_admin(self):
        ticket = self.completed()
        self.submit(ticket)
        hide_comment(ticket_id=ticket.pk, actor=self.admin, reason="不当内容")
        for actor in (self.student, self.maintenance, self.admin):
            self.client.force_login(actor)
            response = self.client.get(reverse("tickets:detail", args=[ticket.pk]))
            self.assertNotContains(response, "alert(1)")
            self.assertEqual(response.context["rating_data"]["comment"], "")
        response = self.client.get(reverse("tickets:rating_audit", args=[ticket.pk]))
        self.assertContains(response, "&lt;script&gt;")
        self.assertContains(response, "不当内容")
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_http_forms_methods_fields_and_csrf(self):
        ticket = self.completed()
        url = reverse("tickets:rating_submit", args=[ticket.pk])
        self.client.force_login(self.student)
        self.assertContains(self.client.get(reverse("tickets:detail", args=[ticket.pk])), "提交评价")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.put(url).status_code, 405)
        self.assertEqual(self.client.delete(url).status_code, 405)
        self.assertEqual(self.client.post(url, {"stars": 6}).status_code, 400)
        self.assertEqual(self.client.post(url, {"stars": 5, "worker": self.maintenance.pk}).status_code, 403)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.student)
        self.assertEqual(csrf_client.post(url, {"stars": 5}).status_code, 403)
        self.assertEqual(self.client.post(url, {"stars": 5, "comment": "满意"}).status_code, 302)
        self.assertEqual(self.client.post(url, {"stars": 1}).status_code, 400)
        hide_url = reverse("tickets:rating_hide", args=[ticket.pk])
        self.assertEqual(self.client.post(hide_url, {"reason": "隐藏"}).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(hide_url, {"reason": " "}).status_code, 400)
        self.assertEqual(self.client.post(hide_url, {"reason": "隐藏", "stars": 1}).status_code, 403)
        self.assertEqual(self.client.post(hide_url, {"reason": "隐藏"}).status_code, 302)

    def test_failed_moderation_does_not_change_original(self):
        ticket = self.completed()
        rating = self.submit(ticket)
        with patch("tickets.rating_services.RatingModeration.objects.create", side_effect=RuntimeError):
            with self.assertRaises(ValidationError): hide_comment(ticket_id=ticket.pk, actor=self.admin, reason="隐藏")
        self.assertFalse(RatingModeration.objects.exists())
        rating.refresh_from_db()
        self.assertEqual(rating.stars, 5)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class RatingConcurrencyTests(TransactionTestCase, TicketFixtureMixin):
    def setUp(self):
        super().setUp()
        TicketFixtureMixin.setUpTestData.__func__(type(self))
        self.ticket = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance)
        Ticket.objects.filter(pk=self.ticket.pk).update(status=Ticket.Status.COMPLETED)

    def test_two_simultaneous_submissions_only_one_wins(self):
        barrier = Barrier(2)
        def submit(stars):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                submit_rating(ticket_id=self.ticket.pk, actor=self.student, stars=stars)
                return True
            except ValidationError:
                return False
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, (4, 5))), [False, True])
        self.assertEqual(TicketRating.objects.filter(ticket=self.ticket).count(), 1)
