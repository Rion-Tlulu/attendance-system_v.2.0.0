"""業務管理者の QR 社員証を扱うための承認（22章「発行と失効」）。

業務管理者のカードの表示・保存・印刷・手動発行・再発行・失効は、業務管理者が扱う。
ただし対象者以外の有効な業務管理者の承認と理由を記録してから扱う（一般社員のカードは承認不要）。

承認者はその場で自分のパスワードを入力して承認する。承認は対象社員ごとに
セッションへ短時間だけ保存し、期限内の操作の監査に承認者と理由を残す。
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from auditlog.models import AuditLog

from . import clocking
from .services import admin_card_requires_approval

SESSION_KEY = "qr_admin_card_approvals"
APPROVAL_LIFETIME = timedelta(minutes=10)


class ApprovalError(Exception):
    pass


def needs_approval(employee):
    return admin_card_requires_approval(employee)


def _store(request):
    return request.session.get(SESSION_KEY) or {}


def current_approval(request, employee):
    """有効な承認（承認者ID・理由・期限）。なければ None。承認者の権限は毎回照合する。"""
    approval = _store(request).get(str(employee.pk))
    if not approval or approval.get("actor_id") != request.user.pk:
        return None
    if approval.get("expires_at", 0) <= timezone.now().timestamp():
        return None
    approver = get_user_model().objects.filter(
        pk=approval.get("approver_id"), is_active=True, is_business_admin=True,
    ).exclude(pk=employee.pk).first()
    if approver is None:
        return None
    return {**approval, "approver": approver}


def can_handle(request, employee):
    """この社員のカードを、今の利用者が扱えるか。戻り値は (可否, 理由)。"""
    if not needs_approval(employee):
        return True, ""
    if current_approval(request, employee) is None:
        return False, "業務管理者の QR 社員証を扱うには、対象者以外の業務管理者の承認が必要です。"
    return True, ""


def approval_details(request, employee):
    """監査に残す承認情報（承認が不要なら空）。"""
    approval = current_approval(request, employee) if needs_approval(employee) else None
    if approval is None:
        return {}
    return {"approver_id": approval["approver_id"], "approval_reason": approval["reason"]}


def approve(request, employee, *, approver_number, approver_password, reason):
    """承認者の再認証で承認を記録する。失敗は試行制限の対象にする。"""
    keys = [f"approve:{request.user.pk}"]
    if clocking.is_locked(keys):
        raise ApprovalError("承認に続けて失敗したため、しばらく承認できません。")
    reason = (reason or "").strip()
    if not reason:
        raise ApprovalError("承認の理由を入力してください。")
    approver = get_user_model().objects.filter(
        employee_number=(approver_number or "").strip(), is_active=True, is_business_admin=True,
    ).first()
    valid = (
        approver is not None
        and approver.pk not in (employee.pk, request.user.pk)
        and approver.check_password(approver_password or "")
    )
    if not valid:
        clocking.register_failure(keys)
        raise ApprovalError(
            "承認できませんでした。対象者・操作者以外の有効な業務管理者の社員番号とパスワードを確認してください。"
        )
    clocking.reset_failures(keys)
    store = _store(request)
    store[str(employee.pk)] = {
        "actor_id": request.user.pk,
        "approver_id": approver.pk,
        "reason": reason[:500],
        "expires_at": (timezone.now() + APPROVAL_LIFETIME).timestamp(),
    }
    request.session[SESSION_KEY] = store
    AuditLog.objects.create(
        actor=request.user,
        target_employee=employee,
        action=AuditLog.Action.QR_CARD_APPROVAL,
        target_model="QrCard",
        target_id="",
        reason=reason[:500],
        details={"approver_id": approver.pk, "valid_minutes": int(APPROVAL_LIFETIME.total_seconds() // 60)},
    )
    return approver


def clear(request, employee):
    store = _store(request)
    if store.pop(str(employee.pk), None) is not None:
        request.session[SESSION_KEY] = store
