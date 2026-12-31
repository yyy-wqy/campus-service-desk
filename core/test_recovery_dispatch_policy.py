from django.test import TestCase

from accounts.models import User
from locations.models import FaultCategory
from tickets.auto_dispatch import latest_switches
from tickets.models import DispatchSwitch
from tools.validation.dispatch_policy import capture_dispatch_policy, restore_dispatch_policy


class RecoveryDispatchPolicyTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="restore-admin", role="admin", approval_status="approved")
        self.category = FaultCategory.objects.create(name="恢复配置测试")

    def test_upgrade_defaults_are_disabled_when_previously_absent(self):
        previous = capture_dispatch_policy()
        seeded = DispatchSwitch.objects.create(category=self.category, enabled=True, actor=self.admin)
        result = restore_dispatch_policy(previous)
        self.assertFalse(latest_switches()[self.category.pk].enabled)
        self.assertTrue(DispatchSwitch.objects.get(pk=seeded.pk).enabled)
        self.assertEqual(result["appended_category_ids"], [self.category.pk])

    def test_saved_explicit_disable_is_restored_after_table_recreation(self):
        DispatchSwitch.objects.create(category=self.category, enabled=False, actor=self.admin)
        previous = capture_dispatch_policy()
        DispatchSwitch.objects.all().delete()
        restore_dispatch_policy(previous)
        current = latest_switches()[self.category.pk]
        self.assertFalse(current.enabled)
        self.assertEqual(current.actor_id, self.admin.pk)

    def test_matching_policy_is_idempotent(self):
        DispatchSwitch.objects.create(category=self.category, enabled=False, actor=self.admin)
        previous = capture_dispatch_policy()
        restore_dispatch_policy(previous)
        restore_dispatch_policy(previous)
        self.assertEqual(DispatchSwitch.objects.count(), 1)

    def test_new_defaults_do_not_override_saved_explicit_disable(self):
        DispatchSwitch.objects.create(category=self.category, enabled=False, actor=self.admin)
        previous = capture_dispatch_policy()
        DispatchSwitch.objects.all().delete()
        DispatchSwitch.objects.create(category=self.category, enabled=True, actor=self.admin)
        restore_dispatch_policy(previous)
        self.assertFalse(latest_switches()[self.category.pk].enabled)
        self.assertEqual(DispatchSwitch.objects.count(), 2)
