from django.core.exceptions import ValidationError
from django.db.models import Count, Q

from accounts.models import MaintenanceMaterial
from .models import DispatchRule, RecommendationSnapshot, Ticket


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
    return workers.filter(pk__in=materials.values("application__worker_id")).annotate(
        active_load=Count("assigned_tickets", distinct=True, filter=Q(
            assigned_tickets__status__in=[Ticket.Status.PENDING_WORK, Ticket.Status.IN_PROGRESS]
        ))
    ).order_by("active_load", "pk")


def record_recommendation(ticket, department, actor):
    from .workflow_forms import assignable_workers

    rule = current_rule(ticket)
    rows = []
    if rule:
        explanation = f"规则 #{rule.pk}：{rule.get_code_display()}，技能包含「{rule.skill}」。仅列出本部门可接单、审核及资质有效的人员；按待处理和处理中工单总数升序，同负载按人员编号排序。"
        for worker in matching_workers(assignable_workers(department), rule):
            rows.append({"id": worker.pk, "name": worker.real_name or worker.username,
                         "load": worker.active_load})
        if not rows:
            explanation += " 无匹配人员，请保留人工队列。"
    else:
        explanation = "本类别尚未配置资质规则，请人工核查并安排。"
    return RecommendationSnapshot.objects.create(
        ticket=ticket, actor=actor, department=department, rule=rule,
        explanation=explanation, candidates=rows,
    )

def assignment_basis(ticket, department, actor, worker, reason):
    if not worker or not current_rule(ticket):
        return {}
    snapshot = record_recommendation(ticket, department, actor)
    choice = next((row for row in snapshot.candidates if row["id"] == worker.pk), None)
    if choice is None:
        raise ValidationError({"worker": "当前推荐规则下，此人员已不可选。"})
    reason = (reason or "").strip()
    if choice["load"] > snapshot.candidates[0]["load"] and not reason:
        raise ValidationError("选择负载较高的人员时，请填写分派原因。")
    return {"recommendation_id": snapshot.pk, "rule_version": snapshot.rule_id,
            "selected_load": choice["load"], "selection_reason": reason}
