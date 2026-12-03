"""A01 管理者勤怠一覧の表示データ。

既存の社員検索、部署検索、状態検索、
月次集計、ページネーションを維持する。

F11: 日別未完了件数グラフを追加する。
"""

import re
from datetime import date
from urllib.parse import urlencode

from django import template
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db.models import Count, F, Q, Window
from django.db.models.functions import RowNumber
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from attendance.chart_data import (
    build_incomplete_count_chart,
)
from attendance.forms import OUT_OF_RANGE_MONTH_MESSAGE, is_supported_month
from attendance.models import ClockEvent, MonthlyClosing, WorkSession
from corrections.services import pending_corrections_by_employee

register = template.Library()


STATUS_OPTIONS = (
    ("all", "すべて"),
    ("attention", "確認が必要"),
    ("pending", "修正申請の審査待ち"),
    ("incomplete", "未完了の勤務あり"),
    ("finalized", "月次確定済み"),
    ("unfinalized", "月次未確定"),
)


def _month_from_query(raw_value):
    """対象月の取得と形式検証。"""

    current = timezone.localdate().replace(day=1)

    if not raw_value:
        return current, ""

    if not re.fullmatch(
        r"[0-9]{4}-(0[1-9]|1[0-2])",
        raw_value,
    ):
        return current, "対象月の形式が正しくありません。"

    try:
        year, month = map(
            int,
            raw_value.split("-"),
        )
        target_month = date(year, month, 1)

    except ValueError:
        return current, "対象月を確認してください。"

    if not is_supported_month(target_month):
        # 翌月を計算できない 9999年12月は、他の不正な年月と同じく当月表示に戻す。
        return current, OUT_OF_RANGE_MONTH_MESSAGE

    return target_month, ""


def _next_month(value):
    """翌月1日を返す。"""

    if value.month == 12:
        return date(value.year + 1, 1, 1)

    return date(value.year, value.month + 1, 1)


def _employee_month_url(employee, target_month):
    """社員別月次詳細URLを返す。"""

    kwargs = {
        "employee_id": employee.pk,
        "year": target_month.year,
        "month": target_month.month,
    }

    try:
        return reverse(
            "management:employee_month",
            kwargs=kwargs,
        )

    except NoReverseMatch:
        try:
            return reverse(
                "management:employee_month",
                args=[
                    employee.pk,
                    target_month.year,
                    target_month.month,
                ],
            )

        except NoReverseMatch:
            return ""


def _query_for_page(filters, page_number):
    """検索条件を引き継いだページURLを作成。"""

    params = {
        "month": filters["month"],
        "page": page_number,
    }

    for name in ("employee", "q", "department", "status", "active"):
        value = filters[name]

        if value and value != "all":
            params[name] = value

    return urlencode(params)


def _add_recent_events(rows, first_day, end_day, limit=10):
    """表示中の社員に、対象月の原打刻を新しい順に limit 件まで付ける。"""
    events = {row["employee"].pk: [] for row in rows}
    for event in ClockEvent.objects.filter(
        work_session__employee_id__in=events,
        work_session__work_date__gte=first_day, work_session__work_date__lt=end_day,
    ).annotate(rank=Window(
        RowNumber(), partition_by=F("work_session__employee_id"), order_by=("-recorded_at", "-pk"),
    )).filter(rank__lte=limit).select_related("work_session").order_by("-recorded_at", "-pk"):
        events[event.work_session.employee_id].append(event)
    for row in rows:
        row["events"] = events[row["employee"].pk]


@register.simple_tag(takes_context=True)
def a01_snapshot(context):
    """管理者の勤怠一覧とグラフを集計する。"""

    request = context.get("request")

    # ------------------------------------------
    # 権限
    # ------------------------------------------

    if (
        request is None
        or not request.user.is_authenticated
        or not request.user.is_active
        or not getattr(
            request.user,
            "is_business_admin",
            False,
        )
    ):
        return {"allowed": False}

    # ------------------------------------------
    # 対象月・フィルター
    # ------------------------------------------

    target_month, month_error = _month_from_query(request.GET.get("month", ""))

    filters = {
        "month": target_month.strftime("%Y-%m"),
        "q": request.GET.get("q", "").strip()[:100],
        "department": request.GET.get("department", "").strip()[:100],
        "status": request.GET.get("status", "all"),
        "active": request.GET.get("active", "all"),
    }

    allowed_statuses = {name for name, _ in STATUS_OPTIONS}

    if filters["status"] not in allowed_statuses:
        filters["status"] = "all"
    if filters["active"] not in {"all", "active", "inactive"}:
        filters["active"] = "all"

    # A04 から「対象社員・月」で絞って開く場合の社員ID（07章 F08）
    raw_employee = request.GET.get("employee", "").strip()
    employee_filter = (
        int(raw_employee)
        if raw_employee.isascii() and raw_employee.isdecimal() and len(raw_employee) <= 18
        else None
    )
    filters["employee"] = str(employee_filter) if employee_filter is not None else ""

    # ------------------------------------------
    # 社員一覧
    # ------------------------------------------

    Employee = get_user_model()

    # 未確定月は社員ごとに現行部署を参照するため、在籍情報も一度に取得する。
    employee_qs = Employee.objects.select_related("employment_info").filter(
        is_staff=False, is_superuser=False,
    )
    if employee_filter is not None:
        employee_qs = employee_qs.filter(pk=employee_filter)
    employees = list(employee_qs.order_by("employee_number"))
    if filters["active"] == "active":
        employees = [employee for employee in employees if employee.is_active]
    elif filters["active"] == "inactive":
        employees = [employee for employee in employees if not employee.is_active]

    # ------------------------------------------
    # 05章：確定済み月は現行確定版、未確定月は現行の社員情報を
    # 検索と表示の両方に使う。利用状態は常に現在の状態。
    # ------------------------------------------

    finalized_snapshots = {
        employee_id: snapshot or {}
        for employee_id, snapshot in MonthlyClosing.objects.filter(
            employee_id__in=[item.pk for item in employees],
            target_month=target_month,
            status=MonthlyClosing.Status.FINALIZED,
        ).values_list("employee_id", "snapshot")
    }

    identities = {}
    for employee in employees:
        frozen = finalized_snapshots.get(employee.pk)
        if frozen:
            name = frozen.get("name", "")
            identities[employee.pk] = {
                "employee_number": frozen.get("employee_number", ""),
                "display_name": name,
                "department": frozen.get("department", ""),
                "search_text": f"{frozen.get('employee_number', '')} {name} {name.replace(' ', '')}",
                "frozen": True,
            }
        else:
            identities[employee.pk] = {
                "employee_number": employee.employee_number,
                "display_name": employee.display_name,
                "department": str(getattr(employee, "department", "") or ""),
                "search_text": (
                    f"{employee.employee_number} "
                    f"{employee.first_name} "
                    f"{employee.last_name} "
                    f"{employee.last_name} "
                    f"{employee.first_name} "
                    f"{employee.last_name}{employee.first_name}"
                ),
                "frozen": False,
            }

    department_names = sorted(
        {identity["department"] for identity in identities.values()} - {""}
    )

    # ------------------------------------------
    # 社員番号・氏名検索
    # ------------------------------------------

    q = filters["q"].casefold()

    if q:
        employees = [
            employee
            for employee in employees
            if q in identities[employee.pk]["search_text"].casefold()
        ]

    # ------------------------------------------
    # 部署検索
    # ------------------------------------------

    if filters["department"]:
        employees = [
            employee
            for employee in employees
            if identities[employee.pk]["department"] == filters["department"]
        ]

    employee_ids = [item.pk for item in employees]

    end_month = _next_month(target_month)

    # ------------------------------------------
    # 勤怠・申請・月次確定の集計
    # ------------------------------------------

    stats = {}
    pending_counts = {}
    finalized_ids = set(finalized_snapshots) & set(employee_ids)

    if employee_ids:

        session_qs = (
            WorkSession.objects.filter(
                employee_id__in=employee_ids,
                work_date__gte=target_month,
                work_date__lt=end_month,
            )
            .values("employee_id")
            .annotate(
                records=Count("pk"),
                completed=Count(
                    "pk",
                    filter=Q(status=WorkSession.Status.COMPLETED),
                ),
                incomplete=Count(
                    "pk",
                    filter=Q(
                        status__in=(
                            WorkSession.Status.WORKING,
                            WorkSession.Status.ON_BREAK,
                        )
                    ),
                ),
            )
        )

        stats = {item["employee_id"]: item for item in session_qs}

        # 07章：月をまたぐ勤務日の移動申請は移動元・移動先の両月で数える。
        pending_counts = {
            employee_id: len(ids)
            for employee_id, ids in pending_corrections_by_employee(
                employee_ids, target_month,
            ).items()
        }

    # ------------------------------------------
    # 社員別の一覧行
    # ------------------------------------------

    rows = []

    for employee in employees:
        employee_stats = stats.get(
            employee.pk,
            {},
        )

        completed = employee_stats.get("completed", 0)

        incomplete = employee_stats.get("incomplete", 0)

        pending = pending_counts.get(employee.pk, 0)

        records = employee_stats.get("records", 0)

        finalized = employee.pk in finalized_ids

        if pending:
            label = "審査待ちあり"
            tone = "warning"

        elif incomplete:
            label = "未完了あり"
            tone = "danger"

        elif finalized:
            label = "確定済み"
            tone = "success"

        elif completed:
            label = "記録あり"
            tone = "info"

        else:
            label = "記録なし"
            tone = "neutral"

        matches = {
            "all": True,
            "attention": bool(pending or incomplete),
            "pending": bool(pending),
            "incomplete": bool(incomplete),
            "finalized": finalized,
            "unfinalized": not finalized,
        }

        if not matches[filters["status"]]:
            continue

        identity = identities[employee.pk]
        rows.append(
            {
                "employee": employee,
                "display_name": identity["display_name"],
                "employee_number": identity["employee_number"],
                "department": identity["department"] or "未設定",
                "identity_frozen": identity["frozen"],
                "completed": completed,
                "incomplete": incomplete,
                "pending": pending,
                "records": records,
                "finalized": finalized,
                "status_label": label,
                "tone": tone,
                "detail_url": _employee_month_url(
                    employee,
                    target_month,
                ),
            }
        )

    # ------------------------------------------
    # F11: グラフ用データ
    # ------------------------------------------

    # ページネーション前の検索結果を使用。
    selected_employee_ids = [row["employee"].pk for row in rows]

    incomplete_chart = build_incomplete_count_chart(
        target_month,
        selected_employee_ids,
        dom_id="f11-a01",
    )

    # ------------------------------------------
    # ページネーション
    # ------------------------------------------

    paginator = Paginator(rows, 25)

    page_obj = paginator.get_page(request.GET.get("page"))
    _add_recent_events(page_obj.object_list, target_month, end_month)

    # ------------------------------------------
    # テンプレートへの戻り値
    # ------------------------------------------

    # ------------------------------------------
    # 07章 F08：A04 から対象社員・月で絞って開いた場合の戻り先
    # ------------------------------------------

    focus = None
    if employee_filter is not None and employees:
        focus_employee = employees[0]
        focus = {
            "display_name": identities[focus_employee.pk]["display_name"],
            "employee_number": identities[focus_employee.pk]["employee_number"],
            "a04_url": _employee_month_url(focus_employee, target_month),
            "incomplete_days": list(
                WorkSession.objects.filter(
                    employee=focus_employee,
                    work_date__gte=target_month,
                    work_date__lt=end_month,
                    status__in=(WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK),
                ).order_by("work_date").values_list("work_date", flat=True)
            ),
        }

    return {
        "allowed": True,
        "focus": focus,
        "filters": filters,
        "month_error": month_error,
        "target_month": target_month,
        "departments": department_names,
        "status_options": STATUS_OPTIONS,
        "page_obj": page_obj,
        "current_query": _query_for_page(filters, page_obj.number),
        "employee_count": len(rows),
        "pending_count": sum(row["pending"] for row in rows),
        "incomplete_count": sum(row["incomplete"] for row in rows),
        "finalized_count": sum(1 for row in rows if row["finalized"]),
        "incomplete_chart": incomplete_chart,
        "previous_query": (
            _query_for_page(
                filters,
                page_obj.previous_page_number(),
            )
            if page_obj.has_previous()
            else ""
        ),
        "next_query": (
            _query_for_page(
                filters,
                page_obj.next_page_number(),
            )
            if page_obj.has_next()
            else ""
        ),
    }
