from datetime import timedelta
from io import StringIO
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from chat.services import send_message
from tickets.models import Ticket
from tickets.services import accept_and_assign_ticket
from tickets.tests import TicketFixtureMixin
from .contracts import (
    DeliveryKey,
    DeliveryResult,
    DeliveryStatus,
    VerifiedDeliveryLookup,
)
from .delivery import (
    DeliveryReceiptMismatch,
    NotificationEmailDisabled,
    apply_delivery_receipt,
    dispatch_due_deliveries,
    process_delivery,
    reconcile_delivery,
)
from .models import (
    Notification,
    NotificationDelivery,
    NotificationDeliveryAttempt,
    NotificationEvent,
    NotificationPreference,
)
from .services import deliver


def assign_test_emails(fixture):
    for user, email in (
        (fixture.student, "student@example.invalid"),
        (fixture.teacher, "teacher@example.invalid"),
        (fixture.maintenance, "maintenance-one@example.invalid"),
        (fixture.other_maintenance, "maintenance-two@example.invalid"),
        (fixture.admin, "admin@example.invalid"),
    ):
        User.objects.filter(pk=user.pk).update(email=email)
        user.email = email


class DeliveryFixtureMixin(TicketFixtureMixin):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        assign_test_emails(cls)

    def event_for(self, recipient=None, *, kind="result", ticket=None, key=None):
        recipient = recipient or self.student
        ticket = ticket or self.create_valid_ticket()
        event = deliver(
            event_key=key or f"delivery-test:{uuid4()}",
            kind=kind,
            recipient_ids=[recipient.pk],
            ticket_id=ticket.pk,
        )
        return ticket, event, event.external_deliveries.get(recipient=recipient)

    def assigned_event_for_maintenance(self):
        ticket = self.create_valid_ticket()
        Ticket.objects.filter(pk=ticket.pk).update(
            status=Ticket.Status.PENDING_WORK,
            current_assignee=self.maintenance,
        )
        event = deliver(
            event_key=f"delivery-test:{uuid4()}",
            kind="assigned",
            recipient_ids=[self.maintenance.pk],
            ticket_id=ticket.pk,
        )
        return ticket, event, event.external_deliveries.get(recipient=self.maintenance)


class ScriptedProvider:
    idempotent_retry_supported = False

    def __init__(self, responses=None, lookups=None, idempotent=False):
        self.responses = list(responses or [])
        self.lookups = list(lookups or [])
        self.requests = []
        self.lookup_calls = []
        self.in_atomic = []
        self.idempotent_retry_supported = idempotent

    @staticmethod
    def _result(key, item):
        if item == "raise":
            raise RuntimeError("private provider response detail")
        status = item[0]
        reference = item[1] if len(item) > 1 else None
        retry_after = item[2] if len(item) > 2 else None
        failure_code = item[3] if len(item) > 3 else ""
        return DeliveryResult(key, status, reference, retry_after, failure_code)

    def send(self, request):
        self.requests.append(request)
        self.in_atomic.append(connection.in_atomic_block)
        if not self.responses:
            return DeliveryResult(request.key, DeliveryStatus.ACCEPTED, f"ref-{len(self.requests)}")
        return self._result(request.key, self.responses.pop(0))

    def lookup(self, delivery):
        self.lookup_calls.append(delivery)
        if not self.lookups:
            return None
        item = self.lookups.pop(0)
        if item is None:
            return None
        return VerifiedDeliveryLookup(self._result(delivery.key, item))


DELIVERY_SETTINGS = dict(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    NOTIFICATION_EMAIL_ENABLED=True,
    NOTIFICATION_EMAIL_PROVIDER="notifications.providers.SimulatedNotificationProvider",
    NOTIFICATION_EMAIL_HOURLY_LIMIT=1000,
    NOTIFICATION_EMAIL_DAILY_LIMIT=1000,
    NOTIFICATION_EMAIL_MAX_RETRIES=3,
    NOTIFICATION_EMAIL_RETRY_DELAYS_SECONDS=(60, 300, 1800),
    NOTIFICATION_EMAIL_EXPIRY_SECONDS=24 * 60 * 60,
    NOTIFICATION_EMAIL_SENDING_TIMEOUT_SECONDS=300,
)


@override_settings(**DELIVERY_SETTINGS)
class DeliveryPolicyTests(DeliveryFixtureMixin, TestCase):
    def test_committed_intent_is_delivered_with_generic_request_only(self):
        provider = ScriptedProvider()
        ticket, event, delivery = self.event_for()
        self.assertEqual(delivery.status, NotificationDelivery.Status.PENDING)
        summary = dispatch_due_deliveries(provider, now=timezone.now())
        self.assertEqual(summary["outcomes"], {"accepted": 1})
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.ACCEPTED)
        self.assertEqual(delivery.attempts, 1)
        self.assertTrue(delivery.provider_reference.startswith("ref-"))
        request = provider.requests[0]
        self.assertEqual(request.key, DeliveryKey(event.pk, self.student.pk, "email"))
        self.assertEqual(request.template, "generic_update")
        notification = Notification.objects.get(event=event, recipient=self.student)
        self.assertEqual(request.portal_url, reverse("notifications:detail", args=[notification.pk]))
        self.assertNotIn(self.student.email, repr(request))

    def test_replay_does_not_extend_recipients_or_duplicate_email(self):
        provider = ScriptedProvider()
        ticket, event, delivery = self.event_for(key="delivery-test:replay")
        replay = deliver(
            event_key=event.event_key,
            kind="result",
            recipient_ids=[self.teacher.pk],
            ticket_id=ticket.pk,
        )
        self.assertEqual(replay.pk, event.pk)
        self.assertEqual(event.external_deliveries.count(), 1)
        dispatch_due_deliveries(provider, now=timezone.now())
        self.assertEqual(len(provider.requests), 1)
        self.assertEqual(provider.requests[0].key.recipient_id, self.student.pk)

    def test_rollback_removes_intent_and_dispatch_sends_nothing(self):
        ticket = self.create_valid_ticket()
        before = NotificationDelivery.objects.count()
        with self.assertRaises(RuntimeError), transaction.atomic():
            deliver(
                event_key="delivery-test:rollback",
                kind="result",
                recipient_ids=[self.student.pk],
                ticket_id=ticket.pk,
            )
            raise RuntimeError("business rollback")
        self.assertEqual(NotificationDelivery.objects.count(), before)
        provider = ScriptedProvider()
        summary = dispatch_due_deliveries(provider, now=timezone.now())
        self.assertEqual(summary["processed"], 0)
        self.assertEqual(provider.requests, [])

    def test_preference_account_address_and_permission_are_rechecked(self):
        provider = ScriptedProvider()
        NotificationPreference.objects.create(user=self.student, business_email_enabled=False)
        _, event, delivery = self.event_for()
        dispatch_due_deliveries(provider, now=timezone.now())
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.SUPPRESSED)
        self.assertEqual(delivery.failure_reason, "preference_disabled")
        self.assertEqual(delivery.attempts, 0)
        self.assertTrue(Notification.objects.filter(event=event, recipient=self.student).exists())
        NotificationPreference.objects.filter(user=self.student).update(business_email_enabled=True)
        dispatch_due_deliveries(provider, now=timezone.now())
        self.assertEqual(provider.requests, [])

        _, _, no_email = self.event_for()
        User.objects.filter(pk=self.student.pk).update(email="")
        dispatch_due_deliveries(provider, now=timezone.now())
        no_email.refresh_from_db()
        self.assertEqual(no_email.failure_reason, "email_missing")

        _, _, inactive = self.event_for()
        User.objects.filter(pk=self.student.pk).update(is_active=False)
        dispatch_due_deliveries(provider, now=timezone.now())
        inactive.refresh_from_db()
        self.assertEqual(inactive.failure_reason, "account_inactive")
        User.objects.filter(pk=self.student.pk).update(is_active=True, email="student@example.invalid")

        ticket, _, assigned = self.assigned_event_for_maintenance()
        Ticket.objects.filter(pk=ticket.pk).update(current_assignee=self.other_maintenance)
        dispatch_due_deliveries(provider, now=timezone.now())
        assigned.refresh_from_db()
        self.assertEqual(assigned.failure_reason, "permission_lost")
        self.assertEqual(provider.requests, [])

    @override_settings(NOTIFICATION_EMAIL_ENABLED=False)
    def test_global_switch_stops_sending_without_discarding_intents(self):
        _, _, delivery = self.event_for()
        provider = ScriptedProvider()
        with self.assertRaises(NotificationEmailDisabled):
            dispatch_due_deliveries(provider, now=timezone.now())
        self.assertEqual(process_delivery(delivery.pk, provider, now=timezone.now()), "channel_disabled")
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.PENDING)
        self.assertEqual(provider.requests, [])

    def test_retry_schedule_reaches_the_configured_limit(self):
        now = timezone.now()
        provider = ScriptedProvider(responses=[(DeliveryStatus.RETRYABLE_FAILURE, None, None, "temporary")] * 4)
        _, _, delivery = self.event_for()
        dispatch_due_deliveries(provider, now=now)
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.attempts, delivery.next_retry_at),
                         (NotificationDelivery.Status.RETRYABLE_FAILURE, 1, now + timedelta(seconds=60)))
        self.assertEqual(delivery.failure_reason, "temporary")
        dispatch_due_deliveries(provider, now=now + timedelta(seconds=59))
        self.assertEqual(len(provider.requests), 1)
        dispatch_due_deliveries(provider, now=now + timedelta(seconds=60))
        delivery.refresh_from_db()
        self.assertEqual(delivery.attempts, 2)
        self.assertEqual(delivery.next_retry_at, now + timedelta(seconds=60 + 300))
        dispatch_due_deliveries(provider, now=now + timedelta(seconds=360))
        delivery.refresh_from_db()
        self.assertEqual(delivery.attempts, 3)
        self.assertEqual(delivery.next_retry_at, now + timedelta(seconds=360 + 1800))
        dispatch_due_deliveries(provider, now=now + timedelta(seconds=2160))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.PERMANENT_FAILURE)
        self.assertEqual(delivery.failure_reason, "retry_exhausted")
        self.assertEqual(delivery.attempts, 4)
        self.assertIsNone(delivery.next_retry_at)
        dispatch_due_deliveries(provider, now=now + timedelta(days=2))
        self.assertEqual(len(provider.requests), 4)

    def test_retry_after_is_kept_when_later_and_never_later_than_expiry(self):
        now = timezone.now()
        suggested = now + timedelta(hours=2)
        provider = ScriptedProvider(responses=[(DeliveryStatus.RETRYABLE_FAILURE, None, suggested, "temp")])
        _, _, delivery = self.event_for()
        dispatch_due_deliveries(provider, now=now)
        delivery.refresh_from_db()
        self.assertEqual(delivery.next_retry_at, suggested)

        provider = ScriptedProvider(responses=[(DeliveryStatus.RETRYABLE_FAILURE, None, now + timedelta(seconds=5), "temp")])
        _, _, earlier = self.event_for()
        dispatch_due_deliveries(provider, now=now)
        earlier.refresh_from_db()
        self.assertEqual(earlier.next_retry_at, now + timedelta(seconds=60))

        provider = ScriptedProvider(responses=[(DeliveryStatus.RETRYABLE_FAILURE, None, now + timedelta(hours=25), "temp")])
        _, _, expired = self.event_for()
        dispatch_due_deliveries(provider, now=now)
        expired.refresh_from_db()
        self.assertEqual(expired.status, NotificationDelivery.Status.PERMANENT_FAILURE)
        self.assertEqual(expired.failure_reason, "retry_expired")
        self.assertTrue(expired.manual_review)

    def test_unknown_result_waits_for_trusted_temporary_rejection(self):
        now = timezone.now()
        suggested = now + timedelta(minutes=10)
        provider = ScriptedProvider(
            responses=[(DeliveryStatus.UNKNOWN, None, None, "lost_response")],
            lookups=[(DeliveryStatus.RETRYABLE_FAILURE, None, suggested, "temporary_rejected")],
        )
        _, _, delivery = self.event_for()
        dispatch_due_deliveries(provider, now=now)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.RETRYABLE_FAILURE)
        self.assertEqual(delivery.next_retry_at, suggested)
        self.assertEqual(delivery.failure_reason, "temporary_rejected")
        self.assertEqual(delivery.attempts, 1)
        self.assertEqual(len(provider.lookup_calls), 1)
        dispatch_due_deliveries(provider, now=now + timedelta(minutes=9))
        self.assertEqual(len(provider.requests), 1)
        dispatch_due_deliveries(provider, now=suggested)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.ACCEPTED)
        self.assertEqual(len(provider.requests), 2)

    def test_unknown_without_evidence_goes_to_manual_review(self):
        now = timezone.now()
        provider = ScriptedProvider(
            responses=[(DeliveryStatus.UNKNOWN, None, None, "lost_response")],
            lookups=[None],
        )
        _, _, delivery = self.event_for()
        dispatch_due_deliveries(provider, now=now)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.UNKNOWN)
        self.assertEqual(delivery.failure_reason, "lost_response")
        self.assertTrue(delivery.manual_review)
        self.assertIsNone(delivery.next_retry_at)
        dispatch_due_deliveries(provider, now=now + timedelta(hours=1))
        self.assertEqual(len(provider.requests), 1)

        resolver = ScriptedProvider(lookups=[(DeliveryStatus.DELIVERED, "late-ref")])
        resolved = reconcile_delivery(delivery.pk, resolver, now=now + timedelta(minutes=5))
        self.assertEqual(resolved.status, NotificationDelivery.Status.DELIVERED)
        self.assertEqual(resolved.provider_reference, "late-ref")

    def test_stale_sending_claim_is_recovered_without_a_blind_resend(self):
        now = timezone.now()
        _, _, delivery = self.event_for()
        stale_at = now - timedelta(minutes=10)
        NotificationDelivery.objects.filter(pk=delivery.pk).update(
            status=NotificationDelivery.Status.SENDING,
            attempts=1,
            first_attempt_at=stale_at,
            last_attempt_at=stale_at,
            expires_at=stale_at + timedelta(hours=24),
        )
        provider = ScriptedProvider(lookups=[None])
        summary = dispatch_due_deliveries(provider, now=now)
        delivery.refresh_from_db()
        self.assertEqual(summary["recovered"], 1)
        self.assertEqual(delivery.status, NotificationDelivery.Status.UNKNOWN)
        self.assertTrue(delivery.manual_review)
        self.assertEqual(delivery.attempts, 1)
        self.assertEqual(provider.requests, [])

    def test_stale_sending_claim_can_be_resolved_by_a_trusted_lookup(self):
        now = timezone.now()
        _, _, delivery = self.event_for()
        stale_at = now - timedelta(minutes=10)
        NotificationDelivery.objects.filter(pk=delivery.pk).update(
            status=NotificationDelivery.Status.SENDING,
            attempts=1,
            first_attempt_at=stale_at,
            last_attempt_at=stale_at,
            expires_at=stale_at + timedelta(hours=24),
        )
        provider = ScriptedProvider(lookups=[(DeliveryStatus.DELIVERED, "late-ref")])
        dispatch_due_deliveries(provider, now=now)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.DELIVERED)
        self.assertEqual(delivery.provider_reference, "late-ref")
        self.assertEqual(provider.requests, [])

    def test_unknown_can_replay_only_with_explicit_provider_idempotency(self):
        now = timezone.now()
        provider = ScriptedProvider(
            responses=[(DeliveryStatus.UNKNOWN, None, None, "lost_response")],
            lookups=[None],
            idempotent=True,
        )
        _, _, delivery = self.event_for()
        dispatch_due_deliveries(provider, now=now)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.UNKNOWN)
        self.assertFalse(delivery.manual_review)
        self.assertEqual(delivery.next_retry_at, now + timedelta(seconds=60))
        dispatch_due_deliveries(provider, now=now + timedelta(seconds=60))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.ACCEPTED)
        self.assertEqual(len(provider.requests), 2)
        self.assertEqual(provider.requests[0].key, provider.requests[1].key)

    def test_acceptance_is_not_delivery_and_missing_reference_needs_lookup(self):
        provider = ScriptedProvider(
            responses=[(DeliveryStatus.ACCEPTED, None)],
            lookups=[None],
        )
        _, _, delivery = self.event_for()
        dispatch_due_deliveries(provider, now=timezone.now())
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.ACCEPTED)
        self.assertEqual(delivery.provider_reference, "")

        provider = ScriptedProvider(
            responses=[(DeliveryStatus.ACCEPTED, None)],
            lookups=[(DeliveryStatus.DELIVERED, "provider-ref")],
        )
        _, _, looked_up = self.event_for()
        dispatch_due_deliveries(provider, now=timezone.now())
        looked_up.refresh_from_db()
        self.assertEqual(looked_up.status, NotificationDelivery.Status.DELIVERED)
        self.assertEqual(looked_up.provider_reference, "provider-ref")

    def test_receipts_correlate_and_do_not_downgrade_or_touch_other_records(self):
        now = timezone.now()
        provider = ScriptedProvider(responses=[
            (DeliveryStatus.ACCEPTED, "ref-a"),
            (DeliveryStatus.ACCEPTED, "ref-b"),
        ])
        _, event_a, delivery_a = self.event_for(key="delivery-test:receipt-a")
        _, _, delivery_b = self.event_for(key="delivery-test:receipt-b")
        dispatch_due_deliveries(provider, now=now)
        delivery_a.refresh_from_db()
        delivery_b.refresh_from_db()
        self.assertEqual((delivery_a.provider_reference, delivery_b.provider_reference),
                         ("ref-a", "ref-b"))

        key_a = DeliveryKey(event_a.pk, self.student.pk, "email")
        delivered = DeliveryResult(key_a, DeliveryStatus.DELIVERED, "ref-a")
        self.assertEqual(
            apply_delivery_receipt(delivered, now=now + timedelta(minutes=1)).status,
            NotificationDelivery.Status.DELIVERED,
        )
        self.assertEqual(
            apply_delivery_receipt(delivered, now=now + timedelta(minutes=2)).status,
            NotificationDelivery.Status.DELIVERED,
        )
        self.assertEqual(
            apply_delivery_receipt(
                DeliveryResult(key_a, DeliveryStatus.ACCEPTED, "ref-a"),
                now=now + timedelta(minutes=3),
            ).status,
            NotificationDelivery.Status.DELIVERED,
        )
        with self.assertRaises(DeliveryReceiptMismatch):
            apply_delivery_receipt(
                DeliveryResult(key_a, DeliveryStatus.DELIVERED, "ref-b"),
                now=now,
            )
        with self.assertRaises(DeliveryReceiptMismatch):
            apply_delivery_receipt(
                DeliveryResult(replace_key(key_a, event_id=999999), DeliveryStatus.DELIVERED, "ref-a"),
                now=now,
            )
        delivery_b.refresh_from_db()
        self.assertEqual(delivery_b.status, NotificationDelivery.Status.ACCEPTED)
        self.assertEqual(delivery_b.provider_reference, "ref-b")

    def test_stale_lookup_cannot_downgrade_accepted_or_delivered(self):
        now = timezone.now()
        provider = ScriptedProvider(responses=[(DeliveryStatus.ACCEPTED, "ref-a")])
        _, event, delivery = self.event_for()
        dispatch_due_deliveries(provider, now=now)
        stale = ScriptedProvider(lookups=[
            (DeliveryStatus.RETRYABLE_FAILURE, "ref-a", None, "temporary_rejected"),
        ])
        reconciled = reconcile_delivery(delivery.pk, stale, now=now)
        self.assertEqual(reconciled.status, NotificationDelivery.Status.ACCEPTED)
        self.assertEqual(reconciled.provider_reference, "ref-a")

        key = DeliveryKey(event.pk, self.student.pk, "email")
        apply_delivery_receipt(
            DeliveryResult(key, DeliveryStatus.DELIVERED, "ref-a"),
            now=now + timedelta(minutes=1),
        )
        stale = ScriptedProvider(lookups=[
            (DeliveryStatus.RETRYABLE_FAILURE, "ref-a", None, "temporary_rejected"),
        ])
        reconciled = reconcile_delivery(delivery.pk, stale, now=now + timedelta(minutes=2))
        self.assertEqual(reconciled.status, NotificationDelivery.Status.DELIVERED)
        self.assertEqual(reconciled.provider_reference, "ref-a")

    @override_settings(NOTIFICATION_EMAIL_HOURLY_LIMIT=5)
    def test_per_recipient_hourly_quota_defers_then_resumes(self):
        now = timezone.now()
        ticket = self.create_valid_ticket()
        for index in range(6):
            self.event_for(ticket=ticket, key=f"delivery-test:quota:{index}")
        provider = ScriptedProvider()
        summary = dispatch_due_deliveries(provider, now=now)
        self.assertEqual(summary["outcomes"].get("accepted"), 5)
        self.assertEqual(summary["outcomes"].get("deferred"), 1)
        self.assertEqual(len(provider.requests), 5)
        deferred = NotificationDelivery.objects.get(
            status=NotificationDelivery.Status.PENDING,
            next_retry_at__isnull=False,
        )
        self.assertEqual(deferred.failure_reason, "rate_limited")
        self.assertEqual(deferred.next_retry_at, now + timedelta(hours=1))
        later = dispatch_due_deliveries(provider, now=now + timedelta(minutes=59))
        self.assertEqual(later["processed"], 0)
        dispatch_due_deliveries(provider, now=now + timedelta(hours=1))
        deferred.refresh_from_db()
        self.assertEqual(deferred.status, NotificationDelivery.Status.ACCEPTED)
        self.assertEqual(deferred.expires_at, now + timedelta(hours=25))
        self.assertEqual(len(provider.requests), 6)

    @override_settings(NOTIFICATION_EMAIL_HOURLY_LIMIT=5)
    def test_untried_rate_limited_intent_does_not_expire_before_first_attempt(self):
        now = timezone.now()
        ticket = self.create_valid_ticket()
        for index in range(6):
            self.event_for(ticket=ticket, key=f"delivery-test:untried-quota:{index}")
        provider = ScriptedProvider()
        dispatch_due_deliveries(provider, now=now)
        deferred = NotificationDelivery.objects.get(
            status=NotificationDelivery.Status.PENDING,
            next_retry_at__isnull=False,
        )
        self.assertIsNone(deferred.expires_at)
        self.assertEqual(deferred.attempts, 0)
        dispatch_due_deliveries(provider, now=now + timedelta(hours=25))
        deferred.refresh_from_db()
        self.assertEqual(deferred.status, NotificationDelivery.Status.ACCEPTED)
        self.assertEqual(deferred.attempts, 1)

    @override_settings(NOTIFICATION_EMAIL_HOURLY_LIMIT=5)
    def test_deferred_intent_is_not_starved_by_continuous_new_traffic(self):
        now = timezone.now()
        ticket = self.create_valid_ticket()
        for index in range(6):
            self.event_for(ticket=ticket, key=f"delivery-test:starve:{index}")
        provider = ScriptedProvider()
        dispatch_due_deliveries(provider, now=now)
        deferred = NotificationDelivery.objects.get(
            status=NotificationDelivery.Status.PENDING,
            next_retry_at__isnull=False,
        )
        self.assertIsNone(deferred.expires_at)
        for cycle in range(3):
            for index in range(5):
                self.event_for(ticket=ticket, key=f"delivery-test:starve:{cycle}:{index}")
            dispatch_due_deliveries(provider, now=now + timedelta(hours=cycle + 1, seconds=30))
            deferred.refresh_from_db()
            self.assertEqual(deferred.status, NotificationDelivery.Status.ACCEPTED)
            next_deferred = NotificationDelivery.objects.filter(
                status=NotificationDelivery.Status.PENDING,
                next_retry_at__isnull=False,
            ).order_by("pk").first()
            self.assertIsNotNone(next_deferred)
            self.assertIsNone(next_deferred.expires_at)
            deferred = next_deferred
        self.assertEqual(len(provider.requests), 20)

    @override_settings(NOTIFICATION_EMAIL_HOURLY_LIMIT=5, NOTIFICATION_EMAIL_DAILY_LIMIT=20)
    def test_retry_attempts_consume_recipient_quota(self):
        now = timezone.now()
        provider = ScriptedProvider(
            responses=[(DeliveryStatus.RETRYABLE_FAILURE, None, None, "temp")] * 8,
        )
        ticket = self.create_valid_ticket()
        _, _, first = self.event_for(ticket=ticket, key="delivery-test:retry-quota:1")
        _, _, second = self.event_for(ticket=ticket, key="delivery-test:retry-quota:2")
        dispatch_due_deliveries(provider, now=now)
        self.assertEqual(len(provider.requests), 2)
        dispatch_due_deliveries(provider, now=now + timedelta(seconds=60))
        self.assertEqual(len(provider.requests), 4)
        dispatch_due_deliveries(provider, now=now + timedelta(seconds=360))
        self.assertEqual(len(provider.requests), 5)
        dispatch_due_deliveries(provider, now=now + timedelta(seconds=2160))
        self.assertEqual(len(provider.requests), 5)
        self.assertEqual(
            NotificationDeliveryAttempt.objects.filter(
                delivery__recipient_id=self.student.pk,
            ).count(),
            5,
        )
        first.refresh_from_db()
        second.refresh_from_db()
        for record in (first, second):
            self.assertEqual(record.status, NotificationDelivery.Status.RETRYABLE_FAILURE)
            self.assertFalse(record.manual_review)

    def test_delivery_failure_does_not_change_ticket_or_in_app_notification(self):
        ticket = self.create_valid_ticket()
        ticket = accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=self.maintenance)
        status_before, assignee_before = ticket.status, ticket.current_assignee_id
        provider = ScriptedProvider(responses=["raise", "raise"])
        dispatch_due_deliveries(provider, now=timezone.now())
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.current_assignee_id), (status_before, assignee_before))
        self.assertTrue(Notification.objects.filter(
            event__ticket=ticket,
            recipient=self.student,
        ).exists())
        failed = NotificationDelivery.objects.filter(event__ticket=ticket)
        self.assertEqual(failed.count(), 2)
        for record in failed:
            self.assertEqual(record.status, NotificationDelivery.Status.UNKNOWN)
            self.assertEqual(record.failure_reason, "provider_exception")
            self.assertTrue(record.manual_review)
            self.assertNotIn("private provider", record.failure_reason)

    def test_provider_request_and_records_exclude_business_private_content(self):
        ticket = self.create_valid_ticket(title="SECRET-TITLE-65", description="SECRET-DESCRIPTION-65")
        event = deliver(
            event_key="delivery-test:privacy",
            kind="progress",
            recipient_ids=[self.student.pk],
            ticket_id=ticket.pk,
        )
        provider = ScriptedProvider()
        dispatch_due_deliveries(provider, now=timezone.now())
        request = provider.requests[0]
        record = event.external_deliveries.get(recipient=self.student)
        secrets = ("SECRET-TITLE-65", "SECRET-DESCRIPTION-65", "13800138000", "A301")
        stored = " ".join(
            str(getattr(record, field.attname)) for field in record._meta.concrete_fields
        )
        for secret in secrets:
            self.assertNotIn(secret, repr(request))
            self.assertNotIn(secret, stored)
        self.assertEqual(request.template, "generic_update")

    def test_chat_notification_email_does_not_include_the_message_body(self):
        ticket = accept_and_assign_ticket(ticket=self.create_valid_ticket(), actor=self.admin, worker=self.maintenance)
        send_message(
            ticket_id=ticket.pk,
            actor=self.student,
            content="SECRET-CHAT-BODY-65",
            client_id=uuid4(),
        )
        provider = ScriptedProvider()
        dispatch_due_deliveries(provider, now=timezone.now())
        chat_event = NotificationEvent.objects.get(kind="chat")
        chat_delivery = chat_event.external_deliveries.get(recipient=self.maintenance)
        self.assertEqual(chat_delivery.status, NotificationDelivery.Status.ACCEPTED)
        for request in provider.requests:
            self.assertNotIn("SECRET-CHAT-BODY-65", repr(request))
            self.assertEqual(request.template, "generic_update")

    def test_preference_page_toggles_business_email_and_keeps_in_app_notifications(self):
        self.client.force_login(self.student)
        url = reverse("notifications:preferences")
        response = self.client.get(url)
        self.assertContains(response, "邮件通知设置")
        self.assertEqual(self.client.post(url, {}).status_code, 302)
        preference = NotificationPreference.objects.get(user=self.student)
        self.assertFalse(preference.business_email_enabled)
        self.assertEqual(self.client.post(url, {"business_email_enabled": "on"}).status_code, 302)
        preference.refresh_from_db()
        self.assertTrue(preference.business_email_enabled)
        self.assertContains(self.client.get(reverse("notifications:list")), url)

    def test_management_command_uses_the_configured_simulated_provider(self):
        _, _, delivery = self.event_for()
        output = StringIO()
        call_command("send_notification_deliveries", stdout=output)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.ACCEPTED)
        self.assertTrue(delivery.provider_reference.startswith("sim-"))
        self.assertIn("已处理 1 条投递", output.getvalue())

    def test_management_command_refuses_when_channel_is_off(self):
        self.event_for()
        with self.settings(NOTIFICATION_EMAIL_ENABLED=False), self.assertRaises(CommandError):
            call_command("send_notification_deliveries", stdout=StringIO())


def replace_key(key, **changes):
    return DeliveryKey(
        event_id=changes.get("event_id", key.event_id),
        recipient_id=changes.get("recipient_id", key.recipient_id),
        channel=changes.get("channel", key.channel),
    )


@override_settings(**DELIVERY_SETTINGS)
class DeliveryTransactionTests(DeliveryFixtureMixin, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        assign_test_emails(self)

    def test_provider_send_runs_after_the_claim_transaction_commits(self):
        provider = ScriptedProvider()
        _, _, delivery = self.event_for()
        self.assertFalse(connection.in_atomic_block)
        dispatch_due_deliveries(provider, now=timezone.now())
        self.assertEqual(provider.in_atomic, [False])
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.ACCEPTED)

    def test_committed_intent_survives_an_exit_before_dispatch(self):
        _, _, delivery = self.event_for()
        self.assertEqual(NotificationDelivery.objects.count(), 1)
        provider = ScriptedProvider()
        dispatch_due_deliveries(provider, now=timezone.now())
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, NotificationDelivery.Status.ACCEPTED)
        self.assertEqual(len(provider.requests), 1)
