from django.urls import path
from . import ai_views, dispatch_views, rating_views

from . import edit_views, note_views, photo_views, repair_views, transfer_views, views, visit_views

app_name = "tickets"

urlpatterns = [
    path("dispatch/", dispatch_views.dashboard, name="dispatch"),
    path("dispatch/<int:pk>/", dispatch_views.category_action, name="dispatch_action"),
    path("<int:pk>/takeover/", dispatch_views.takeover, name="takeover"),
    path("<int:pk>/recommend/", views.recommend, name="recommend"),
    path("<int:pk>/rating/", rating_views.rating_action, {"action": "submit"}, name="rating_submit"),
    path("<int:pk>/rating/hide/", rating_views.rating_action, {"action": "hide"}, name="rating_hide"),
    path("<int:pk>/rating/audit/", rating_views.rating_audit, name="rating_audit"),
    path("<int:pk>/transfer/", transfer_views.transfer, name="transfer"),
    path("<int:pk>/reschedule/", visit_views.reschedule_visit, name="reschedule_visit"),
    path("<int:pk>/photos/", photo_views.upload, name="photo_upload"),
    path("photos/<int:photo_id>/", photo_views.read, name="photo_read"),
    path("<int:pk>/repair/<str:action>/", repair_views.repair_action, name="repair_action"),
    path("<int:pk>/notes/", note_views.ticket_note_add, name="add_note"),
    path("<int:pk>/edit/", edit_views.edit_ticket, name="edit"),
    path("", views.ticket_list, name="list"),
    path("create/", views.ticket_create, name="create"),
    path("ai-suggest/", ai_views.ai_suggest, name="ai_suggest"),
    path("tasks/", views.ticket_list, name="tasks"),
    path("manage/", views.ticket_list, name="manage"),
    path("cancellations/", views.cancellation_list, name="cancellations"),
    path("<int:pk>/accept/", views.ticket_accept, name="accept"),
    path("<int:pk>/assign/", views.ticket_assign_queued, name="assign_queued"),
    path("<int:pk>/reject/", views.ticket_reject, name="reject"),
    path("<int:pk>/priority/", views.ticket_set_priority, name="set_priority"),
    path("cancellations/<int:application_id>/review/", views.cancellation_review, name="cancellation_review"),
    path("<int:pk>/cancel/", views.cancellation_request, name="cancellation_request"),
    path("<int:pk>/", views.ticket_detail, name="detail"),
]
