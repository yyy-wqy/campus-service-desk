from django.urls import path

from tickets.statistics_views import overview

from . import views

app_name = "core"

urlpatterns = [
    path("", views.home, name="home"),
    path("admin-dashboard/", overview, name="statistics"),
    path("ui/login/", views.login_preview, name="login_preview"),
]
