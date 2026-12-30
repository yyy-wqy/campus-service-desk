from django.core.exceptions import ValidationError
from django.db.models import CharField, Count, F, OuterRef, Q, Subquery
from django.db.models.fields.json import KT
from django.db.models.functions import Cast

from accounts.models import MaintenanceMaterial
from .models import DispatchRule, RecommendationSnapshot, Ticket, TicketHistory


SLOT_FULL_SUFFIX = "该时段合格维修人员均已约满，等待管理员协调其他人员或改约上门时段。"


def is_slot_capacity_hold(hold):
    if not hold or hold.outcome != "manual" or not hold.snapshot_id:
        return False
    snapshot = hold.snapshot
    return not snapshot.candidates and snapshot.explanation.endswith(SLOT_FULL_SUFFIX)


def current_rule(ticket):
    return DispatchRule.objects.filter(category_id=ticket.fault_category_id).order_by("-pk").first()


def matching_workers(workers, rule):
    workers = workers.exclude(workeravailability__accepting=False)
    eligible = MaintenanceMaterial.objects.eligible_for_recommendation()
    if rule is None:
        # Legacy categories retain manual routing. A known invalid structured
        # certificate cannot establish eligibility on its own.
        structured = MaintenanceMaterial.objects.exclude(qualification_code="")
        return workers.exclude(
            pk__in=structured.values("application__worker_id")
        ) | workers.filter(pk__in=eligible.values("application__worker_id"))
    materials = eligible.filter(qualification_code=rule.code, skills__icontains=rule.skill)
    # Department-only transfers retaining the same worker are not new assignments.
    assignments = TicketHistory.objects.annotate(
        assignee=KT("metadata__assignee_id"), previous=KT("metadata__previous_assignee_id"),
    ).filter(assignee=Cast(OuterRef("pk"), CharField())).filter(
        Q(event_type=TicketHistory.EventType.ASSIGNED)
        | (Q(event_type=TicketHistory.EventType.TRANSFERRED)
           & (Q(previous__isnull=True) | ~Q(previous=F("assignee"))))
    ).order_by("-created_at", "-pk")
    return workers.filter(pk__in=materials.values("application__worker_id")).annotate(
        active_load=Count("assigned_tickets", distinct=True, filter=Q(
            assigned_tickets__status__in=[Ticket.Status.PENDING_WORK, Ticket.Status.IN_PROGRESS,
                                         Ticket.Status.PENDING_CONFIRMATION]
        )),
        last_assignment=Subquery(assignments.values("created_at")[:1]),
    ).order_by("active_load", F("last_assignment").asc(nulls_first=True), "pk")


def empty_pool_explanation(department, workers, rule):
    total = department.members.count()
    if not total:
        return "该部门尚无维修人员。"
    approved = workers.count()
    available = workers.exclude(workeravailability__accepting=False)
    available_count = available.count()
    eligible = MaintenanceMaterial.objects.eligible_for_recommendation().filter(
        qualification_code=rule.code
    )
    certified = available.filter(pk__in=eligible.values("application__worker_id")).count()
    reasons = (
        ("账号、部门或审核状态不符合", total - approved),
        ("暂停接单", approved - available_count),
        ("缺少当前有效的所需资质（含过期或已撤销）", available_count - certified),
        ("有效资质的技能不匹配", certified),
    )
    return "；".join(f"{label}：{number} 人" for label, number in reasons if number)


def build_recommendation(ticket, department, actor):
    from .workflow_forms import assignable_workers

    rule = current_rule(ticket)
    rows = []
    if rule:
        explanation = f"规则 #{rule.pk}：{rule.get_code_display()}，技能包含「{rule.skill}」。仅列出本部门可接单、审核及资质有效的人员；按全校待处理、处理中及待报修人确认工单总数升序。同负载时未接过单者优先，再按最后有效派单时间、人员编号升序。"
        workers = assignable_workers(department)
        from .visit_slots import occupied_workers
        occupied = occupied_workers(ticket)
        busy_count = 0
        for worker in matching_workers(workers, rule):
            if worker.pk in occupied:
                busy_count += 1
                continue
            rows.append({"id": worker.pk, "name": worker.real_name or worker.username,
                         "load": worker.active_load,
                         "last_assignment": worker.last_assignment.isoformat() if worker.last_assignment else None})
        if busy_count:
            explanation += f" 预约时段 {ticket.scheduled_visit_time} 已有工单的合格维修人员：{busy_count} 人；每位维修人员每半小时时段最多一单。"
        if not rows and busy_count:
            explanation += f" {SLOT_FULL_SUFFIX}"
        elif not rows:
            explanation += f" 无匹配人员，请保留人工队列。{empty_pool_explanation(department, workers, rule)}"
    else:
        explanation = "本类别尚未配置资质规则，请人工核查并安排。"
    return RecommendationSnapshot(
        ticket=ticket, actor=actor, department=department, rule=rule,
        explanation=explanation, candidates=rows,
    )


def record_recommendation(ticket, department, actor):
    snapshot = build_recommendation(ticket, department, actor)
    snapshot.save()
    return snapshot


def assignment_basis(ticket, department, actor, worker, reason, *, snapshot=None):
    if not worker:
        return {}
    rule = current_rule(ticket)
    if snapshot is not None and (not rule or rule.pk != snapshot.rule_id):
        raise ValidationError("推荐规则已变化，请重新核查。")
    if not rule:
        return {}
    if snapshot is None:
        snapshot = record_recommendation(ticket, department, actor)
    choice = next((row for row in snapshot.candidates if row["id"] == worker.pk), None)
    if choice is None:
        raise ValidationError({"worker": "当前推荐规则下，此人员已不可选。"})
    reason = (reason or "").strip()
    if choice["id"] != snapshot.candidates[0]["id"] and not reason:
        raise ValidationError("跳过本次推荐首选时，请填写分派原因。")
    return {"recommendation_id": snapshot.pk, "rule_version": snapshot.rule_id,
            "selected_load": choice["load"], "selection_reason": reason}
