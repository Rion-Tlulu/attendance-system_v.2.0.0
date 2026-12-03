from django.urls import path

from . import views

app_name = "qrclock"

urlpatterns = [
    path("", views.scan, name="scan"),
    path("punch/", views.punch, name="punch"),
    path("setup/", views.setup, name="setup"),
]
