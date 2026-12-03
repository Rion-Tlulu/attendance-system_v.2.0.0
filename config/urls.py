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
    # 社員証QRコード打刻（ログイン不要。登録済みの端末だけで使える）
    path(
        "qr/",
        include("qrclock.urls"),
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
