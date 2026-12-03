from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from .permissions import can_manage_ticket, visible_tickets
from .rating_services import hide_comment, submit_rating, visible_ratings


class RatingForm(forms.Form):
    stars = forms.TypedChoiceField(label="评分", choices=[(n, f"{n}星") for n in range(1, 6)], coerce=int)
    comment = forms.CharField(label="评语（选填）", required=False, max_length=2000, widget=forms.Textarea)


class HideForm(forms.Form):
    reason = forms.CharField(label="隐藏理由", max_length=1000, widget=forms.Textarea)


@login_required
@require_POST
def rating_action(request, pk, action):
    ticket = get_object_or_404(visible_tickets(request.user), pk=pk)
    if action == "hide" and not can_manage_ticket(request.user):
        raise PermissionDenied
    form = (HideForm if action == "hide" else RatingForm)(request.POST)
    if request.FILES or set(request.POST) - (set(form.fields) | {"csrfmiddlewaretoken"}):
        raise PermissionDenied("请求包含不允许修改的字段。")
    if form.is_valid():
        try:
            service = hide_comment if action == "hide" else submit_rating
            service(ticket_id=pk, actor=request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "；".join(exc.messages))
        else:
            messages.success(request, "评语已隐藏。" if action == "hide" else "评价已提交。")
            return redirect("tickets:detail", pk=pk)
    from .views import ticket_detail_context
    context = ticket_detail_context(request.user, ticket)
    context["hide_form" if action == "hide" else "rating_form"] = form
    return render(request, "tickets/ticket_detail.html", context, status=400)


@login_required
@require_GET
def rating_audit(request, pk):
    if not can_manage_ticket(request.user):
        raise PermissionDenied
    rating = get_object_or_404(visible_ratings(request.user).select_related("moderation__actor"), ticket_id=pk)
    response = render(request, "tickets/rating_audit.html", {"rating": rating})
    response["Cache-Control"] = "no-store"
    return response
