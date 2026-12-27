from django.urls import path

from . import views

app_name = "analysis"

urlpatterns = [
    path("", views.page, name="own"),
    path("run/", views.run, name="run"),
    path("cancel/", views.cancel, name="cancel"),
]
