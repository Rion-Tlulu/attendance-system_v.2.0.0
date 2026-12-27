from django.urls import path

from . import views

app_name = "attendance"

urlpatterns = [
    # E01：打刻ホーム
    path("", views.home, name="home"),
    # 打刻の保存（POST専用）
    path("clock/", views.clock_action, name="clock_action"),
    # E02：月次一覧
    path("monthly/", views.monthly_attendance, name="monthly"),
    # E03：日別詳細
    path("daily/<int:year>/<int:month>/<int:day>/", views.daily_attendance, name="daily"),
]
