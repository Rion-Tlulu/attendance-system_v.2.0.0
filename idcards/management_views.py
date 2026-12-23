"""A03：業務管理者による社員証の発行・再発行・失効（23章 F15）。

他の社員の QR は表示せず、保存も許可しない。
"""

import uuid

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from attendance.validation import is_employed_on
from auditlog.models import AuditLog
from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure
from management.access import business_admin_required

from . import services


def _target(employee_id):
    employees = get_user_model().objects.select_related("employment_info").filter(
        is_staff=False, is_superuser=False,
    )
    return get_object_or_404(employees, pk=employee_id)


def _submit(request, employee, *, action, operation):
    """発行・失効を実行する。受け付けない理由は画面に表示し、履歴に残す。"""

    try:
        operation_id = uuid.UUID(request.POST.get("operation_id", ""))
    except ValueError:
        return "操作IDが不正です。画面を開き直してください。"
    reason = request.POST.get("reason", "")
    try:
        operation(
            actor_id=request.user.pk, employee_id=employee.pk, operation_id=operation_id,
            expected_state=request.POST.get("state", ""), reason=reason,
        )
    except services.CardError as exc:
        services.record_rejection(
            actor=request.user, employee=employee, action=action,
            reason=str(exc), operation_id=operation_id,
        )
        return str(exc)
    except SAVE_FAILURE_ERRORS:
        log_save_failure("id_card", actor_id=request.user.pk, employee_id=employee.pk)
        return UNCONFIRMED_SAVE_MESSAGE
    return None


def _context(request, employee, **extra):
    status = services.card_status(employee)
    today = timezone.localdate()
    return {
        "employee": employee,
        "status": status,
        "employed": is_employed_on(employee, today),
        "is_self": employee.pk == request.user.pk,
        "block_reason": services.issue_block_reason(employee),
        "operation_id": uuid.uuid4(),
        **extra,
    }


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def card_admin(request, employee_id):
    employee = _target(employee_id)
    error = None
    reason = None
    if request.method == "POST":
        reissue = services.card_status(employee).card is not None
        error = _submit(
            request, employee,
            action=AuditLog.Action.ID_CARD_REISSUE if reissue else AuditLog.Action.ID_CARD_ISSUE,
            operation=services.issue_card,
        )
        if error is None:
            messages.success(request, f"{employee.display_name}さんの社員証を発行しました。")
            return redirect("management:id_card", employee_id=employee.pk)
        reason = request.POST.get("reason", "")
        employee = _target(employee_id)
    return render(
        request, "idcards/manage.html",
        _context(request, employee, error=error, reason=reason),
        status=409 if error else 200,
    )


@never_cache
@business_admin_required
@require_http_methods(["GET", "POST"])
def card_revoke(request, employee_id):
    """紛失・誤送信時は、先に失効を確定し、発行は別の操作で行う。"""

    employee = _target(employee_id)
    error = None
    reason = ""
    if request.method == "POST":
        error = _submit(
            request, employee, action=AuditLog.Action.ID_CARD_REVOKE,
            operation=services.revoke_by_admin,
        )
        if error is None:
            messages.success(request, f"{employee.display_name}さんの社員証を失効させました。")
            return redirect("management:id_card", employee_id=employee.pk)
        reason = request.POST.get("reason", "")
        employee = _target(employee_id)
    context = _context(request, employee, error=error, reason=reason)
    card = context["status"].card
    if not error and (card is None or card.revoked_at is not None or context["is_self"]):
        messages.info(request, "この画面で失効できる社員証はありません。")
        return redirect("management:id_card", employee_id=employee.pk)
    return render(request, "idcards/revoke_confirm.html", context, status=409 if error else 200)
