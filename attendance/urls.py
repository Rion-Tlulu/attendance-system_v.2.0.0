from django.urls import path

from analysis import views as analysis_views

from . import views

app_name = "attendance"

urlpatterns = [
    # Phase 5：打刻ホーム
    path(
        "",
        views.home,
        name="home",
    ),
    # Phase 5：打刻POST処理
    path(
        "clock/",
        views.clock_action,
        name="clock_action",
    ),
    # Phase 6：月次一覧
    path(
        "monthly/",
        views.monthly_attendance,
        name="monthly",
    ),
    # Phase 6：日別詳細
    path(
        "daily/<int:year>/<int:month>/<int:day>/",
        views.daily_attendance,
        name="daily",
    ),
    # E04 自分の勤怠分析（23章 F15-02）。対象はログイン中の社員本人に固定する。
    path("analysis/", analysis_views.my_analysis, name="analysis"),
    path("analysis/generate/", analysis_views.my_analysis_generate, name="analysis_generate"),
]
