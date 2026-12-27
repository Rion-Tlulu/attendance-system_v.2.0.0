"""A01 勤怠一覧の表示データ。

テンプレートから {% a01_snapshot as snapshot %} のように呼び出す。処理の流れは次のとおり。

    検索条件を読む → 社員を絞り込む → 勤怠と申請を集計する → 1人1行にする → ページに分ける
"""

import re
from datetime import date
from urllib.parse import urlencode

from django import template
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.urls import reverse
from django.utils import timezone

from attendance.chart_data import build_incomplete_count_chart
from attendance.forms import OUT_OF_RANGE_MONTH_MESSAGE, is_supported_month
from attendance.models import MonthlyClosing
from attendance.reporting import WorkDayCounts, count_work_days
from corrections.services import pending_corrections_by_employee
from management.access import is_active_business_admin
from management.navigation import page_links
from management.view_helpers import employee_id_from_query

register = template.Library()


STATUS_OPTIONS = (
    ("all", "すべて"),
    ("attention", "確認が必要"),
    ("pending", "修正申請の審査待ち"),
    ("incomplete", "未完了の勤務あり"),
    ("finalized", "月次確定済み"),
    ("unfinalized", "月次未確定"),
)


# ------------------------------------------
# 検索条件
# ------------------------------------------


def _month_from_query(raw_value):
    """?month=YYYY-MM を（対象月の1日, エラー文）にする。正しくない場合は当月を使う。"""

    current = timezone.localdate().replace(day=1)

    if not raw_value:
        return current, ""

    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", raw_value):
        return current, "対象月の形式が正しくありません。"

    year, month = raw_value.split("-")
    try:
        target_month = date(int(year), int(month), 1)
    except ValueError:
        return current, "対象月を確認してください。"

    if not is_supported_month(target_month):
        # 翌月を計算できない 9999年12月は、他の不正な年月と同じく当月表示に戻す。
        return current, OUT_OF_RANGE_MONTH_MESSAGE

    return target_month, ""


def _read_filters(request, target_month):
    """URL の検索条件を読む。選択肢にない値は「すべて」にする。"""

    status = request.GET.get("status", "all")
    if status not in dict(STATUS_OPTIONS):
        status = "all"

    active = request.GET.get("active", "all")
    if active not in ("all", "active", "inactive"):
        active = "all"

    # A04 から「対象社員・月」で絞って開く場合の社員ID（07章 F08）
    employee_id = employee_id_from_query(request)

    return {
        "month": target_month.strftime("%Y-%m"),
        "q": request.GET.get("q", "").strip()[:100],
        "department": request.GET.get("department", "").strip()[:100],
        "status": status,
        "active": active,
        "employee": "" if employee_id is None else str(employee_id),
    }


# ------------------------------------------
# 社員の絞り込み
# ------------------------------------------


def _load_employees(filters):
    """対象の社員を社員番号順に取得する。"""

    # 未確定月は社員ごとに現行部署を参照するため、在籍情報も一度に取得する。
    employees = (
        get_user_model()
        .objects.filter(is_staff=False, is_superuser=False)
        .select_related("employment_info")
        .order_by("employee_number")
    )
    if filters["employee"]:
        employees = employees.filter(pk=int(filters["employee"]))
    if filters["active"] != "all":
        employees = employees.filter(is_active=(filters["active"] == "active"))
    return list(employees)


def _finalized_snapshots(employees, target_month):
    """対象月が確定済みの社員について、確定した時点の記録を {社員ID: 記録} で返す。"""

    closings = MonthlyClosing.objects.filter(
        employee_id__in=[employee.pk for employee in employees],
        target_month=target_month,
        status=MonthlyClosing.Status.FINALIZED,
    )
    return {
        employee_id: snapshot or {}
        for employee_id, snapshot in closings.values_list("employee_id", "snapshot")
    }


def _identity(employee, snapshot):
    """検索と表示に使う社員情報。

    05章：確定済みの月は確定した時点の情報、未確定の月は現在の情報を使う。
    """

    if snapshot:
        number = snapshot.get("employee_number", "")
        name = snapshot.get("name", "")
        return {
            "employee_number": number,
            "display_name": name,
            "department": snapshot.get("department", ""),
            "search_text": f"{number} {name} {name.replace(' ', '')}",
            "frozen": True,
        }

    first, last = employee.first_name, employee.last_name
    return {
        "employee_number": employee.employee_number,
        "display_name": employee.display_name,
        "department": employee.department,
        # 「姓 名」「名 姓」「姓名」のどの書き方でも検索できるようにする。
        "search_text": f"{employee.employee_number} {first} {last} {last} {first} {last}{first}",
        "frozen": False,
    }


def _matches_person(identity, filters):
    """氏名・社員番号と部署の条件に合うかどうか。"""

    if filters["q"].casefold() not in identity["search_text"].casefold():
        return False
    return not filters["department"] or identity["department"] == filters["department"]


# ------------------------------------------
# 一覧の行
# ------------------------------------------


def _next_month(value):
    """翌月の1日を返す。"""

    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def _month_url(employee, target_month):
    return reverse(
        "management:employee_month", args=[employee.pk, target_month.year, target_month.month]
    )


def _status_label(row):
    """状態欄の（表示名, 色）。先に確認が必要なものを優先する。"""

    if row["pending"]:
        return "審査待ちあり", "warning"
    if row["incomplete"]:
        return "未完了あり", "danger"
    if row["finalized"]:
        return "確定済み", "success"
    if row["completed"]:
        return "記録あり", "info"
    return "記録なし", "neutral"


def _matches_status(row, status):
    """状態の絞り込み条件に合うかどうか。"""

    if status == "attention":
        return bool(row["pending"] or row["incomplete"])
    if status in ("pending", "incomplete"):
        return bool(row[status])
    if status == "finalized":
        return row["finalized"]
    if status == "unfinalized":
        return not row["finalized"]
    return True


def _build_row(employee, identity, counts, pending, target_month):
    """社員1人分の行。"""

    row = {
        "employee": employee,
        "display_name": identity["display_name"],
        "employee_number": identity["employee_number"],
        "department": identity["department"] or "未設定",
        "identity_frozen": identity["frozen"],
        "completed": counts.completed,
        "incomplete": len(counts.incomplete_days),
        "pending": pending,
        "finalized": identity["finalized"],
        "detail_url": _month_url(employee, target_month),
    }
    row["status_label"], row["tone"] = _status_label(row)
    return row


@register.simple_tag(takes_context=True)
def a01_snapshot(context):
    """管理者の勤怠一覧とグラフを集計する。"""

    request = context.get("request")
    if request is None or not is_active_business_admin(request.user):
        return {"allowed": False}

    target_month, month_error = _month_from_query(request.GET.get("month", ""))
    filters = _read_filters(request, target_month)

    # ---- 社員の絞り込み ----

    employees = _load_employees(filters)
    snapshots = _finalized_snapshots(employees, target_month)
    identities = {}
    for employee in employees:
        identity = _identity(employee, snapshots.get(employee.pk))
        identity["finalized"] = employee.pk in snapshots
        identities[employee.pk] = identity

    # 部署の選択肢は、氏名や部署で絞り込む前の社員から作る。
    departments = sorted({item["department"] for item in identities.values()} - {""})

    employees = [item for item in employees if _matches_person(identities[item.pk], filters)]
    employee_ids = [employee.pk for employee in employees]

    # ---- 勤怠と申請の集計（社員ごとではなく、まとめて1回で読む） ----

    work_days = {}
    pending_ids = {}
    if employee_ids:
        next_month = _next_month(target_month)
        # 完了・未完了の基準は月次詳細（A04）と同じ。
        work_days = count_work_days(employee_ids, target_month, next_month)
        # 07章：月をまたぐ勤務日の移動申請は移動元・移動先の両月で数える。
        pending_ids = pending_corrections_by_employee(employee_ids, target_month)

    # ---- 一覧の行 ----

    rows = []
    for employee in employees:
        row = _build_row(
            employee,
            identities[employee.pk],
            work_days.get(employee.pk, WorkDayCounts()),
            len(pending_ids.get(employee.pk, [])),
            target_month,
        )
        if _matches_status(row, filters["status"]):
            rows.append(row)

    # ---- A04 から対象社員・月で絞って開いた場合の戻り先（07章 F08） ----

    focus = None
    if filters["employee"] and employees:
        employee = employees[0]
        focus = {
            "display_name": identities[employee.pk]["display_name"],
            "employee_number": identities[employee.pk]["employee_number"],
            "a04_url": _month_url(employee, target_month),
            "incomplete_days": work_days.get(employee.pk, WorkDayCounts()).incomplete_days,
        }

    page_obj = Paginator(rows, 25).get_page(request.GET.get("page"))

    # ページを移動しても保つ検索条件。初期値の「すべて」と空欄は URL に含めない。
    link_filters = {name: value for name, value in filters.items() if value and value != "all"}

    return {
        "allowed": True,
        "focus": focus,
        "filters": filters,
        "month_error": month_error,
        "target_month": target_month,
        "departments": departments,
        "status_options": STATUS_OPTIONS,
        "page_obj": page_obj,
        "current_query": urlencode({**link_filters, "page": page_obj.number}),
        **page_links(page_obj, link_filters),
        # 件数とグラフは、表示中のページだけでなく検索結果の全員を対象にする。
        "employee_count": len(rows),
        "pending_count": sum(row["pending"] for row in rows),
        "incomplete_count": sum(row["incomplete"] for row in rows),
        "finalized_count": sum(row["finalized"] for row in rows),
        "incomplete_chart": build_incomplete_count_chart(
            target_month,
            [row["employee"].pk for row in rows],
            dom_id="f11-a01",
            work_days=work_days,
        ),
    }
