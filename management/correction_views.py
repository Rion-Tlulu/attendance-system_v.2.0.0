"""A02：修正申請の一覧と審査（承認・差戻し）。"""

import logging
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from attendance.forms import MonthSelectForm
from attendance.models import WorkSession
from corrections.models import CorrectionRequest
from corrections.services import (
    correction_ids_touching_month,
    correction_work_days,
    current_values,
    is_month_finalized,
    submitted_values,
)

from .access import business_admin_required
from .forms import ReviewForm
from .navigation import remember_list_query
from .services import AdminActionError, review_correction
from .view_helpers import employee_id_from_query, selectable_employees

logger = logging.getLogger(__name__)

STATUS_FILTERS = ("all", "pending", "approved", "returned", "withdrawn")
KIND_FILTERS = ("all", "normal", "proxy")


def _reviewable_requests():
    """A01・A04 と同じ社員範囲で、一覧と詳細を取得する。"""
    return CorrectionRequest.objects.filter(
        employee__is_staff=False, employee__is_superuser=False
    ).select_related("requested_by", "employee", "work_session")


# ==========================================
# 一覧
# ==========================================


def _choice(request, name, choices, default):
    """URL の絞り込み条件を読む。選択肢にない値は default に置き換える。"""

    value = request.GET.get(name, default)
    return value if value in choices else default


def _month_filter(request):
    """?month= を対象月の1日にする。指定がない場合と正しくない場合は None。"""

    form = MonthSelectForm({"month": request.GET.get("month", "").strip()})
    return form.cleaned_data["month"] if form.is_valid() else None


def _search_by_person(queryset, keyword):
    """対象社員または申請者の、社員番号・氏名で絞り込む。"""

    conditions = Q()
    for person in ("employee", "requested_by"):
        for field in ("employee_number", "first_name", "last_name"):
            conditions |= Q(**{f"{person}__{field}__icontains": keyword})
    return queryset.filter(conditions)


@never_cache
@business_admin_required
def correction_queue(request):
    """修正申請を状態別に一覧表示する。"""

    remember_list_query(request, "a02", ("status", "kind", "q", "employee", "month"))

    # ---- 絞り込み条件 ----

    status = _choice(request, "status", STATUS_FILTERS, "pending")
    kind = _choice(request, "kind", KIND_FILTERS, "all")
    keyword = request.GET.get("q", "").strip()[:100]
    # 07章 F08：A04 から開いたときは、対象社員と月でも絞り込む。
    employee_id = employee_id_from_query(request)
    month = _month_filter(request)

    queryset = _reviewable_requests().order_by("-created_at", "-pk")
    if status != "all":
        queryset = queryset.filter(status=status)
    if kind != "all":
        queryset = queryset.filter(is_proxy=(kind == "proxy"))
    if keyword:
        queryset = _search_by_person(queryset, keyword)
    if employee_id is not None:
        queryset = queryset.filter(employee_id=employee_id)
    if month is not None:
        # 月をまたぐ移動申請は、移動元と移動先の両方の月に表示する。
        queryset = queryset.filter(pk__in=correction_ids_touching_month(queryset, month))

    # ---- A04 へ戻るリンク（審査後の画面でも使うため、セッションに残す） ----

    focus_employee = None
    if employee_id is not None:
        focus_employee = selectable_employees().filter(pk=employee_id).first()

    a04_return_url = ""
    request.session["a02_a04_return"] = None
    if focus_employee is not None and month is not None:
        a04_return_url = reverse(
            "management:employee_month", args=[focus_employee.pk, month.year, month.month]
        )
        request.session["a02_a04_return"] = {
            "url": a04_return_url,
            "employee_id": focus_employee.pk,
        }

    # ---- 1ページ分の一覧と、詳細を表示する1件（選択がなければ先頭） ----

    page_obj = Paginator(queryset, 25).get_page(request.GET.get("page"))
    corrections = list(page_obj)
    selected = corrections[0] if corrections else None
    for item in corrections:
        if str(item.pk) == request.GET.get("selected"):
            selected = item
    review_context = _review_context(request, selected) if selected else {}

    # ページを移動しても絞り込みを保つための URL の条件
    query = {"status": status, "kind": kind, "q": keyword}
    employee_filter = request.GET["employee"].strip() if employee_id is not None else ""
    month_filter = request.GET["month"].strip() if month is not None else ""
    if employee_filter:
        query["employee"] = employee_filter
    if month_filter:
        query["month"] = month_filter

    return TemplateResponse(
        request,
        "management/correction_queue.html",
        {
            "page_obj": page_obj,
            **review_context,
            "status_filter": status,
            "kind_filter": kind,
            "keyword": keyword,
            "focus_employee": focus_employee,
            "focus_month": month,
            "employee_filter": employee_filter,
            "month_filter": month_filter,
            "a04_return_url": a04_return_url,
            "filter_query": urlencode(query),
        },
    )


# ==========================================
# 詳細・承認・差戻し
# ==========================================


def _review_context(request, correction, form=None):
    """申請1件の詳細と、ログイン中の管理者ができる操作をまとめる。"""

    user = request.user
    author = correction.requested_by
    session = correction.work_session
    if session is None:
        session = WorkSession.objects.filter(
            employee=correction.employee, work_date=correction.work_date
        ).first()

    is_pending = correction.status == CorrectionRequest.Status.PENDING
    month_finalized = is_month_finalized(correction.employee, correction.work_date)

    # 申請した後に勤務データが変わっていないか
    current_version = session.version if session else None
    version_matches = correction.original_version == current_version

    # 自分が関係する申請は審査できない
    is_self_request = user.pk in (correction.requested_by_id, correction.employee_id)

    # 代理申請は、対象社員が停止中で、申請者が有効な管理者の間だけ審査できる
    author_is_admin = author.is_active and author.is_business_admin
    proxy_is_valid = not correction.employee.is_active and author_is_admin

    # 版が変わった申請も差戻しはできるため、version_matches はここでは見ない
    can_review = (
        is_pending
        and not is_self_request
        and not month_finalized
        and (not correction.is_proxy or proxy_is_valid)
    )
    can_proxy_withdraw = (
        is_pending
        and correction.is_proxy
        and user.pk != correction.employee_id
        and (user.pk == correction.requested_by_id or not author_is_admin)
    )

    # A04 → A02 と絞り込んで開いた場合は、処理後に同じ社員・月の A04 へ戻れるようにする。
    a04_return = request.session.get("a02_a04_return") or {}
    a04_return_url = ""
    if a04_return.get("employee_id") == correction.employee_id:
        a04_return_url = a04_return.get("url", "")

    current = current_values(session)
    original_label = "申請時の値"
    if is_pending and version_matches:
        # 審査中で版が同じ間は、申請時の値がそのまま現在の有効値。
        original_label = "申請時の値（現在の有効値）"

    return {
        "correction": correction,
        "a04_return_url": a04_return_url,
        "correction_work_days": sorted(
            correction_work_days(correction.work_date, correction.proposal)
        ),
        "current_values": current,
        # 履歴のない旧データは、申請時の値の代わりに現在値を表示する（05章）
        "original_values": submitted_values(correction) or current,
        "original_label": original_label,
        "current_changed": is_pending and not version_matches,
        "can_review": can_review,
        "month_finalized": month_finalized,
        "version_matches": version_matches,
        "is_self_request": is_self_request,
        "can_proxy_withdraw": can_proxy_withdraw,
        "proxy_author_invalid": not author_is_admin,
        "form": form if form is not None else ReviewForm(),
    }


@never_cache
@business_admin_required
def correction_review_detail(request, pk, form=None):
    """修正前後を比較して申請を審査する画面。"""

    correction = get_object_or_404(_reviewable_requests(), pk=pk)

    return TemplateResponse(
        request, "management/correction_review.html", _review_context(request, correction, form)
    )


@never_cache
@business_admin_required
@require_POST
def correction_review_submit(request, pk):
    """申請を承認または差し戻す。"""

    form = ReviewForm(request.POST)
    if not form.is_valid():
        messages.error(request, "審査内容を確認してください。")
        return correction_review_detail(request, pk, form=form)

    try:
        review_correction(
            manager_id=request.user.pk,
            correction_id=pk,
            action=form.cleaned_data["action"],
            return_reason=form.cleaned_data["return_reason"],
        )
    except (AdminActionError, CorrectionRequest.DoesNotExist) as exc:
        messages.error(request, str(exc))
    except Exception:
        logger.exception("修正申請の審査に失敗: correction_id=%s", pk)
        messages.error(request, "審査を完了できませんでした。管理担当者へ確認してください。")
    else:
        messages.success(request, "修正申請を処理しました。")

    return redirect("management:correction_detail", pk=pk)
