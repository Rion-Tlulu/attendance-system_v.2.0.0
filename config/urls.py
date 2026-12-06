from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

urlpatterns = [
    path(
        "",
        RedirectView.as_view(
            pattern_name="attendance:home",
            permanent=False,
        ),
        name="index",
    ),
    path(
        "accounts/",
        include("accounts.urls"),
    ),
    path(
        "employee/",
        include("attendance.urls"),
    ),
    path(
        "management/",
        include("management.urls"),
    ),
    path(
        "employee/corrections/",
        include("corrections.urls"),
    ),
    # QR コード打刻（C04・C05）と打刻端末の設定。ログイン前に使う（22章）。
    path(
        "qr/",
        include("qrcards.urls"),
    ),
    path(
        "admin/",
        admin.site.urls,
    ),
    path(
        "notifications/",
        include("notifications.urls"),
    ),
]
