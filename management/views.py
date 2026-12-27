"""勤怠一覧（A01）と操作履歴（A05）のビュー。

管理者画面のビューは、画面ごとにファイルを分けている。

    views.py             A01 勤怠一覧、A05 操作履歴
    correction_views.py  A02 修正申請の一覧・審査
    employee_views.py    A03 社員の一覧・登録・編集・初期パスワード再発行
    month_views.py       A04 月次詳細・確定・確定解除
    role_views.py        A06 権限管理
    department_views.py  A07 部署登録

権限は各ビューの business_admin_required で確認し、更新処理では services.py が
同じトランザクションの中で権限と対象の状態を再確認する（要件定義書 03・11章）。
"""

from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache

from auditlog.models import AuditLog

from .access import business_admin_required
from .navigation import remember_list_query
from .view_helpers import requested_month


@never_cache
@business_admin_required
def home(request):
    """管理者画面への切替後は勤怠一覧（A01）を開く。"""
    return redirect("management:attendance_list")


@never_cache
@business_admin_required
def attendance_list(request):
    """対象社員と対象月の勤怠を検索する。"""

    form, target_month = requested_month(request)

    if target_month is None:
        return render(
            request,
            "management/attendance_list.html",
            {"form": form, "entries": [], "page_obj": None},
            status=400,
        )

    return render(
        request,
        "management/attendance_list.html",
        {
            "form": form,
            "month_query": target_month.strftime("%Y-%m"),
            "keyword": request.GET.get("q", "").strip()[:100],
        },
    )


@never_cache
@business_admin_required
def audit_history(request):
    """操作履歴を新しい順に表示する。

    検索・絞り込み・1ページ25件の表示はテンプレートタグ a05_audit が行う。
    """
    remember_list_query(request, "a05", ("from_date", "to_date", "action", "q"))

    return render(request, "management/audit_history.html")


@never_cache
@business_admin_required
def audit_detail(request, pk):
    """操作履歴の詳細を閲覧する"""

    item = get_object_or_404(AuditLog, pk=pk)

    return render(request, "management/audit_detail.html", {"item": item})
