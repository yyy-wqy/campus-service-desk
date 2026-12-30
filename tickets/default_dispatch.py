"""Enable automatic dispatch for eligible categories without a switch history."""

from django.db import transaction

from locations.models import FaultCategory

from .auto_dispatch import configure_dispatch, latest_switches
from .models import DispatchRule


def enable_unconfigured_auto_dispatch(actor):
    """Keep explicit switches (including off switches), and enable only unconfigured categories."""
    with transaction.atomic():
        rule_category_ids = set(DispatchRule.objects.values_list("category_id", flat=True))
        configured_category_ids = set(latest_switches())
        enabled = 0
        for category in FaultCategory.objects.filter(
            is_active=True, suggested_department__is_active=True,
        ).order_by("pk"):
            if (
                category.pk not in rule_category_ids
                or category.pk in configured_category_ids
            ):
                continue
            configure_dispatch(
                category_id=category.pk, actor=actor, enabled=True, expected=0,
            )
            configured_category_ids.add(category.pk)
            enabled += 1
    return enabled
