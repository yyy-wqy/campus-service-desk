"""Creation must survive temporary SQLite writers without partial side effects."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import threading
import time
from unittest.mock import patch

from django.db import OperationalError, close_old_connections, connection, transaction
from django.test import TransactionTestCase

from accounts.models import User
from locations.models import Building, FaultCategory
from tickets.models import Ticket, TicketDailySequence, TicketHistory
from tickets.services import TicketCreationFailed, create_ticket


class TicketCreationLockingTests(TransactionTestCase):
    def setUp(self):
        self.reporter = User.objects.create_user(
            username="creation-lock-student", password="!", role="student",
            approval_status="approved", phone="13600136000", real_name="测试学生",
        )
        self.building = Building.objects.create(name="锁测试教学楼", building_type="teach")
        self.category = FaultCategory.objects.create(name="锁测试类别")

    def create(self):
        return create_ticket(
            reporter=self.reporter, building=self.building, fault_category=self.category,
            title="并发建单", description="灯管故障", location_kind="room", room_number="A101",
        )

    def test_waiting_writer_can_finish_after_more_than_five_lock_conflicts(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite lock retry contract")
        business_date = date(2026, 11, 5)
        sequence = TicketDailySequence.objects.create(business_date=business_date, last_value=0)
        retried = threading.Event()
        waits = []
        real_sleep = time.sleep

        def wait(seconds):
            waits.append(seconds)
            if len(waits) >= 6:
                retried.set()
            real_sleep(seconds)

        def submit():
            close_old_connections()
            try:
                return self.create().number
            finally:
                close_old_connections()

        with patch("tickets.services.timezone.localdate", return_value=business_date), patch(
            "accounts.database_retry.time.sleep", side_effect=wait,
        ), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                TicketDailySequence.objects.filter(pk=sequence.pk).update(last_value=0)
                future = pool.submit(submit)
                waited = retried.wait(timeout=5)
            number = future.result(timeout=10)
        self.assertTrue(waited, "Writer did not exercise sustained lock contention")
        self.assertEqual(number, "CS202611050001")
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertEqual(TicketHistory.objects.count(), 1)
        sequence.refresh_from_db()
        self.assertEqual(sequence.last_value, 1)

    def test_retry_rolls_back_number_ticket_and_history_together(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite lock retry contract")
        with patch("tickets.photo_services.persist_photos", side_effect=[
            OperationalError("database table is locked"), None,
        ]), patch("accounts.database_retry.time.sleep"):
            ticket = self.create()
        self.assertTrue(ticket.number.endswith("0001"))
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertEqual(TicketHistory.objects.count(), 1)
        self.assertEqual(TicketDailySequence.objects.get().last_value, 1)

    def test_non_lock_database_error_is_not_retried(self):
        with patch("tickets.services.require_create_permission", side_effect=OperationalError("disk I/O error")) as check, patch(
            "accounts.database_retry.time.sleep",
        ) as sleep:
            with self.assertRaises(TicketCreationFailed):
                self.create()
        self.assertEqual(check.call_count, 1)
        sleep.assert_not_called()
        self.assertFalse(Ticket.objects.exists())
        self.assertFalse(TicketDailySequence.objects.exists())

    def test_persistent_lock_returns_failure_with_no_partial_data(self):
        with patch("tickets.services.require_create_permission", side_effect=OperationalError("database is locked")), patch(
            "accounts.database_retry.time.sleep",
        ) as sleep:
            with self.assertRaises(TicketCreationFailed):
                self.create()
        self.assertLessEqual(sleep.call_count, 100)
        self.assertFalse(Ticket.objects.exists())
        self.assertFalse(TicketHistory.objects.exists())
        self.assertFalse(TicketDailySequence.objects.exists())
