"""Contract tests for task30; the real chat feature remains owned by #45."""
from django.db import connection, models, transaction
from django.test import TransactionTestCase, override_settings
from django.test.utils import isolate_apps

from tickets.tests import TicketFixtureMixin
from tickets.services import accept_and_assign_ticket
from .events import notify_chat_message
from .models import Notification, NotificationEvent


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ChatContractTests(TransactionTestCase):
    @isolate_apps("chat")
    def test_saved_chat_source_is_atomic_idempotent_and_notifies_only_other_party(self):
        class Message(models.Model):
            ticket_id = models.BigIntegerField()
            sender_id = models.BigIntegerField()
            content = models.TextField()

            class Meta:
                app_label = "chat"
                db_table = "notification_chat_contract_test"

        TicketFixtureMixin.setUpTestData.__func__(type(self))
        ticket = TicketFixtureMixin.create_valid_ticket(self)
        ticket = accept_and_assign_ticket(ticket=ticket, actor=self.admin, worker=self.maintenance)
        baseline = NotificationEvent.objects.count()
        with connection.schema_editor() as editor:
            editor.create_model(Message)
        try:
            with self.assertRaises(ValueError), transaction.atomic():
                message = Message.objects.create(ticket_id=ticket.pk, sender_id=self.student.pk, content="secret chat")
                notify_chat_message(message)
                raise ValueError("message rollback")
            self.assertEqual(NotificationEvent.objects.count(), baseline)
            self.assertFalse(Message.objects.exists())
            with transaction.atomic():
                message = Message.objects.create(ticket_id=ticket.pk, sender_id=self.student.pk, content="secret chat")
                event = notify_chat_message(message)
                self.assertEqual(notify_chat_message(message).pk, event.pk)
            self.assertEqual(set(event.deliveries.values_list("recipient_id", flat=True)), {self.maintenance.pk})
            self.assertEqual(event.get_kind_display(), "收到新的工单消息")
            with transaction.atomic():
                reply = Message.objects.create(ticket_id=ticket.pk, sender_id=self.maintenance.pk, content="secret reply")
                reply_event = notify_chat_message(reply)
            self.assertEqual(set(reply_event.deliveries.values_list("recipient_id", flat=True)), {self.student.pk})
            self.assertEqual(Notification.objects.filter(event__kind="chat").count(), 2)
        finally:
            with connection.schema_editor() as editor:
                editor.delete_model(Message)
