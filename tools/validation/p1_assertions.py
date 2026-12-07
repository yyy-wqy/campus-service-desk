"""Semantic assertions shared by the P1 delivery drills and regression tests."""
import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from django.core.serializers.json import DjangoJSONEncoder


def recovery_records():
    from chat.models import ChatMessage
    from notifications.models import ConfirmationReminder, Notification, NotificationEvent
    from tickets.models import RepairResult, RepairConfirmation
    fields = {
        ChatMessage: ("id", "ticket_id", "sender_id", "content", "client_id", "created_at"),
        RepairResult: ("id", "ticket_id", "round_number", "worker_id", "content", "created_at"),
        RepairConfirmation: ("id", "result_id", "reporter_id", "decision", "reason"),
        NotificationEvent: ("id", "event_key", "kind", "ticket_id", "account_id"),
        Notification: ("id", "event_id", "recipient_id", "read_at"),
        ConfirmationReminder: ("id", "result_id", "sequence", "sent_at", "event_id"),
    }
    records = {model._meta.label: list(model.objects.order_by("pk").values(*names))
               for model, names in fields.items()}
    return json.loads(json.dumps(records, cls=DjangoJSONEncoder))


def verify_recovery(expected, client):
    from accounts.models import User
    assert recovery_records() == expected["records"], "Restored business content/ownership/round differs"
    for key in ("student", "new_worker"):
        client.force_login(User.objects.get(pk=expected[key]))
        response = client.get(f"/chat/{expected['ticket']}/messages/")
        assert response.status_code == 200
        assert response.json() == expected["chat_response"], "Restored chat response differs or messages missing"


class TicketPage(HTMLParser):
    def __init__(self):
        super().__init__(); self.ids = []; self.text = []; self.errors = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if "errorlist" in classes: self.errors = True
        if tag == "a" and "ticket-row" in classes:
            match = re.fullmatch(r"/tickets/(\d+)/", urlsplit(attrs["href"]).path)
            assert match, "Unexpected ticket link"
            self.ids.append(int(match[1]))

    def handle_data(self, data):
        self.text.append(data)


def assert_ticket_page(html, *, expected_ids, total):
    page = TicketPage(); page.feed(html)
    assert not page.errors, "Query form is invalid"
    assert page.ids == expected_ids, f"Wrong page IDs: {page.ids} != {expected_ids}"
    assert f"共 {total} 条工单" in "".join(page.text), "Wrong filtered total"
