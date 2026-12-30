from django.core.exceptions import PermissionDenied
from django.db import transaction

from locations.scope import validate_repair_scope

from .models import Ticket, TicketHistory
from .permissions import can_confirm_ticket, report_details_editable
from .repair_services import RepairConflict, _check_version
from .services import _run_ticket_operation, lock_ticket_for_workflow


CHANGE_LABELS = {
    "title": "故障标题",
    "description": "故障描述",
    "building_name_snapshot": "报修地点",
    "location_kind": "位置类型",
    "location_detail": "具体位置",
    "category_name_snapshot": "故障类别",
    "preferred_visit_time": "上门时间",
}


def _corrected_fields(ticket, actor, data):
    location = validate_repair_scope(
        reporter=actor,
        building=data["building"],
        fault_category=data["fault_category"],
        location_kind=data["location_kind"],
        room_number=data["room_number"],
        public_area=data["public_area"],
        public_area_other=data["public_area_other"],
    )
    building = location["building"]
    category = location["fault_category"]
    fields = {
        "title": data["title"],
        "description": data["description"],
        "building_id": building.pk,
        "location_kind": location["location_kind"],
        "location_detail": location["location_detail"],
        "fault_category_id": category.pk,
        "preferred_visit_time": data["preferred_visit_time"],
    }
    if fields["preferred_visit_time"] != ticket.preferred_visit_time:
        # A pending-acceptance ticket has not been officially rescheduled yet.
        # Keep its capacity slot aligned with the reporter's corrected time.
        fields["scheduled_visit_time"] = fields["preferred_visit_time"]
    if building.pk != ticket.building_id:
        fields.update(building_name_snapshot=building.name, building_type_snapshot=building.building_type)
    elif fields["location_kind"] != ticket.location_kind or fields["location_detail"] != ticket.location_detail:
        fields["building_type_snapshot"] = building.building_type
    if category.pk != ticket.fault_category_id:
        fields.update(
            category_name_snapshot=category.name,
            category_teacher_only_snapshot=category.is_teacher_only,
        )
    return {key: value for key, value in fields.items() if value != getattr(ticket, key)}


def update_report_details(*, ticket_id, actor, details):
    def operation():
        with transaction.atomic():
            ticket = lock_ticket_for_workflow(ticket_id)
            if not can_confirm_ticket(actor, ticket):
                raise PermissionDenied("仅原报修人可以修改该工单。")
            if not report_details_editable(ticket):
                raise RepairConflict("工单已无法编辑，可回到详情查看状态。")
            _check_version(ticket, details["version"])

            fields = _corrected_fields(ticket, actor, details)
            if not fields:
                return False

            changes = []
            for field, value in fields.items():
                if field != "scheduled_visit_time":
                    changes.append({
                        "field": field, "label": CHANGE_LABELS.get(field, ""),
                        "before": getattr(ticket, field), "after": value,
                    })
                setattr(ticket, field, value)
            ticket.full_clean()
            Ticket.objects.filter(pk=ticket.pk)._update_report_details(fields)
            TicketHistory.objects.create(
                ticket=ticket,
                event_type=TicketHistory.EventType.DETAILS_EDITED,
                actor_id=actor.pk,
                description="报修人更正了待受理工单的报修信息。",
                metadata={"version": ticket.repair_version + 1, "changes": changes},
            )
            return True

    return _run_ticket_operation(operation)
