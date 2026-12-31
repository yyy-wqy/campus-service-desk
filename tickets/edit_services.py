from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from locations.scope import validate_repair_scope

from .auto_dispatch import queue_state
from .edit_dispatch import recheck_report_assignment
from .models import Ticket, TicketHistory
from .permissions import can_confirm_ticket, report_details_editable
from .repair_services import RepairConflict, _check_version, _current_actor
from .services import _run_ticket_operation, lock_ticket_for_workflow
from .visit_services import _clean_visit_time


CHANGE_LABELS = {
    "title": "故障标题",
    "description": "故障描述",
    "building_name_snapshot": "报修地点",
    "location_kind": "位置类型",
    "location_detail": "具体位置",
    "category_name_snapshot": "故障类别",
    "preferred_visit_time": "上门时间",
    "scheduled_visit_time": "当前预约时段",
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
    if (fields["preferred_visit_time"] != ticket.preferred_visit_time
            or data.get("visit_date") or data.get("clear_visit_time")):
        if fields["preferred_visit_time"]:
            try:
                _clean_visit_time(fields["preferred_visit_time"])
            except ValidationError as error:
                raise ValidationError({"preferred_visit_time": error.messages}) from error
        # A deliberate new selection also replaces an administrator's later
        # appointment. Leaving the time fields blank preserves that appointment.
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
            current_actor = _current_actor(actor)
            if not can_confirm_ticket(current_actor, ticket):
                raise PermissionDenied("仅原报修人可以修改该工单。")
            if not report_details_editable(ticket):
                raise RepairConflict("工单已无法编辑，可回到详情查看状态。")
            _check_version(ticket, details["version"])
            previous_queue = queue_state(ticket)

            fields = _corrected_fields(ticket, current_actor, details)
            if not fields:
                return False

            changes = []
            for field, value in fields.items():
                if field != "scheduled_visit_time" or ticket.status == Ticket.Status.PENDING_WORK:
                    changes.append({
                        "field": field, "label": CHANGE_LABELS.get(field, ""),
                        "before": getattr(ticket, field), "after": value,
                    })
            Ticket.objects.filter(pk=ticket.pk)._update_report_details(fields)
            ticket.refresh_from_db()
            TicketHistory.objects.create(
                ticket=ticket,
                event_type=TicketHistory.EventType.DETAILS_EDITED,
                actor=current_actor,
                from_status=ticket.status, to_status=ticket.status,
                description="报修人在维修开始前更正了报修信息。",
                metadata={"version": ticket.repair_version, "changes": changes},
            )
            ticket = recheck_report_assignment(
                ticket, current_actor, category_changed="fault_category_id" in fields,
                previous_queue=previous_queue,
            )
            ticket.refresh_from_db()
            ticket.full_clean()
            return True

    return _run_ticket_operation(operation)
