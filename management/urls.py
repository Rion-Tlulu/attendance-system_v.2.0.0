from django.urls import path

from analysis import management_views as analysis_views
from idcards import management_views as id_card_views

from . import (
    account_views,
    bulk_exports,
    correction_views,
    department_views,
    employee_details,
    employee_views,
    export_batches,
    month_views,
    proxy_corrections,
    role_views,
    views,
)

app_name = "management"

urlpatterns = [
    path("", views.home, name="home"),
    # 管理者画面のアカウントと使い方
    path("account/", account_views.account, name="account"),
    path("account/guide/", account_views.guide, name="guide"),
    path(
        "account/password/",
        account_views.ManagementPasswordChangeView.as_view(),
        name="password_change",
    ),
    # 管理者勤怠一覧
    path("attendance/", views.attendance_list, name="attendance_list"),
    # AI勤怠分析（A08）
    path("ai-analysis/", analysis_views.page, name="ai_analysis"),
    path("ai-analysis/run/", analysis_views.run, name="ai_analysis_run"),
    path("ai-analysis/cancel/", analysis_views.cancel, name="ai_analysis_cancel"),
    # 修正申請
    path("corrections/", correction_views.correction_queue, name="corrections"),
    path(
        "corrections/<int:pk>/", correction_views.correction_review_detail, name="correction_detail"
    ),
    path(
        "corrections/<int:pk>/review/",
        correction_views.correction_review_submit,
        name="correction_review",
    ),
    # 社員管理
    path("employees/", employee_views.employee_list, name="employees"),
    path("employees/new/", employee_views.employee_create, name="employee_create"),
    path(
        "employees/number-candidate/",
        employee_views.employee_number_candidate,
        name="employee_number_candidate",
    ),
    # 社員情報の編集
    path("employees/<int:employee_id>/edit/", employee_views.employee_edit, name="employee_edit"),
    path(
        "employees/<int:employee_id>/status/",
        employee_views.employee_status,
        name="employee_status",
    ),
    path("employees/<int:employee_id>/id-card/", id_card_views.card_admin, name="id_card"),
    path(
        "employees/<int:employee_id>/id-card/revoke/",
        id_card_views.card_revoke,
        name="id_card_revoke",
    ),
    path("employees/<int:employee_id>/role/", role_views.employee_role, name="employee_role"),
    path("roles/", role_views.role_list, name="role_list"),
    # 月次詳細の対象（社員・年月）の選択
    path("months/", month_views.month_select, name="month_select"),
    # 社員別月次詳細
    path(
        "employees/<int:employee_id>/months/<int:year>/<int:month>/",
        month_views.employee_month,
        name="employee_month",
    ),
    # 月次確定・解除
    path(
        "employees/<int:employee_id>/months/<int:year>/<int:month>/finalize/",
        month_views.month_finalize,
        name="month_finalize",
    ),
    path(
        "employees/<int:employee_id>/months/<int:year>/<int:month>/reopen/",
        month_views.month_reopen,
        name="month_reopen",
    ),
    # CSV出力
    path(
        "employees/<int:employee_id>/months/<int:year>/<int:month>/csv/",
        export_batches.single_month_batch,
        name="month_csv",
    ),
    # 操作履歴
    path("audit/", views.audit_history, name="audit_history"),
    path("audit/<int:pk>/", views.audit_detail, name="audit_detail"),
    path(
        "employees/<int:employee_id>/employment/",
        employee_details.employment_edit,
        name="employment_edit",
    ),
    path(
        "employees/<int:employee_id>/months/<int:year>/<int:month>/proxy-correction/<int:day>/",
        proxy_corrections.proxy_correction,
        name="proxy_correction",
    ),
    path("corrections/<int:pk>/withdraw/", proxy_corrections.proxy_withdraw, name="proxy_withdraw"),
    # 全社員・部署別・個人別のCSV出力
    path("exports/", bulk_exports.bulk_export, name="bulk_export"),
    path("exports/<uuid:output_id>/", export_batches.batch_detail, name="batch_detail"),
    path(
        "exports/<uuid:output_id>/<str:output_format>/",
        export_batches.batch_download,
        name="batch_download",
    ),
    # 社員の初期パスワード再発行URL
    path(
        "employees/<int:employee_id>/reset-password/",
        employee_views.employee_reset_password,
        name="employee_password_reset",
    ),
    # 部署関連
    path("departments/", department_views.department_list, name="department_list"),
    path("departments/new/", department_views.department_create, name="department_create"),
    path(
        "departments/registrations/<uuid:operation_id>/",
        department_views.department_registration_result,
        name="department_registration_result",
    ),
    path("departments/<int:pk>/edit/", department_views.department_edit, name="department_edit"),
]
