from django.urls import path

from tickets import statistics_exports
from tickets.statistics_views import overview

from . import views

app_name = "core"

urlpatterns = [
    path('admin-dashboard/export/', statistics_exports.generate, name='statistics_export'),
    path('admin-dashboard/export/<int:pk>/', statistics_exports.download, name='statistics_download'),
    path("", views.home, name="home"),
    path("admin-dashboard/", overview, name="statistics"),
    path("ui/login/", views.login_preview, name="login_preview"),
]
