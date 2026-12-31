"""Preserve effective dispatch settings across an isolated schema rehearsal."""
from django.db import transaction

from tickets.auto_dispatch import latest_switches
from tickets.models import DispatchSwitch


def capture_dispatch_policy():
    return {
        category_id: {"enabled": switch.enabled, "actor_id": switch.actor_id}
        for category_id, switch in latest_switches().items()
    }


@transaction.atomic
def restore_dispatch_policy(previous):
    """Append audited settings; categories absent before rollback stay off.

    Deep rollback removes the switch table. Re-upgrade can seed enabled defaults,
    so absence of rows is no longer a valid restoration check. Keep those migration
    records and append the saved effective policy instead of deleting its history.
    This helper is only used by the isolated recovery rehearsal.
    """
    current = latest_switches()
    changed = []
    for category_id in sorted(previous.keys() | current.keys()):
        old = previous.get(category_id)
        existing = current.get(category_id)
        enabled = old["enabled"] if old is not None else False
        if existing is not None and existing.enabled == enabled:
            continue
        actor_id = old["actor_id"] if old is not None else existing.actor_id
        DispatchSwitch.objects.create(
            category_id=category_id, enabled=enabled, actor_id=actor_id,
        )
        changed.append(category_id)
    restored = latest_switches()
    assert all(
        restored[category_id].enabled == (previous[category_id]["enabled"] if category_id in previous else False)
        for category_id in previous.keys() | restored.keys()
    ), "Dispatch policy differs from the pre-rollback snapshot"
    return {"policy_restored": True, "appended_category_ids": changed}
