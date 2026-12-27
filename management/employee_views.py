"""A03：社員の一覧・登録・編集・利用停止・初期パスワードの再発行。

登録と編集は、同じ操作が2回送信されても1回だけ処理する。画面を開くたびに操作ID
（operation_id）を発行し、保存と一緒に EmployeeNumberOperation へ記録して見分ける。
"""

import uuid
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from auditlog.models import AuditLog
from config.db_errors import (
    SAVE_FAILURE_ERRORS,
    UNCONFIRMED_SAVE_MESSAGE,
    log_save_failure,
    save_failure_message,
)
from corrections.models import CorrectionRequest

from .access import business_admin_required
from .forms import EmployeeCreateForm, EmployeeEditForm
from .initial_passwords import INITIAL_PASSWORD_LIFETIME, set_initial_password
from .models import Department, EmployeeNumberHistory, EmployeeNumberOperation
from .navigation import remember_list_query, return_to_list
from .numbering import issue_employee_number, next_employee_number
from .numbering_ledger import (
    cancel_pending,
    require_numbering_ready,
    reserve_pending,
    sync_after_commit,
)
from .view_helpers import selectable_employees

Employee = get_user_model()

EDIT_STATE_SALT = "attendance-employee-edit-v1"
EDIT_STATE_MAX_AGE = 60 * 60
RESET_TICKET_SALT = "attendance-initial-password-reset-v1"
RESET_TICKET_MAX_AGE = 10 * 60


# ==========================================
# 共通処理
# ==========================================


def _employee_snapshot(employee):
    """操作履歴に残す社員情報（パスワードは含めない）。"""

    return {
        "employee_number": employee.employee_number,
        "first_name": employee.first_name,
        "last_name": employee.last_name,
        "department": str(employee.department),
        "is_active": employee.is_active,
        "is_business_admin": employee.is_business_admin,
    }


def _audit_employee_change(
    *, actor, employee, action, before, after, reason="管理者による社員情報の登録・変更"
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


def _find_processed(request, operation_id, kind, payload, **conditions):
    """保存に失敗したように見えても、同じ内容が既に保存されていれば True。"""

    previous = EmployeeNumberOperation.objects.filter(
        actor=request.user, operation_id=operation_id, kind=kind, **conditions
    ).first()
    return previous is not None and previous.request_data == payload


def _open_work_counts(employee):
    """社員の編集・停止画面で知らせる、未完了の勤務と審査中の申請の件数。"""

    return {
        "incomplete_count": employee.work_sessions.filter(
            status__in=["working", "on_break"]
        ).count(),
        "pending_count": CorrectionRequest.objects.filter(
            employee=employee, status=CorrectionRequest.Status.PENDING
        ).count(),
    }


def _render_initial_password(request, employee, password, **extra):
    """初期パスワードを1回だけ表示する。平文は session・DB・URL のどこにも保存しない。"""

    response = render(
        request,
        "management/employee_created.html",
        {
            "employee": employee,
            "initial_password": password,
            "expires_at": employee.initial_password_expires_at,
            **extra,
        },
    )
    response["Referrer-Policy"] = "same-origin"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


# ==========================================
# 一覧・社員番号の候補
# ==========================================


@never_cache
@business_admin_required
def employee_list(request):
    """社員アカウントを検索する。

    検索・絞り込み・1ページ25人の表示はテンプレートタグ a03_directory が行う。
    """
    remember_list_query(request, "a03", ("q", "department", "status", "role"))

    return render(request, "management/employee_list.html")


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


# ==========================================
# 登録
# ==========================================


def _render_create_form(request, form, operation_id, status=200):
    return render(
        request,
        "management/employee_form.html",
        {"form": form, "creating": True, "operation_id": str(operation_id)},
        status=status,
    )


def _save_new_employee(request, form, operation_id, payload):
    """社員を1トランザクションで登録し、（社員, 初期パスワード）を返す。"""

    with transaction.atomic():
        actor = Employee.objects.select_for_update().get(pk=request.user.pk)
        if not actor.is_active or not actor.is_business_admin:
            raise PermissionDenied("社員登録の権限がありません。")

        department = Department.objects.select_for_update().get(
            pk=form.cleaned_data["department_choice"].pk
        )
        # 画面に表示した番号は候補なので、保存するときに改めて決める。
        number = next_employee_number(department)
        reserve_pending(
            kind="employee_create", value=number, actor_id=actor.pk, operation_id=operation_id
        )

        employee = form.save(commit=False)
        employee.employee_number = number
        # 所属・入社日は save() で雇用情報（EmploymentInfo）として保存される。
        employee.department = department.name
        employee.hire_date = form.cleaned_data["hire_date"]
        employee.is_active = True
        employee.is_business_admin = False
        employee.is_staff = False
        employee.is_superuser = False
        password = set_initial_password(employee)
        employee.save()

        issue_employee_number(department=department, employee=employee)
        EmployeeNumberOperation.objects.create(
            actor=actor,
            employee=employee,
            operation_id=operation_id,
            kind="create",
            request_data=payload,
            issued_number=number,
        )
        _audit_employee_change(
            actor=request.user,
            employee=employee,
            action=AuditLog.Action.EMPLOYEE_CREATE,
            before={},
            after=_employee_snapshot(employee),
        )
        sync_after_commit()

    return employee, password


def _already_created(request):
    messages.info(request, "この社員登録は既に処理されています。初期パスワードは再表示できません。")
    return return_to_list(request, "a03", "management:employees")


def _submit_new_employee(request, form, operation_id, payload):
    """登録を実行し、結果の画面を返す。"""

    try:
        employee, password = _save_new_employee(request, form, operation_id, payload)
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
        if _find_processed(request, operation_id, "create", payload):
            return _already_created(request)
        form.add_error(
            None, save_failure_message("登録が競合しました。内容を確認して再試行してください。")
        )
    else:
        displayed = request.POST.get("displayed_candidate")
        return _render_initial_password(
            request,
            employee,
            password,
            operation_label="新規社員登録",
            candidate_changed=bool(displayed and displayed != employee.employee_number),
        )

    return _render_create_form(request, form, operation_id)


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def employee_create(request):
    """F07：入力 → 確認 → 登録の順に進み、初期パスワードを自動生成して社員を登録する。"""

    if request.method == "GET":
        return _render_create_form(request, EmployeeCreateForm(), uuid.uuid4())

    form = EmployeeCreateForm(request.POST)
    payload = _employee_post_data(request, creating=True)

    try:
        operation_id, previous = _employee_operation(request, payload, "create")
    except ValidationError as exc:
        form.add_error(None, exc)
        return _render_create_form(request, form, request.POST.get("operation_id", ""), status=409)
    if previous:
        return _already_created(request)

    # 確認画面の「戻る」と、入力に誤りがある場合は、入力画面を表示する。
    if request.POST.get("back") == "1" or not form.is_valid():
        return _render_create_form(request, form, operation_id)

    if request.POST.get("preview") != "1":
        return _submit_new_employee(request, form, operation_id, payload)

    try:
        candidate = next_employee_number(form.cleaned_data["department_choice"])
    except ValidationError as exc:
        form.add_error("department_choice", exc)
        return _render_create_form(request, form, operation_id)

    return render(
        request,
        "management/employee_confirm.html",
        {
            "employee_data": form.cleaned_data,
            "operation_id": str(operation_id),
            "candidate": candidate,
        },
    )


# ==========================================
# 編集・利用停止
# ==========================================


class StaleEmployeeEdit(Exception):
    """編集画面を開いた後に、社員情報が変わっていた場合。"""


def _employee_edit_state(employee):
    """画面を開いた時点の社員情報を、書き換えられないように署名した文字列。"""

    return signing.dumps(
        {"employee_id": employee.pk, "snapshot": _employee_snapshot(employee)}, salt=EDIT_STATE_SALT
    )


def _check_employee_edit_state(employee, token):
    """画面を開いた後に社員情報が変わっていれば、保存せずに開き直しを求める。"""

    try:
        expected = signing.loads(token, salt=EDIT_STATE_SALT, max_age=EDIT_STATE_MAX_AGE)
    except signing.BadSignature as exc:
        raise StaleEmployeeEdit(
            "編集画面の有効期限が切れました。最新の社員情報を開き直してください。"
        ) from exc
    if expected != {"employee_id": employee.pk, "snapshot": _employee_snapshot(employee)}:
        raise StaleEmployeeEdit(
            "社員情報が別の操作で変更されました。最新の情報を開き直してください。"
        )


def _status_change_error(actor, employee, wants_active, active_admin_ids):
    """利用停止・再有効化ができない理由を返す（できる場合は空文字。03・05章）。"""

    if not wants_active and employee.pk == actor.pk:
        return "自分自身を利用停止にはできません。"

    if not wants_active and employee.pk in active_admin_ids and len(active_admin_ids) <= 2:
        return "有効な管理者は2人以上必要です。"

    if (
        wants_active
        and not employee.is_active
        and CorrectionRequest.objects.filter(
            employee=employee, is_proxy=True, status=CorrectionRequest.Status.PENDING
        ).exists()
    ):
        return "審査中の代理申請を処理または取下げてください。"

    return ""


def _keep_old_number(employee):
    """部署異動で番号が変わる前に、現在の社員番号を発行履歴へ残す（20章：番号は再利用しない）。"""

    history, _ = EmployeeNumberHistory.objects.get_or_create(
        employee_number=employee.employee_number,
        defaults={
            "department": Department.objects.filter(name=employee.department).first(),
            "employee": employee,
        },
    )
    if history.employee_id != employee.pk:
        raise ValidationError("旧社員番号の履歴に不整合があります。管理担当者へ確認してください。")


def _save_employee_edit(request, employee_id, form, *, operation_id, edit_state, payload):
    """社員情報の変更を1トランザクションで保存する。保存できない理由は form のエラーにする。"""

    employees = Employee.objects.filter(is_staff=False, is_superuser=False)

    with transaction.atomic():
        # 技術管理用アカウントは有効な業務管理者の人数に含めない（03章）。
        active_admin_ids = list(
            employees.select_for_update()
            .filter(is_active=True, is_business_admin=True)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        actor = Employee.objects.select_for_update().get(pk=request.user.pk)
        if not actor.is_active or not actor.is_business_admin:
            raise PermissionDenied("この管理機能を利用する権限がありません。")
        require_numbering_ready()
        employee = get_object_or_404(employees.select_for_update(), pk=employee_id)

        before = _employee_snapshot(employee)
        _check_employee_edit_state(employee, edit_state)

        error = _status_change_error(
            actor, employee, form.cleaned_data["is_active"], active_admin_ids
        )
        if error:
            form.add_error("is_active", error)
            return

        department = Department.objects.select_for_update().get(
            pk=form.cleaned_data["department_choice"].pk
        )
        department_changed = department.name != employee.department
        new_number = (
            next_employee_number(department) if department_changed else employee.employee_number
        )
        reserve_pending(
            kind="employee_edit", value=new_number, actor_id=actor.pk, operation_id=operation_id
        )
        if department_changed:
            _keep_old_number(employee)

        for field_name in ("first_name", "last_name", "is_active"):
            setattr(employee, field_name, form.cleaned_data[field_name])
        # 部署名は save() で雇用情報（EmploymentInfo）に保存される。
        employee.department = department.name
        employee.employee_number = new_number
        employee.save()
        if department_changed:
            issue_employee_number(department=department, employee=employee)

        EmployeeNumberOperation.objects.create(
            actor=actor,
            employee=employee,
            operation_id=operation_id,
            kind="edit",
            request_data=payload,
            issued_number=new_number,
        )
        _audit_employee_change(
            actor=actor,
            employee=employee,
            action=AuditLog.Action.EMPLOYEE_UPDATE,
            before=before,
            after=_employee_snapshot(employee),
            reason=form.cleaned_data.get("change_reason", "").strip(),
        )
        sync_after_commit()


def _submit_employee_edit(request, employee_id, form, *, operation_id, edit_state, payload):
    """社員情報の変更を保存する。既に処理済みの再送だった場合だけ True を返す。"""

    try:
        _save_employee_edit(
            request,
            employee_id,
            form,
            operation_id=operation_id,
            edit_state=edit_state,
            payload=payload,
        )
        return False
    except StaleEmployeeEdit as exc:
        field, message = None, str(exc)
    except Department.DoesNotExist:
        field, message = "department_choice", "有効な部署を選択してください。"
    except ValidationError as exc:
        field, message = None, exc
    except (IntegrityError, OperationalError):
        log_save_failure("employee_edit", actor_id=request.user.pk, employee_id=employee_id)
        cancel_pending(kind="employee_edit", operation_id=operation_id)
        if _find_processed(request, operation_id, "edit", payload, employee_id=employee_id):
            return True
        form.add_error(
            None, save_failure_message("更新が競合しました。内容を確認して再試行してください。")
        )
        return False

    cancel_pending(kind="employee_edit", operation_id=operation_id)
    form.add_error(field, message)
    return False


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def employee_edit(request, employee_id):
    """社員の基本情報を変更する。"""

    employee = get_object_or_404(
        Employee.objects.filter(is_staff=False, is_superuser=False), pk=employee_id
    )

    if request.method == "POST":
        form = EmployeeEditForm(request.POST, instance=employee)
        edit_state = request.POST.get("edit_state", "")
        payload = _employee_post_data(request, creating=False)
        try:
            operation_id, previous = _employee_operation(request, payload, "edit")
        except ValidationError as exc:
            form.add_error(None, exc)
            return render(
                request,
                "management/employee_form.html",
                {
                    "form": form,
                    "creating": False,
                    "employee": employee,
                    "operation_id": request.POST.get("operation_id", ""),
                    "edit_state": edit_state,
                },
                status=409,
            )
        if previous and previous.employee_id != employee_id:
            return HttpResponseBadRequest("同じ操作IDで異なる社員を更新できません。")

        already_done = bool(previous)
        if not already_done and form.is_valid():
            already_done = _submit_employee_edit(
                request,
                employee_id,
                form,
                operation_id=operation_id,
                edit_state=edit_state,
                payload=payload,
            )
        if already_done:
            messages.info(request, "この社員情報の変更は既に処理されています。")
            return return_to_list(request, "a03", "management:employees")

        # フォームの検証で書き換わった値ではなく、DB の確定値を表示する。
        employee = get_object_or_404(selectable_employees(), pk=employee_id)

        if not form.errors:
            displayed = request.POST.get("displayed_candidate")
            if displayed and displayed != employee.employee_number:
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
            **_open_work_counts(employee),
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
            **_open_work_counts(employee),
        },
    )


# ==========================================
# 初期パスワードの再発行
# ==========================================


def _reset_targets(manager_id):
    """業務画面で再発行できるのは、自分以外の利用中の一般社員だけ。"""
    return Employee.objects.filter(
        is_active=True, is_business_admin=False, is_staff=False, is_superuser=False
    ).exclude(pk=manager_id)


def _reissue_initial_password(request, employee, payload):
    """再発行を1トランザクションで行う。確認チケットが使用済みなら (None, None)。"""

    with transaction.atomic():
        # SQLite の書き込み直列化により、同一チケットの重複再発行を防ぐ。
        actor = Employee.objects.select_for_update().get(pk=request.user.pk)
        if (
            not actor.is_active
            or not actor.is_business_admin
            or actor.must_change_password
            or actor.password != request.user.password
        ):
            raise PermissionDenied("この管理機能を利用する権限がありません。")
        locked_employee = (
            _reset_targets(actor.pk).select_for_update().filter(pk=employee.pk).first()
        )
        if not default_token_generator.check_token(
            locked_employee, payload.get("credential_token")
        ):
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
            actor=actor,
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


def _render_reset_confirm(request, employee):
    """再発行の確認画面。10分間・1回だけ使える確認チケットを渡す。"""

    ticket = signing.dumps(
        {
            "employee_id": employee.pk,
            "manager_id": request.user.pk,
            # Django のトークンは、パスワードの変更・再発行やログインで失効する。
            # 発行日時が空に戻った場合も、古いチケットを再利用させない。
            "credential_token": default_token_generator.make_token(employee),
        },
        salt=RESET_TICKET_SALT,
    )
    return render(
        request, "management/employee_reset_confirm.html", {"employee": employee, "ticket": ticket}
    )


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def employee_reset_password(request, employee_id):
    """管理者による本人確認済み社員の初期パスワード再発行。"""

    employee = _reset_targets(request.user.pk).filter(pk=employee_id).first()
    if employee is None:
        return HttpResponseBadRequest("このアカウントは管理画面から再発行できません。")

    if request.method == "GET":
        return _render_reset_confirm(request, employee)

    if request.POST.get("confirm") != "yes":
        return HttpResponseBadRequest("本人確認と再発行の確認が必要です。")

    try:
        payload = signing.loads(
            request.POST.get("ticket", ""), salt=RESET_TICKET_SALT, max_age=RESET_TICKET_MAX_AGE
        )
    except signing.BadSignature:
        return HttpResponseBadRequest(
            "確認操作の有効期限が切れています。画面を開き直してください。"
        )
    if (
        not isinstance(payload, dict)
        or payload.get("employee_id") != employee.pk
        or payload.get("manager_id") != request.user.pk
    ):
        return HttpResponseBadRequest("確認情報が一致しません。")

    try:
        updated_employee, password = _reissue_initial_password(request, employee, payload)
    except SAVE_FAILURE_ERRORS:
        # 再発行が確定したか分からないため平文は表示しない（15章：成否を確認して再発行）。
        log_save_failure("employee_reset_password", employee_id=employee.pk)
        messages.error(request, UNCONFIRMED_SAVE_MESSAGE)
        return redirect("management:employee_edit", employee_id=employee.pk)
    if updated_employee is None:
        return HttpResponseBadRequest("この確認操作は使用済みです。画面を開き直してください。")

    # パスワードが変わるため、対象社員の以前のログインは次の操作時に無効になる。
    return _render_initial_password(
        request, updated_employee, password, operation_label="初期パスワード再発行"
    )
