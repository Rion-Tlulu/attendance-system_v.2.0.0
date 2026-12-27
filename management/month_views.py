"""A04：社員の月次詳細・月次確定・確定解除。"""

from datetime import date
from urllib.parse import parse_qsl, urlencode

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from attendance.forms import MonthSelectForm
from attendance.models import MonthlyClosing
from attendance.reporting import build_monthly_report
from attendance.validation import employed_during_month, month_integrity_issues
from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure
from corrections.models import CorrectionRequest
from corrections.services import correction_work_days, pending_corrections_by_employee

from .access import business_admin_required
from .export_batches import export_confirmation, export_issues, export_roster, frozen_dates
from .forms import MonthClosingForm
from .reconciliation import reconciliation_matches, reconciliation_token
from .services import AdminActionError, finalize_month, reopen_month
from .view_helpers import (
    employee_id_from_query,
    month_from_url,
    requested_month,
    selectable_employees,
)

Employee = get_user_model()

A01_QUERY_KEYS = {"month", "page", "q", "department", "status", "active"}


def _redirect_to_month(employee_id, year, month):
    return redirect("management:employee_month", employee_id=employee_id, year=year, month=month)


def _adjacent_month_date(month, offset):
    """前月・翌月の1日を返す（範囲外は None）。"""

    index = month.year * 12 + month.month - 1 + offset
    year, zero_month = divmod(index, 12)
    if not 1 <= year <= 9999:
        return None
    return date(year, zero_month + 1, 1)


# ==========================================
# 対象の社員・年月の選択
# ==========================================


@never_cache
@business_admin_required
@require_GET
def month_select(request):
    """A04 の対象が未選択のとき、社員と年月の選択へ案内する（21章。左メニューの移動先）。"""

    form, target_month = requested_month(request)
    employees = selectable_employees()

    employee = None
    employee_error = ""
    if "employee" in request.GET:
        employee_id = employee_id_from_query(request)
        if employee_id is not None:
            employee = employees.filter(pk=employee_id).first()
        if employee is None:
            employee_error = "対象社員を選択してください。"
        elif target_month is not None:
            return _redirect_to_month(employee.pk, target_month.year, target_month.month)

    return render(
        request,
        "management/month_select.html",
        {
            "selector_form": form,
            "month_employees": employees,
            "selected_employee": employee,
            "employee_error": employee_error,
        },
    )


# ==========================================
# 月次詳細
# ==========================================


def _remember_a01_query(request):
    """A01 から開いたときの検索条件を残し、「一覧へ戻る」で同じ条件に戻せるようにする。"""

    query = request.GET.get("back", "")
    if query and len(query) <= 512:
        parameters = parse_qsl(query, keep_blank_values=True)
        # A04 から社員を絞って開いた A01（employee 付き）は、元の一覧条件を上書きしない。
        if all(key in A01_QUERY_KEYS for key, _ in parameters):
            request.session["a01_back_query"] = urlencode(parameters)
    return request.session.get("a01_back_query", "")


def _pending_corrections(employee, target_month):
    """対象月の勤務日が関係する審査中の申請（07章：月をまたぐ移動申請は両月に数える）。"""

    ids = pending_corrections_by_employee([employee.pk], target_month).get(employee.pk, [])
    corrections = list(
        CorrectionRequest.objects.filter(pk__in=ids)
        .select_related("requested_by")
        .order_by("work_date", "pk")
    )
    for item in corrections:
        item.related_days = sorted(correction_work_days(item.work_date, item.proposal))
        item.crosses_month = any(day.replace(day=1) != target_month for day in item.related_days)
    return corrections


def _finalize_blockers(user, employee, target_month, report, pending_count, integrity_issues):
    """月次確定できない理由の一覧。空なら確定できる（最終判定は finalize_month() が行う）。"""

    if report.is_finalized:
        return []

    blockers = []
    month_query = target_month.strftime("%Y-%m")

    if employee.pk == user.pk:
        blockers.append({"text": "自分自身の月次勤怠は別の管理者が確定します。"})

    if target_month >= timezone.localdate().replace(day=1):
        opens_on = _adjacent_month_date(target_month, 1)
        text = "対象月が終了していません。"
        if opens_on:
            text = (
                "対象月が終了していません"
                f"（{opens_on.year}年{opens_on.month}月1日 00:00 以降に確定できます）。"
            )
        blockers.append({"text": text})

    if not employed_during_month(employee, target_month):
        blockers.append({"text": "対象月に在籍日がありません。"})

    if report.incomplete_count:
        query = urlencode({"month": month_query, "employee": employee.pk})
        blockers.append(
            {
                "text": f"未完了の勤務が{report.incomplete_count}件あります。",
                "url": f"{reverse('management:attendance_list')}?{query}",
                "link_label": "勤怠一覧で未完了を確認",
            }
        )

    if pending_count:
        query = urlencode({"status": "pending", "employee": employee.pk, "month": month_query})
        blockers.append(
            {
                "text": f"審査中の修正申請が{pending_count}件あります。",
                "url": f"{reverse('management:corrections')}?{query}",
                "link_label": "申請一覧で審査中を確認",
            }
        )

    if integrity_issues:
        blockers.append({"text": f"勤務の不整合が{len(integrity_issues)}件あります（下記参照）。"})

    return blockers


def _csv_state(user, employee, target_month, closing, state_token):
    """確定済みの月について、（CSV出力の確認情報, 出力できない理由）を返す。"""

    closings = {employee.pk: closing} if closing.snapshot else {}

    issue = export_issues([employee], closings, target_month).get(employee.pk, "")
    if issue:
        return "", issue

    if not reconciliation_matches(employee, target_month, state_token):
        return "", "表示中に確定版が変わりました。画面を開き直して対象を確認してください。"

    roster = export_roster([employee], closings)
    return export_confirmation(user.pk, target_month, roster), ""


@never_cache
@business_admin_required
def employee_month(request, employee_id, year, month):
    """指定した社員の月次勤怠を確認する。"""

    employee = get_object_or_404(selectable_employees(), pk=employee_id)
    target_month = month_from_url(year, month)

    # 画面上部の選択欄から、別の社員・年月へ移動する。
    selector_form = MonthSelectForm(
        request.GET if "month" in request.GET else None,
        initial={"month": target_month.strftime("%Y-%m")},
    )
    if "employee" in request.GET and selector_form.is_valid():
        selected_id = employee_id_from_query(request)
        if selected_id is None:
            raise Http404("対象社員を確認してください。")
        selected = get_object_or_404(selectable_employees(), pk=selected_id)
        selected_month = selector_form.cleaned_data["month"]
        return _redirect_to_month(selected.pk, selected_month.year, selected_month.month)

    # 集計を始める前の状態を控え、集計中や確定前に勤務が変わったことを見分ける。
    state_token = reconciliation_token(employee, target_month)

    report = build_monthly_report(employee, target_month)
    closing = MonthlyClosing.objects.filter(employee=employee, target_month=target_month).first()

    # 確定済みの月は、確定した時点の社員番号・氏名・部署を表示する。
    frozen = {}
    if closing and closing.status == MonthlyClosing.Status.FINALIZED:
        frozen = closing.snapshot

    pending_corrections = _pending_corrections(employee, target_month)
    integrity_issues = month_integrity_issues(
        employee, target_month, dates=frozen_dates(frozen) if frozen else None
    )
    blockers = _finalize_blockers(
        request.user, employee, target_month, report, len(pending_corrections), integrity_issues
    )

    csv_confirmation = csv_issue = ""
    can_finalize = False
    if report.is_finalized:
        csv_confirmation, csv_issue = _csv_state(
            request.user, employee, target_month, closing, state_token
        )
    elif not blockers:
        can_finalize = reconciliation_matches(employee, target_month, state_token)

    # 翌月へのリンクは当月まで（未来の月は開かない）
    current_month = timezone.localdate().replace(day=1)
    next_month = _adjacent_month_date(target_month, 1)
    if next_month is not None and next_month > current_month:
        next_month = None

    return TemplateResponse(
        request,
        "management/employee_month.html",
        {
            "employee": employee,
            "display_employee_number": frozen.get("employee_number", employee.employee_number),
            "display_employee_name": frozen.get("name", employee.display_name),
            "display_employee_department": frozen.get("department", employee.department),
            "selector_form": selector_form,
            "month_employees": selectable_employees(),
            "back_query": _remember_a01_query(request),
            "previous_month": _adjacent_month_date(target_month, -1),
            "next_month": next_month,
            "report": report,
            "rows": report.rows,
            "completed_day_count": sum(row.work_seconds is not None for row in report.rows),
            "no_record_count": sum(row.record_key == "no_record" for row in report.rows),
            "integrity_issues": integrity_issues,
            "pending_count": len(pending_corrections),
            "pending_corrections": pending_corrections,
            "finalize_blockers": blockers,
            "can_finalize": can_finalize,
            "closing_form": MonthClosingForm(initial={"reconciliation_token": state_token}),
            "month_is_past": target_month < current_month,
            "csv_confirmation": csv_confirmation,
            "csv_issue": csv_issue,
        },
    )


# ==========================================
# 月次確定・確定解除
# ==========================================


@never_cache
@business_admin_required
@require_POST
def month_finalize(request, employee_id, year, month):
    """社員の月次勤怠を確定する。"""

    target_month = month_from_url(year, month)
    form = MonthClosingForm(request.POST)
    if not form.is_valid():
        messages.error(request, "別管理資料との照合を確認してください")
        return _redirect_to_month(employee_id, year, month)

    try:
        if not form.cleaned_data["reconciliation_token"]:
            raise AdminActionError("最新の月次画面で照合を確認してください。")
        finalize_month(
            manager_id=request.user.pk,
            employee_id=employee_id,
            target_month=target_month,
            checked_no_record=form.cleaned_data["checked_no_record"],
            expected_reconciliation=form.cleaned_data["reconciliation_token"],
        )
    except (AdminActionError, Employee.DoesNotExist) as exc:
        messages.error(request, str(exc))
    except SAVE_FAILURE_ERRORS:
        log_save_failure("month_finalize", employee_id=employee_id, month=target_month)
        messages.error(request, UNCONFIRMED_SAVE_MESSAGE)
    else:
        messages.success(request, "月次勤怠を確定しました")

    return _redirect_to_month(employee_id, year, month)


@never_cache
@business_admin_required
@require_POST
def month_reopen(request, employee_id, year, month):
    """確定済みの月次勤怠を解除する。"""

    target_month = month_from_url(year, month)
    try:
        reopen_month(
            manager_id=request.user.pk,
            employee_id=employee_id,
            target_month=target_month,
            reason=request.POST.get("reason", ""),
        )
    except (AdminActionError, Employee.DoesNotExist) as exc:
        messages.error(request, str(exc))
    except SAVE_FAILURE_ERRORS:
        log_save_failure("month_reopen", employee_id=employee_id, month=target_month)
        messages.error(request, UNCONFIRMED_SAVE_MESSAGE)
    else:
        messages.success(request, "月次勤怠の確定を解除しました")

    return _redirect_to_month(employee_id, year, month)
