"""管理者画面のビュー（A01 勤怠一覧・A02 申請一覧と詳細・A03 社員管理・A04 月次詳細・A05 操作履歴）。

権限は各ビューの business_admin_required で確認し、更新処理では services.py が
同じトランザクションの中で権限と対象の状態を再確認する（要件定義書 03・11章）。
A06（権限管理）は role_views.py、A07（部署登録）は department_views.py、
CSV 出力は export_batches.py・bulk_exports.py、代理申請は proxy_corrections.py にある。
"""

import logging
import uuid
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Q
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from analysis.aggregate import analyze, summary_lines
from attendance.forms import MonthSelectForm
from attendance.models import MonthlyClosing, WorkSession
from attendance.reporting import build_monthly_report, clock_methods
from attendance.validation import employed_during_month, month_integrity_issues
from auditlog.models import AuditLog
from config.db_errors import (
    SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure, save_failure_message,
)
from corrections.models import CorrectionRequest
from corrections.services import (
    correction_ids_touching_month,
    correction_work_days,
    current_values as correction_current_values,
    pending_corrections_by_employee,
)
from qrclock.services import QrCardError, issue_card

from .access import business_admin_required
from .export_batches import export_confirmation, export_issues, export_roster, frozen_dates
from .forms import (
    EmployeeCreateForm,
    EmployeeEditForm,
    MonthClosingForm,
    ReviewForm,
)
from .initial_passwords import INITIAL_PASSWORD_LIFETIME, set_initial_password
# 旧来の import 経路（management.views._csv_safe）をテストが参照しているため残す。
# 実装は csv_format.csv_safe（08章：CSV の数式化防止）。
from .csv_format import csv_safe as _csv_safe  # noqa: F401
from .navigation import remember_list_query, return_to_list
from .models import Department, EmployeeNumberHistory, EmployeeNumberOperation
from .numbering import issue_employee_number, next_employee_number
from .numbering_ledger import (
    cancel_pending, require_numbering_ready, reserve_pending, sync_after_commit,
)
from .reconciliation import reconciliation_matches, reconciliation_token
from .services import (
    AdminActionError,
    finalize_month,
    reopen_month,
    review_correction,
    validate_target_month,
)


@never_cache
@business_admin_required
def home(request):
    """管理者画面への切替後は勤怠一覧（A01）を開く。"""
    return redirect("management:attendance_list")


logger = logging.getLogger(__name__)
Employee = get_user_model()


def _month_from_url(year, month):
    try:
        return validate_target_month(year, month)
    except AdminActionError as exc:
        raise Http404(str(exc)) from exc


def _requested_month(request):
    """管理者画面の年月をフォームで検証。"""

    if "month" in request.GET:
        form = MonthSelectForm(request.GET)

        if form.is_valid():
            return form, form.cleaned_data["month"]

        return form, None

    month = timezone.localdate().replace(day=1)

    form = MonthSelectForm(initial={"month": month.strftime("%Y-%m")})

    return form, month


def _audit_employee_change(
    *,
    actor,
    employee,
    action,
    before,
    after,
    reason="管理者による社員情報の登録・変更",
):
    AuditLog.objects.create(
        actor=actor,
        target_employee=employee,
        action=action,
        target_model="Employee",
        target_id=str(employee.pk),
        before_data=before,
        after_data=after,
        reason=reason,
        details={},
    )


def _employee_snapshot(employee):
    """パスワードを含まない監査用の社員情報。"""

    names = [
        "employee_number",
        "first_name",
        "last_name",
        "department",
        "is_active",
        "is_business_admin",
    ]

    data = {}

    for name in names:
        if hasattr(employee, name):
            value = getattr(employee, name)

            if name == "department" and value is not None:
                value = str(value)

            data[name] = value

    return data


class StaleEmployeeEdit(Exception):
    pass


def _employee_edit_state(employee):
    return signing.dumps(
        {"employee_id": employee.pk, "snapshot": _employee_snapshot(employee)},
        salt="attendance-employee-edit-v1",
    )


def _check_employee_edit_state(employee, token):
    try:
        expected = signing.loads(
            token, salt="attendance-employee-edit-v1", max_age=3600
        )
    except signing.BadSignature as exc:
        raise StaleEmployeeEdit("編集画面の有効期限が切れました。最新の社員情報を開き直してください。") from exc
    if expected != {"employee_id": employee.pk, "snapshot": _employee_snapshot(employee)}:
        raise StaleEmployeeEdit("社員情報が別の操作で変更されました。最新の情報を開き直してください。")


# ==========================================
# A01：管理者勤怠一覧
# ==========================================


@never_cache
@business_admin_required
def attendance_list(request):
    """対象社員と対象月の勤怠を検索する。"""

    form, target_month = _requested_month(request)

    if target_month is None:
        return render(
            request,
            "management/attendance_list.html",
            {
                "form": form,
                "entries": [],
                "page_obj": None,
            },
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


# ==========================================
# A02：管理者修正申請一覧
# ==========================================


@never_cache
@business_admin_required
def correction_queue(request):
    """修正申請を状態別に一覧表示する。"""
    remember_list_query(request, "a02", ("status", "kind", "q", "employee", "month"))

    status_filter = request.GET.get("status", "pending")

    allowed = {
        "all",
        "pending",
        "approved",
        "returned",
        "withdrawn",
    }

    if status_filter not in allowed:
        status_filter = "pending"

    queryset = CorrectionRequest.objects.select_related(
        "requested_by", "employee", "work_session"
    ).order_by("-created_at", "-pk")

    if status_filter != "all":
        queryset = queryset.filter(status=status_filter)

    kind_filter = request.GET.get("kind", "all")
    if kind_filter == "normal":
        queryset = queryset.filter(is_proxy=False)
    elif kind_filter == "proxy":
        queryset = queryset.filter(is_proxy=True)
    else:
        kind_filter = "all"

    keyword = request.GET.get("q", "").strip()[:100]
    if keyword:
        queryset = queryset.filter(
            Q(employee__employee_number__icontains=keyword)
            | Q(employee__first_name__icontains=keyword)
            | Q(employee__last_name__icontains=keyword)
            | Q(requested_by__employee_number__icontains=keyword)
            | Q(requested_by__first_name__icontains=keyword)
            | Q(requested_by__last_name__icontains=keyword)
        )

    # 07章 F08：A04 から対象社員・月で絞って開く。月をまたぐ移動申請は両月で表示する。
    focus_employee = None
    raw_employee = request.GET.get("employee", "").strip()
    if raw_employee.isascii() and raw_employee.isdecimal() and len(raw_employee) <= 18:
        focus_employee = Employee.objects.filter(pk=int(raw_employee)).first()
        queryset = queryset.filter(employee_id=int(raw_employee))
    else:
        raw_employee = ""

    focus_month = None
    raw_month = request.GET.get("month", "").strip()
    if raw_month:
        month_form = MonthSelectForm({"month": raw_month})
        if month_form.is_valid():
            focus_month = month_form.cleaned_data["month"]
            queryset = queryset.filter(
                pk__in=correction_ids_touching_month(queryset, focus_month)
            )
        else:
            raw_month = ""

    a04_return_url = ""
    if focus_employee is not None and focus_month is not None:
        a04_return_url = reverse("management:employee_month", kwargs={
            "employee_id": focus_employee.pk,
            "year": focus_month.year,
            "month": focus_month.month,
        })
    request.session["a02_a04_return"] = (
        {"url": a04_return_url, "employee_id": focus_employee.pk} if a04_return_url else None
    )

    page_obj = Paginator(queryset, 25).get_page(request.GET.get("page"))
    selected = next((item for item in page_obj if str(item.pk) == request.GET.get("selected")), None)
    if selected is None:
        selected = next(iter(page_obj), None)
    review_context = _correction_review_context(request, selected) if selected else {}

    return TemplateResponse(
        request,
        "management/correction_queue.html",
        {
            "page_obj": page_obj,
            **review_context,
            "status_filter": status_filter,
            "kind_filter": kind_filter,
            "keyword": keyword,
            "focus_employee": focus_employee,
            "focus_month": focus_month,
            "employee_filter": raw_employee,
            "month_filter": raw_month,
            "a04_return_url": a04_return_url,
            "filter_query": urlencode({
                "status": status_filter, "kind": kind_filter, "q": keyword,
                **({"employee": raw_employee} if raw_employee else {}),
                **({"month": raw_month} if raw_month else {}),
            }),
        },
    )


# ==========================================
# A03：修正申請詳細・承認・差戻し
# ==========================================


def _correction_review_context(request, correction, form=None):
    session = (
        correction.work_session
        or WorkSession.objects.filter(
            employee=correction.employee,
            work_date=correction.work_date,
        ).first()
    )

    # 現在の有効値
    current_record = correction_current_values(session)

    # 対象月が確定済みか
    target_month = correction.work_date.replace(day=1)

    month_finalized = MonthlyClosing.objects.filter(
        employee_id=correction.employee_id,
        target_month=target_month,
        status=MonthlyClosing.Status.FINALIZED,
    ).exists()

    # 申請時と勤務データ版が一致するか
    version_matches = (session is None and correction.original_version is None) or (
        session is not None and correction.original_version == session.version
    )

    # 自分自身の申請・勤務は審査不可
    is_self_request = (
        correction.requested_by_id == request.user.pk
        or correction.employee_id == request.user.pk
    )

    # UIで審査ボタンを表示してよいか
    can_review = (
        correction.status == CorrectionRequest.Status.PENDING
        and not is_self_request
        and not month_finalized
        and version_matches
        and (
            not correction.is_proxy
            or (
                not correction.employee.is_active
                and correction.requested_by.is_active
                and correction.requested_by.is_business_admin
            )
        )
    )

    author_valid = (
        correction.requested_by.is_active and correction.requested_by.is_business_admin
    )
    can_proxy_withdraw = (
        correction.is_proxy
        and correction.status == CorrectionRequest.Status.PENDING
        and (correction.requested_by_id == request.user.pk or not author_valid)
        and request.user.pk != correction.employee_id
    )

    # A04 → A02 と絞り込んで開いた場合は、処理後に同じ社員・月の A04 へ戻れるようにする。
    a04_return = request.session.get("a02_a04_return") or {}
    a04_return_url = (
        a04_return.get("url", "")
        if a04_return.get("employee_id") == correction.employee_id
        else ""
    )
    work_days = sorted(correction_work_days(correction.work_date, correction.proposal))

    return {
        "correction": correction,
        "a04_return_url": a04_return_url,
        "correction_work_days": work_days,
        "current_values": current_record,
        "can_review": can_review,
        "month_finalized": month_finalized,
        "version_matches": version_matches,
        "is_self_request": is_self_request,
        "can_proxy_withdraw": can_proxy_withdraw,
        "proxy_author_invalid": not author_valid,
        "form": form if form is not None else ReviewForm(),
    }


@never_cache
@business_admin_required
def correction_review_detail(request, pk, form=None):
    """修正前後を比較して申請を審査する画面。"""

    correction = get_object_or_404(
        CorrectionRequest.objects.select_related(
            "requested_by",
            "employee",
            "work_session",
        ),
        pk=pk,
    )

    return TemplateResponse(
        request, "management/correction_review.html", _correction_review_context(request, correction, form),
    )


@never_cache
@business_admin_required
@require_POST
def correction_review_submit(request, pk):
    """申請を承認または差し戻す。"""

    form = ReviewForm(request.POST)

    if not form.is_valid():
        messages.error(
            request,
            "審査内容を確認してください。",
        )
        return correction_review_detail(request, pk, form=form)

    try:
        review_correction(
            manager_id=request.user.pk,
            correction_id=pk,
            action=form.cleaned_data["action"],
            return_reason=(form.cleaned_data["return_reason"]),
        )

    except (
        AdminActionError,
        CorrectionRequest.DoesNotExist,
    ) as exc:
        messages.error(request, str(exc))

    except Exception:
        logger.exception(
            "修正申請の審査に失敗: correction_id=%s",
            pk,
        )
        messages.error(
            request,
            "審査を完了できませんでした。" "管理担当者へ確認してください。",
        )

    else:
        messages.success(
            request,
            "修正申請を処理しました。",
        )

    return redirect(
        "management:correction_detail",
        pk=pk,
    )


# ==========================================
# A04：社員一覧・登録・編集
# ==========================================


def _employee_post_data(request, *, creating):
    """再送判定に使う入力。CSRF と画面上の候補番号は含めない。"""
    keys = ["first_name", "last_name", "department_choice"]
    if creating:
        keys.append("hire_date")
    else:
        keys.extend(["is_active", "change_reason"])
    return {key: request.POST.get(key, "").strip() for key in keys}


def _employee_operation(request, payload, kind):
    raw = request.POST.get("operation_id", "")
    try:
        operation_id = uuid.UUID(raw) if raw else uuid.uuid4()
    except (TypeError, ValueError, AttributeError):
        raise ValidationError("操作IDが不正です。画面を再表示してください。") from None
    previous = EmployeeNumberOperation.objects.filter(
        actor=request.user, operation_id=operation_id
    ).first()
    if previous:
        if previous.kind != kind or previous.request_data != payload:
            raise ValidationError("同じ操作IDで異なる内容は登録できません。")
    return operation_id, previous


@never_cache
@business_admin_required
@require_GET
def employee_number_candidate(request):
    """部署選択時に非予約の番号候補を返す。"""
    try:
        department = Department.objects.get(pk=request.GET.get("department"), is_active=True)
        employee_id = request.GET.get("employee")
        if employee_id:
            employee = Employee.objects.get(pk=employee_id, is_staff=False, is_superuser=False)
            if employee.department == department.name:
                return JsonResponse({"number": employee.employee_number})
        number = next_employee_number(department)
    except (Department.DoesNotExist, Employee.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"error": "有効な部署を選択してください。"}, status=400)
    except ValidationError as exc:
        return JsonResponse({"error": exc.messages[0]}, status=400)
    return JsonResponse({"number": number})


@never_cache
@business_admin_required
def employee_list(request):
    """社員アカウントを検索する。

    検索・絞り込み・1ページ25人の表示はテンプレートタグ a03_directory が行う。
    """
    remember_list_query(request, "a03", ("q", "department", "status", "role", "qr"))

    return render(request, "management/employee_list.html")


def _issue_first_card(employee, actor):
    """登録した社員の社員証を発行する。失敗しても社員登録は成功のままにし、画面から発行できる。"""
    try:
        card, _ = issue_card(employee_id=employee.pk, actor=actor, reason="新規登録に伴う発行")
    except QrCardError:
        return None
    except SAVE_FAILURE_ERRORS:
        log_save_failure("qr_card", actor_id=actor.pk, employee_id=employee.pk)
        return None
    return card


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def employee_create(request):
    """F07：初期パスワードを安全に自動生成して社員を登録する。"""

    if request.method == "POST":
        form = EmployeeCreateForm(request.POST)
        payload = _employee_post_data(request, creating=True)
        try:
            operation_id, previous = _employee_operation(request, payload, "create")
        except ValidationError as exc:
            form.add_error(None, exc)
            return render(request, "management/employee_form.html", {
                "form": form, "creating": True,
                "operation_id": request.POST.get("operation_id", ""),
            }, status=409)
        if previous:
            messages.info(request, "この社員登録は既に処理されています。初期パスワードは再表示できません。")
            return return_to_list(request, "a03", "management:employees")
        if request.POST.get("back") == "1":
            return render(request, "management/employee_form.html", {
                "form": form, "creating": True, "operation_id": str(operation_id),
            })
        if request.POST.get("preview") == "1" and form.is_valid():
            try:
                candidate = next_employee_number(form.cleaned_data["department_choice"])
            except ValidationError as exc:
                form.add_error("department_choice", exc)
            else:
                return render(request, "management/employee_confirm.html", {
                    "employee_data": form.cleaned_data,
                    "operation_id": str(operation_id),
                    "candidate": candidate,
                })
        if form.is_valid():
            password = None
            employee = None
            try:
                with transaction.atomic():
                    actor = Employee.objects.select_for_update().get(pk=request.user.pk)
                    if not actor.is_active or not actor.is_business_admin:
                        raise PermissionDenied("社員登録の権限がありません。")
                    selected = Department.objects.select_for_update().get(
                        pk=form.cleaned_data["department_choice"].pk
                    )
                    number = next_employee_number(selected)
                    reserve_pending(
                        kind="employee_create", value=number,
                        actor_id=actor.pk, operation_id=operation_id,
                    )
                    employee = form.save(commit=False)
                    employee.employee_number = number
                    # 所属・入社日は save() で雇用情報（EmploymentInfo）として保存される。
                    employee.department = selected.name
                    employee.hire_date = form.cleaned_data["hire_date"]
                    password = set_initial_password(employee)
                    employee.is_active = True
                    employee.is_business_admin = False
                    employee.is_staff = False
                    employee.is_superuser = False
                    employee.save()
                    issue_employee_number(department=selected, employee=employee)
                    EmployeeNumberOperation.objects.create(
                        actor=actor, employee=employee,
                        operation_id=operation_id, kind="create",
                        request_data=payload, issued_number=number,
                    )

                    _audit_employee_change(
                        actor=request.user,
                        employee=employee,
                        action=AuditLog.Action.EMPLOYEE_CREATE,
                        before={},
                        after=_employee_snapshot(employee),
                    )
                    sync_after_commit()
            except Department.DoesNotExist:
                cancel_pending(kind="employee_create", operation_id=operation_id)
                form.add_error("department_choice", "有効な部署を選択してください。")
            except ValidationError as exc:
                cancel_pending(kind="employee_create", operation_id=operation_id)
                form.add_error("department_choice", exc)
            except (IntegrityError, OperationalError):
                # 同時登録の競合のほか、DB の更新漏れ（migrate 未実行）でもここに来るため、
                # 原因をログに残し、マイグレーション未適用ならその旨を表示する。
                log_save_failure("employee_create", actor_id=request.user.pk)
                cancel_pending(kind="employee_create", operation_id=operation_id)
                replay = EmployeeNumberOperation.objects.filter(
                    actor=request.user, operation_id=operation_id,
                    kind="create",
                ).first()
                if replay and replay.request_data == payload:
                    messages.info(request, "この社員登録は既に処理されています。初期パスワードは再表示できません。")
                    return return_to_list(request, "a03", "management:employees")
                form.add_error(None, save_failure_message(
                    "登録が競合しました。内容を確認して再試行してください。"
                ))
            else:
                # 成功したPOST応答で1回だけ表示。session/DB/URLへ平文を保存しない。
                response = render(
                    request,
                    "management/employee_created.html",
                    {
                        "employee": employee,
                        "initial_password": password,
                        "expires_at": employee.initial_password_expires_at,
                        "operation_label": "新規社員登録",
                        "qr_card": _issue_first_card(employee, request.user),
                        "candidate_changed": bool(
                            request.POST.get("displayed_candidate")
                            and request.POST["displayed_candidate"] != number
                        ),
                    },
                )
                response["Referrer-Policy"] = "no-referrer"
                response["X-Robots-Tag"] = "noindex, nofollow"
                return response
    else:
        form = EmployeeCreateForm()
        operation_id = uuid.uuid4()

    return render(
        request,
        "management/employee_form.html",
        {
            "form": form,
            "creating": True,
            "operation_id": str(operation_id),
        },
    )


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def employee_edit(request, employee_id):
    """社員の基本情報を変更する。"""

    employees = Employee.objects.filter(is_staff=False, is_superuser=False)
    employee = get_object_or_404(employees, pk=employee_id)

    if request.method == "POST":
        form = EmployeeEditForm(
            request.POST,
            instance=employee,
        )
        edit_state = request.POST.get("edit_state", "")
        payload = _employee_post_data(request, creating=False)
        try:
            operation_id, previous = _employee_operation(request, payload, "edit")
        except ValidationError as exc:
            form.add_error(None, exc)
            return render(request, "management/employee_form.html", {
                "form": form, "creating": False, "employee": employee,
                "operation_id": request.POST.get("operation_id", ""),
                "edit_state": edit_state,
            }, status=409)
        if previous:
            if previous.employee_id != employee_id:
                return HttpResponseBadRequest("同じ操作IDで異なる社員を更新できません。")
            messages.info(request, "この社員情報の変更は既に処理されています。")
            return return_to_list(request, "a03", "management:employees")

        if form.is_valid():
            wants_active = form.cleaned_data["is_active"]

            if employee.pk == request.user.pk and not wants_active:
                form.add_error(
                    "is_active",
                    "自分自身を利用停止にはできません。",
                )

            else:
                try:
                    with transaction.atomic():
                        active_admin_ids = list(
                            Employee.objects.select_for_update()
                            .filter(
                                is_active=True,
                                is_business_admin=True,
                                # 技術管理用アカウントは人数に含めない（03章）。
                                is_staff=False,
                                is_superuser=False,
                            )
                            .order_by("pk")
                            .values_list("pk", flat=True)
                        )
                        actor = Employee.objects.select_for_update().get(
                            pk=request.user.pk
                        )
                        if not actor.is_active or not actor.is_business_admin:
                            raise PermissionDenied(
                                "この管理機能を利用する権限がありません。"
                            )
                        require_numbering_ready()
                        employee = get_object_or_404(employees.select_for_update(), pk=employee_id)

                        before = _employee_snapshot(employee)
                        _check_employee_edit_state(employee, edit_state)

                        if not wants_active and employee.pk == request.user.pk:
                            form.add_error(
                                "is_active", "自分自身を利用停止にはできません。"
                            )
                        elif not wants_active and employee.is_business_admin:
                            if (
                                employee.pk in active_admin_ids
                                and len(active_admin_ids) <= 2
                            ):
                                form.add_error(
                                    "is_active", "有効な管理者は2人以上必要です。"
                                )
                        elif (
                            wants_active
                            and not employee.is_active
                            and CorrectionRequest.objects.filter(
                                employee=employee,
                                is_proxy=True,
                                status=CorrectionRequest.Status.PENDING,
                            ).exists()
                        ):
                            form.add_error(
                                "is_active",
                                "審査中の代理申請を処理または取下げてください。",
                            )

                        if not form.errors:
                            selected_department = Department.objects.select_for_update().get(
                                pk=form.cleaned_data["department_choice"].pk
                            )
                            department_changed = selected_department.name != employee.department
                            if department_changed:
                                new_number = next_employee_number(selected_department)
                            else:
                                new_number = employee.employee_number
                            reserve_pending(
                                kind="employee_edit", value=new_number,
                                actor_id=actor.pk, operation_id=operation_id,
                            )
                            if department_changed:
                                old_department = Department.objects.filter(name=employee.department).first()
                                prior_number, _ = EmployeeNumberHistory.objects.get_or_create(
                                    employee_number=employee.employee_number,
                                    defaults={"department": old_department, "employee": employee},
                                )
                                if prior_number.employee_id != employee.pk:
                                    raise ValidationError("旧社員番号の履歴に不整合があります。管理担当者へ確認してください。")
                            for field_name in (
                                "first_name",
                                "last_name",
                                "is_active",
                            ):
                                setattr(
                                    employee,
                                    field_name,
                                    form.cleaned_data[field_name],
                                )

                            # 部署名は save() で雇用情報（EmploymentInfo）に保存される。
                            employee.department = selected_department.name
                            employee.employee_number = new_number
                            employee.save()
                            if department_changed:
                                issue_employee_number(department=selected_department, employee=employee)
                            EmployeeNumberOperation.objects.create(
                                actor=actor, employee=employee,
                                operation_id=operation_id, kind="edit",
                                request_data=payload, issued_number=new_number,
                            )
                            _audit_employee_change(
                                actor=actor, employee=employee,
                                action=AuditLog.Action.EMPLOYEE_UPDATE,
                                before=before, after=_employee_snapshot(employee),
                                reason=form.cleaned_data.get("change_reason", "").strip(),
                            )
                            sync_after_commit()

                except StaleEmployeeEdit as exc:
                    cancel_pending(kind="employee_edit", operation_id=operation_id)
                    form.add_error(None, str(exc))
                except Department.DoesNotExist:
                    cancel_pending(kind="employee_edit", operation_id=operation_id)
                    form.add_error("department_choice", "有効な部署を選択してください。")
                except ValidationError as exc:
                    cancel_pending(kind="employee_edit", operation_id=operation_id)
                    form.add_error(None, exc)
                except (IntegrityError, OperationalError):
                    log_save_failure("employee_edit", actor_id=request.user.pk, employee_id=employee_id)
                    cancel_pending(kind="employee_edit", operation_id=operation_id)
                    replay = EmployeeNumberOperation.objects.filter(
                        actor=request.user, operation_id=operation_id,
                        kind="edit",
                        employee_id=employee_id,
                    ).first()
                    if replay and replay.request_data == payload:
                        messages.info(request, "この社員情報の変更は既に処理されています。")
                        return return_to_list(request, "a03", "management:employees")
                    form.add_error(None, save_failure_message(
                        "更新が競合しました。内容を確認して再試行してください。"
                    ))

                if form.errors:
                    # ロールバック後も Python 上の値（未確定の新番号など）は残るため、
                    # 画面には DB の確定値を表示する。
                    employee = get_object_or_404(Employee, pk=employee_id)

                if not form.errors:
                    if (request.POST.get("displayed_candidate")
                            and request.POST["displayed_candidate"] != employee.employee_number):
                        messages.info(request, "候補番号が変わったため、保存時の最新番号を発行しました。")
                    messages.success(request, "社員情報を更新しました")

                    return return_to_list(request, "a03", "management:employees")

    else:
        form = EmployeeEditForm(instance=employee)
        operation_id = uuid.uuid4()
        edit_state = _employee_edit_state(employee)

    return render(
        request,
        "management/employee_form.html",
        {
            "form": form,
            "creating": False,
            "employee": employee,
            "operation_id": str(operation_id),
            "edit_state": edit_state,
            "incomplete_count": employee.work_sessions.filter(
                status__in=["working", "on_break"],
            ).count(),
            "pending_count": CorrectionRequest.objects.filter(
                employee=employee,
                status=CorrectionRequest.Status.PENDING,
            ).count(),
        },
    )


@never_cache
@business_admin_required
@require_GET
def employee_status(request, employee_id):
    """利用停止・再有効化の確認画面（画面 19）。

    保存は社員情報の更新処理（employee_edit）で行い、本人の停止禁止・有効な管理者2人以上などの
    検証もそちらで同じトランザクション内に行う。
    """

    employee = get_object_or_404(Employee, pk=employee_id, is_staff=False, is_superuser=False)
    current_department = Department.objects.filter(name=employee.department).first()

    return render(
        request,
        "management/employee_status.html",
        {
            "employee": employee,
            "operation_id": str(uuid.uuid4()),
            "edit_state": _employee_edit_state(employee),
            "department_id": current_department.pk if current_department else "",
            "is_self": employee.pk == request.user.pk,
            "incomplete_count": employee.work_sessions.filter(
                status__in=["working", "on_break"],
            ).count(),
            "pending_count": CorrectionRequest.objects.filter(
                employee=employee,
                status=CorrectionRequest.Status.PENDING,
            ).count(),
        },
    )


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def employee_reset_password(request, employee_id):
    """管理者による本人確認済み社員の初期パスワード再発行。"""

    employee = get_object_or_404(Employee, pk=employee_id)

    # 権限者や技術管理者の再発行は、より厳格な別の運用で行う。
    if (
        employee.pk == request.user.pk
        or not employee.is_active
        or employee.is_staff
        or employee.is_superuser
        or employee.is_business_admin
    ):
        return HttpResponseBadRequest("このアカウントは管理画面から再発行できません。")

    if request.method == "GET":
        issued_version = (
            employee.initial_password_issued_at.isoformat()
            if employee.initial_password_issued_at is not None
            else None
        )
        # 署名付き・短時間有効の確認チケット。平文パスワードは含めない。
        ticket = signing.dumps(
            {
                "employee_id": employee.pk,
                "manager_id": request.user.pk,
                "issued_version": issued_version,
            },
            salt="attendance-initial-password-reset-v1",
        )
        return render(
            request,
            "management/employee_reset_confirm.html",
            {"employee": employee, "ticket": ticket},
        )

    if request.POST.get("confirm") != "yes":
        return HttpResponseBadRequest("本人確認と再発行の確認が必要です。")

    try:
        payload = signing.loads(
            request.POST.get("ticket", ""),
            salt="attendance-initial-password-reset-v1",
            max_age=600,
        )
    except signing.BadSignature:
        return HttpResponseBadRequest(
            "確認操作の有効期限が切れています。画面を開き直してください。"
        )

    if not isinstance(payload, dict) or (
        payload.get("employee_id") != employee.pk
        or payload.get("manager_id") != request.user.pk
    ):
        return HttpResponseBadRequest("確認情報が一致しません。")

    try:
        locked_employee, new_password = _reissue_initial_password(request, employee, payload)
    except SAVE_FAILURE_ERRORS:
        # 再発行が確定したか分からないため平文は表示しない（15章：成否を確認して再発行）。
        log_save_failure("employee_reset_password", employee_id=employee.pk)
        messages.error(request, UNCONFIRMED_SAVE_MESSAGE)
        return redirect("management:employee_edit", employee_id=employee.pk)
    if locked_employee is None:
        return HttpResponseBadRequest(
            "この確認操作は使用済みです。画面を開き直してください。"
        )

    # set_password により以前のログインセッションは次回照合時に失効する。
    response = render(
        request,
        "management/employee_created.html",
        {
            "employee": locked_employee,
            "initial_password": new_password,
            "expires_at": locked_employee.initial_password_expires_at,
            "operation_label": "初期パスワード再発行",
        },
    )
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _reissue_initial_password(request, employee, payload):
    """再発行を1トランザクションで行う。確認チケットが使用済みなら (None, None)。"""

    with transaction.atomic():
        # SQLite の書き込み直列化により、同一チケットの重複再発行を防ぐ。
        locked_employee = Employee.objects.select_for_update().get(pk=employee.pk)
        current_version = (
            locked_employee.initial_password_issued_at.isoformat()
            if locked_employee.initial_password_issued_at is not None
            else None
        )
        if payload.get("issued_version") != current_version:
            return None, None

        previous_issued_at = locked_employee.initial_password_issued_at
        new_password = set_initial_password(locked_employee)
        # 発行日時を常に新しくし、チケット再利用を無効化する。
        if (
            previous_issued_at is not None
            and locked_employee.initial_password_issued_at <= previous_issued_at
        ):
            locked_employee.initial_password_issued_at = previous_issued_at + timedelta(
                microseconds=1
            )
            locked_employee.initial_password_expires_at = (
                locked_employee.initial_password_issued_at + INITIAL_PASSWORD_LIFETIME
            )

        locked_employee.save(
            update_fields=[
                "password",
                "must_change_password",
                "initial_password_issued_at",
                "initial_password_expires_at",
            ]
        )

        # 監査情報に新しい平文やパスワードハッシュは記録しない。
        AuditLog.objects.create(
            actor=request.user,
            target_employee=locked_employee,
            action=AuditLog.Action.EMPLOYEE_UPDATE,
            target_model="Employee",
            target_id=str(locked_employee.pk),
            before_data={"credential_reset": False},
            after_data={"credential_reset": True},
            reason="本人確認後の初期パスワード再発行",
            details={},
        )

    return locked_employee, new_password


def _adjacent_month_date(month, offset):
    """前月・翌月の1日を返す（範囲外は None）。"""

    index = month.year * 12 + month.month - 1 + offset
    year, zero_month = divmod(index, 12)
    if not 1 <= year <= 9999:
        return None
    return date(year, zero_month + 1, 1)


# 社員の月次勤怠詳細
@never_cache
@business_admin_required
def employee_month(request, employee_id, year, month):
    """指定社員の月次勤怠を確認する"""

    employee = get_object_or_404(
        Employee,
        pk=employee_id,
    )

    target_month = _month_from_url(year, month)

    selector_form = MonthSelectForm(request.GET if "month" in request.GET else None,
                                    initial={"month": target_month.strftime("%Y-%m")})
    if "employee" in request.GET and selector_form.is_valid():
        selected_id = request.GET.get("employee", "")
        if not selected_id.isascii() or not selected_id.isdecimal() or len(selected_id) > 18:
            raise Http404("対象社員を確認してください。")
        selected_employee = get_object_or_404(Employee, pk=selected_id)
        selected_month = selector_form.cleaned_data["month"]
        return redirect("management:employee_month", employee_id=selected_employee.pk,
                        year=selected_month.year, month=selected_month.month)

    back_query = request.GET.get("back", "")
    if back_query and len(back_query) <= 512:
        parameters = parse_qsl(back_query, keep_blank_values=True)
        # A04 から社員を絞って開いた A01（employee 付き）は、元の一覧条件を上書きしない。
        if all(key in {"month", "page", "q", "department", "status", "active"}
               for key, _ in parameters):
            request.session["a01_back_query"] = urlencode(parameters)
    back_query = request.session.get("a01_back_query", "")

    reconciliation_state = reconciliation_token(employee, target_month)

    report = build_monthly_report(
        employee,
        target_month,
    )
    closing = MonthlyClosing.objects.filter(
        employee=employee, target_month=target_month
    ).first()
    frozen_info = (
        closing.snapshot
        if closing and closing.status == MonthlyClosing.Status.FINALIZED
        else {}
    )

    # 対象月が終了済みか
    month_is_past = target_month < timezone.localdate().replace(day=1)

    # 07章 F08：対象月の勤務日が関係する審査中申請（月をまたぐ移動申請は両月に数える）
    pending_ids = pending_corrections_by_employee([employee.pk], target_month).get(employee.pk, [])
    pending_corrections = list(
        CorrectionRequest.objects.filter(pk__in=pending_ids)
        .select_related("requested_by")
        .order_by("work_date", "pk")
    )
    for item in pending_corrections:
        item.related_days = sorted(correction_work_days(item.work_date, item.proposal))
        item.crosses_month = any(
            (day.year, day.month) != (target_month.year, target_month.month)
            for day in item.related_days
        )
    pending_count = len(pending_corrections)

    no_record_count = sum(row.record_key == "no_record" for row in report.rows)
    dates = frozen_dates(frozen_info) if frozen_info else None
    integrity_issues = month_integrity_issues(employee, target_month, dates=dates)
    employed = employed_during_month(employee, target_month)
    reconciled = reconciliation_matches(employee, target_month, reconciliation_state)

    # 確定できない理由を文字で示す（最終判定は finalize_month() が行う）
    month_query = target_month.strftime("%Y-%m")
    finalize_blockers = []
    if not report.is_finalized:
        if employee.pk == request.user.pk:
            finalize_blockers.append({"text": "自分自身の月次勤怠は別の管理者が確定します。"})
        if not month_is_past:
            opens_on = _adjacent_month_date(target_month, 1)
            finalize_blockers.append({
                "text": (
                    f"対象月が終了していません（{opens_on.year}年{opens_on.month}月1日 00:00 以降に確定できます）。"
                    if opens_on else "対象月が終了していません。"
                ),
            })
        if not employed:
            finalize_blockers.append({"text": "対象月に在籍日がありません。"})
        if report.incomplete_count:
            finalize_blockers.append({
                "text": f"未完了の勤務が{report.incomplete_count}件あります。",
                "url": reverse("management:attendance_list") + "?" + urlencode({
                    "month": month_query, "employee": employee.pk,
                }),
                "link_label": "勤怠一覧で未完了を確認",
            })
        if pending_count:
            finalize_blockers.append({
                "text": f"審査中の修正申請が{pending_count}件あります。",
                "url": reverse("management:corrections") + "?" + urlencode({
                    "status": "pending", "employee": employee.pk, "month": month_query,
                }),
                "link_label": "申請一覧で審査中を確認",
            })
        if integrity_issues:
            finalize_blockers.append({"text": f"勤務の不整合が{len(integrity_issues)}件あります（下記参照）。"})

    # UI上で確定可能か判定
    can_finalize = not report.is_finalized and not finalize_blockers and reconciled
    csv_confirmation = ""
    csv_issue = ""
    if report.is_finalized:
        closings = {employee.pk: closing} if frozen_info else {}
        csv_issue = export_issues([employee], closings, target_month).get(employee.pk, "")
        if csv_issue == "" and reconciliation_matches(employee, target_month, reconciliation_state):
            csv_confirmation = export_confirmation(
                request.user.pk, target_month, export_roster([employee], closings),
            )
        elif not csv_issue:
            csv_issue = "表示中に確定版が変わりました。画面を開き直して対象を確認してください。"

    month_end = report.rows[-1].day
    methods = clock_methods(employee, target_month, month_end)
    for row in report.rows:
        row.clock_method = methods.get(row.day, "—")
    analysis = None
    analysis_end = min(month_end, timezone.localdate())
    if target_month <= analysis_end and not (employee.is_staff or employee.is_superuser):
        analysis = analyze(employee, target_month, analysis_end)

    # 04章：日別一覧は1日から月末まで日付の昇順で1ページに表示する（週で分けない）
    previous_month = _adjacent_month_date(target_month, -1)
    next_month = _adjacent_month_date(target_month, 1)
    current_month = timezone.localdate().replace(day=1)
    if next_month is not None and next_month > current_month:
        next_month = None

    return TemplateResponse(
        request,
        "management/employee_month.html",
        {
            "employee": employee,
            "display_employee_number": frozen_info.get(
                "employee_number", employee.employee_number
            ),
            "display_employee_name": frozen_info.get("name", employee.display_name),
            "display_employee_department": frozen_info.get("department", employee.department),
            "csv_confirmation": csv_confirmation,
            "csv_issue": csv_issue,
            "selector_form": selector_form,
            # 社員選択欄に部署名を表示するため、在籍情報もまとめて読み込む（社員ごとの SQL を避ける）。
            "month_employees": Employee.objects.select_related("employment_info").order_by("employee_number"),
            "completed_day_count": sum(row.work_seconds is not None for row in report.rows),
            "report": report,
            "rows": report.rows,
            "analysis": analysis,
            "summary_lines": summary_lines(analysis) if analysis else [],
            "previous_month": previous_month,
            "next_month": next_month,
            "no_record_count": no_record_count,
            "integrity_issues": integrity_issues,
            "pending_count": pending_count,
            "pending_corrections": pending_corrections,
            "finalize_blockers": finalize_blockers,
            "closing_form": MonthClosingForm(initial={
                "reconciliation_token": reconciliation_state
            }),
            "back_query": back_query,
            "month_is_past": month_is_past,
            "can_finalize": can_finalize,
        },
    )


# 月次確定・確定解除
@never_cache
@business_admin_required
@require_POST
def month_finalize(request, employee_id, year, month):
    """社員の月次勤怠を確定する"""

    target_month = _month_from_url(year, month)

    form = MonthClosingForm(request.POST)

    if not form.is_valid():
        messages.error(
            request,
            "別管理資料との照合を確認してください",
        )

    else:
        try:
            if not form.cleaned_data["reconciliation_token"]:
                raise AdminActionError("最新の月次画面で照合を確認してください。")
            finalize_month(
                manager_id=request.user.pk,
                employee_id=employee_id,
                target_month=target_month,
                checked_no_record=(form.cleaned_data["checked_no_record"]),
                expected_reconciliation=form.cleaned_data["reconciliation_token"],
            )

        except (AdminActionError, Employee.DoesNotExist) as exc:
            messages.error(request, str(exc))

        except SAVE_FAILURE_ERRORS:
            log_save_failure("month_finalize", employee_id=employee_id, month=target_month)
            messages.error(request, UNCONFIRMED_SAVE_MESSAGE)

        else:
            messages.success(
                request,
                "月次勤怠を確定しました",
            )

    return redirect(
        "management:employee_month",
        employee_id=employee_id,
        year=year,
        month=month,
    )


@never_cache
@business_admin_required
@require_POST
def month_reopen(request, employee_id, year, month):
    """確定済みの月次勤怠を解除する"""

    target_month = _month_from_url(year, month)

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
        messages.success(
            request,
            "月次勤怠の確定を解除しました",
        )

    return redirect(
        "management:employee_month",
        employee_id=employee_id,
        year=year,
        month=month,
    )


# 監査履歴一覧
@never_cache
@business_admin_required
def audit_history(request):
    """操作履歴を新しい順に表示する"""
    remember_list_query(request, "a05", ("from_date", "to_date", "action", "q"))
    queryset = AuditLog.objects.all().order_by("-pk")

    action = request.GET.get("action", "").strip()

    if action:
        valid_actions = {value for value, _ in AuditLog.Action.choices}

        if action in valid_actions:
            queryset = queryset.filter(action=action)
        else:
            action = ""

    page_obj = Paginator(queryset, 30).get_page(request.GET.get("page"))

    return render(
        request,
        "management/audit_history.html",
        {
            "page_obj": page_obj,
            "selected_action": action,
            "actions": AuditLog.Action.choices,
        },
    )


@never_cache
@business_admin_required
def audit_detail(request, pk):
    """操作履歴の詳細を閲覧する"""

    item = get_object_or_404(
        AuditLog,
        pk=pk,
    )

    return render(
        request,
        "management/audit_detail.html",
        {"item": item},
    )
