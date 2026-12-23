"""社員証の状態・発行・失効（要件定義書 23・25章）。

更新は呼び出しごとに1トランザクションにまとめ、実行者の権限・対象・版を確定直前に確認する。
QR の値・暗号文は、ログ・操作履歴・通知・CSV に出さない。
"""

from dataclasses import dataclass
from datetime import timedelta

import segno
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from attendance.models import WorkSession
from attendance.validation import employment_dates, is_employed_on
from auditlog.models import AuditLog

from . import keys
from .models import IDCard, IDCardOperation, QrOperation, QrReader

VALID_PERIOD = timedelta(days=30)
REASON_MAX_LENGTH = 500

NOT_ISSUED = "none"
VALID = "valid"
EXPIRED = "expired"
REVOKED = "revoked"
STATE_LABELS = {NOT_ISSUED: "未発行", VALID: "有効", EXPIRED: "期限切れ", REVOKED: "失効"}


class CardError(Exception):
    """社員証の操作を受け付けられない理由（画面に表示する文言）。"""


@dataclass
class CardStatus:
    card: IDCard | None
    state: str

    @property
    def label(self):
        return STATE_LABELS[self.state]

    @property
    def is_valid(self):
        return self.state == VALID

    @property
    def token(self):
        """画面を開いた時点の社員証。更新の直前に変わっていないことを確認する。"""
        return f"{self.card.pk}:{self.card.version}" if self.card else "none"


def current_employee(employee_id):
    return get_user_model().objects.select_related("employment_info").get(pk=employee_id)


def _holder_snapshot(employee):
    return {
        "employee_number": employee.employee_number,
        "last_name": employee.last_name,
        "first_name": employee.first_name,
        "department": employee.department or "",
    }


def has_active_session(employee, *, until=None):
    sessions = WorkSession.objects.filter(
        employee=employee,
        status__in=[WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK],
    )
    if until is not None:
        sessions = sessions.filter(work_date__lte=until)
    return sessions.exists()


def holder_invalid_reason(employee, card, *, today=None):
    """社員側の状態が原因で社員証を使えない理由。使えるなら None。"""

    if not employee.is_active:
        return "アカウントの利用停止"
    if employee.is_staff or employee.is_superuser:
        return "技術管理用アカウントへの変更"
    if employee.must_change_password:
        return "初期パスワードの再発行"
    before = card.holder_snapshot
    now = _holder_snapshot(employee)
    if before.get("employee_number") != now["employee_number"]:
        return "社員番号の変更"
    if (before.get("last_name"), before.get("first_name")) != (now["last_name"], now["first_name"]):
        return "氏名の変更"
    if before.get("department") != now["department"]:
        return "部署の変更"
    today = today or timezone.localdate()
    leave_date = employment_dates(employee)[1]
    # 退社日の終了で失効する。退社日までに始めた夜勤が続く間は、退勤のために残す。
    if leave_date is not None and leave_date < today and not has_active_session(employee, until=leave_date):
        return "退社"
    return None


def card_status(employee, *, now=None):
    """社員の最新の社員証と状態。表示・保存・打刻のたびに確認し直す。"""

    card = IDCard.objects.filter(employee=employee).order_by("-pk").first()
    if card is None:
        return CardStatus(None, NOT_ISSUED)
    now = now or timezone.now()
    if card.revoked_at is not None or holder_invalid_reason(
        employee, card, today=timezone.localtime(now).date(),
    ):
        return CardStatus(card, REVOKED)
    if now >= card.expires_at:
        return CardStatus(card, EXPIRED)
    return CardStatus(card, VALID)


def issue_block_reason(employee):
    """発行できない理由。発行できるなら None。"""

    if employee.is_staff or employee.is_superuser:
        return "技術管理用アカウントは発行の対象外です。"
    if not employee.is_active:
        return "利用停止中の社員には発行できません。"
    if employee.must_change_password:
        return "初期パスワードの変更が完了していないため発行できません。"
    if not is_employed_on(employee, timezone.localdate()):
        return "在籍期間外の社員には発行できません。"
    return None


def _clean_reason(reason):
    reason = (reason or "").strip()
    if not reason:
        raise CardError("理由を入力してください。")
    if len(reason) > REASON_MAX_LENGTH:
        raise CardError(f"理由は{REASON_MAX_LENGTH}文字以内で入力してください。")
    return reason


def _audit(*, actor, employee, action, card, before, after, reason, operation_id=None, result="成功"):
    details = {"result": result}
    if card is not None:
        details["issue_id"] = card.issue_id
    if operation_id is not None:
        details["operation_id"] = str(operation_id)
    AuditLog.objects.create(
        actor=actor,
        target_employee=employee,
        action=action,
        target_model="IDCard",
        target_id=str(card.pk) if card is not None else "",
        before_data={"status": before},
        after_data={"status": after},
        reason=reason,
        details=details,
    )


def record_rejection(*, actor, employee, action, reason, operation_id):
    """受け付けなかった発行・失効を、成功の履歴と区別して残す。"""

    status = card_status(employee)
    _audit(
        actor=actor, employee=employee, action=action, card=status.card,
        before=status.label, after=status.label, reason=reason,
        operation_id=operation_id, result="失敗",
    )


def revoke(card, *, actor, reason, now=None):
    """社員証を失効させ、暗号文を消し、確認待ちの退勤候補も無効にする。"""

    card.revoked_at = now or timezone.now()
    card.revoked_by = actor
    card.revoke_reason = reason[:REASON_MAX_LENGTH]
    card.token_encrypted = ""
    card.version += 1
    card.save(update_fields=["revoked_at", "revoked_by", "revoke_reason", "token_encrypted", "version"])
    QrOperation.objects.filter(card=card, status=QrOperation.Status.CANDIDATE).update(
        status=QrOperation.Status.REJECTED,
    )


@transaction.atomic
def revoke_if_outdated(employee_id, *, actor=None):
    """利用停止・改名・異動などの後で、古い社員証を失効させる。"""

    card = IDCard.objects.select_for_update().filter(
        employee_id=employee_id, revoked_at__isnull=True,
    ).first()
    if card is None:
        return False
    employee = current_employee(employee_id)
    reason = holder_invalid_reason(employee, card)
    if reason is None:
        return False
    now = timezone.now()
    before = STATE_LABELS[VALID if now < card.expires_at else EXPIRED]
    revoke(card, actor=actor, reason=reason, now=now)
    _audit(
        actor=actor, employee=employee, action=AuditLog.Action.ID_CARD_REVOKE, card=card,
        before=before, after=STATE_LABELS[REVOKED], reason=reason,
    )
    return True


def _replayed(actor, operation_id, kind, request_data):
    operation = IDCardOperation.objects.select_related("card").filter(
        actor=actor, operation_id=operation_id,
    ).first()
    if operation is None:
        return None
    if operation.kind != kind or operation.request_data != request_data:
        raise CardError("この操作IDは使用できません。画面を開き直してください。")
    return operation.card


def _locked_pair(actor_id, employee_id):
    """権限を確定直前に確認し、実行者と対象者を返す。"""

    employees = get_user_model().objects.select_for_update()
    actor = employees.get(pk=actor_id)
    if not actor.is_active or not actor.is_business_admin or actor.must_change_password:
        raise PermissionDenied("社員証を管理する権限がありません。")
    employee = employees.get(pk=employee_id, is_staff=False, is_superuser=False)
    return actor, employee


def _check_current(status, expected_state):
    if status.token != expected_state:
        raise CardError("社員証の状態が別の操作で変わりました。画面を開き直して確認してください。")


@sensitive_variables()
@transaction.atomic
def issue_card(*, actor_id, employee_id, operation_id, expected_state, reason):
    """社員証を発行する。古い社員証があれば、同じトランザクションで失効させる。"""

    actor, employee = _locked_pair(actor_id, employee_id)
    request_data = {"employee_id": employee.pk, "expected_state": expected_state, "reason": reason.strip()}
    card = _replayed(actor, operation_id, "issue", request_data)
    if card is not None:
        return card
    if actor.pk == employee.pk:
        raise CardError("自分の社員証は、別の業務管理者に依頼してください。")
    reason = _clean_reason(reason)
    now = timezone.now().replace(microsecond=0)
    status = card_status(employee, now=now)
    _check_current(status, expected_state)
    blocked = issue_block_reason(employee)
    if blocked:
        raise CardError(blocked)

    try:
        key = keys.load_key(create=not IDCard.objects.filter(revoked_at__isnull=True).exists())
    except keys.KeyUnavailable as exc:
        raise CardError(f"{exc}システム運用担当者に確認してください。") from exc

    old = status.card
    if old is not None and old.revoked_at is None:
        revoke(old, actor=actor, reason=f"再発行：{reason}", now=now)

    token = keys.new_token()
    card = IDCard.objects.create(
        employee=employee,
        issued_by=actor,
        issued_at=now,
        expires_at=now + VALID_PERIOD,
        issue_reason=reason,
        token_digest=keys.token_digest(token, key),
        token_encrypted=keys.encrypt_token(token, key),
        holder_snapshot=_holder_snapshot(employee),
    )
    IDCardOperation.objects.create(
        actor=actor, operation_id=operation_id, kind="issue", request_data=request_data, card=card,
    )
    _audit(
        actor=actor, employee=employee,
        action=AuditLog.Action.ID_CARD_REISSUE if old else AuditLog.Action.ID_CARD_ISSUE,
        card=card, before=status.label, after=STATE_LABELS[VALID], reason=reason,
        operation_id=operation_id,
    )
    return card


def _revoke_current(*, actor, employee, operation_id, kind, action, request_data, expected_state, reason):
    status = card_status(employee)
    _check_current(status, expected_state)
    card = status.card
    if card is None or card.revoked_at is not None:
        raise CardError("失効させる社員証がありません。")
    revoke(card, actor=actor, reason=reason)
    IDCardOperation.objects.create(
        actor=actor, operation_id=operation_id, kind=kind, request_data=request_data, card=card,
    )
    _audit(
        actor=actor, employee=employee, action=action, card=card,
        before=status.label, after=STATE_LABELS[REVOKED], reason=reason, operation_id=operation_id,
    )
    return card


@transaction.atomic
def revoke_by_admin(*, actor_id, employee_id, operation_id, expected_state, reason):
    """業務管理者が他の社員の社員証を失効させる（紛失・誤送信など）。"""

    actor, employee = _locked_pair(actor_id, employee_id)
    request_data = {"employee_id": employee.pk, "expected_state": expected_state, "reason": reason.strip()}
    card = _replayed(actor, operation_id, "revoke", request_data)
    if card is not None:
        return card
    if actor.pk == employee.pk:
        raise CardError("自分の社員証は「デジタル社員証」画面で停止するか、別の業務管理者に依頼してください。")
    return _revoke_current(
        actor=actor, employee=employee, operation_id=operation_id, kind="revoke",
        action=AuditLog.Action.ID_CARD_REVOKE, request_data=request_data,
        expected_state=expected_state, reason=_clean_reason(reason),
    )


@transaction.atomic
def stop_own_card(*, employee_id, operation_id, expected_state):
    """本人が自分の社員証を停止する。再開はできない（再発行を依頼する）。"""

    employee = get_user_model().objects.select_for_update().get(pk=employee_id)
    if not employee.is_active or employee.must_change_password:
        raise PermissionDenied("社員証を停止できないアカウントです。")
    request_data = {"expected_state": expected_state}
    card = _replayed(employee, operation_id, "stop", request_data)
    if card is not None:
        return card
    return _revoke_current(
        actor=employee, employee=employee, operation_id=operation_id, kind="stop",
        action=AuditLog.Action.ID_CARD_STOP, request_data=request_data,
        expected_state=expected_state, reason="本人による利用停止",
    )


@sensitive_variables()
def qr_matrix(card):
    """表示用の QR（余白4セルを含む白黒の行）。表示できなければ CardError。"""

    try:
        key = keys.load_key()
    except keys.KeyUnavailable as exc:
        raise CardError(f"{exc}管理担当者に連絡してください。") from exc
    token = keys.decrypt_token(card.token_encrypted, key) if card.token_encrypted else None
    if token is None or keys.token_digest(token, key) != card.token_digest:
        raise CardError("社員証を表示できません。管理者に再発行を依頼してください。")
    code = segno.make(token, error="m", micro=False, boost_error=False)
    return ["".join("1" if dark else "0" for dark in row) for row in code.matrix_iter(scale=1, border=4)]


def sweep_expired(*, now=None):
    """使えなくなった社員証の失効を記録し、期限切れの暗号文と古い読取記録を消す。"""

    now = now or timezone.now()
    revoked = cleared = 0
    for employee_id in list(
        IDCard.objects.filter(revoked_at__isnull=True).values_list("employee_id", flat=True)
    ):
        revoked += revoke_if_outdated(employee_id)
    cleared = IDCard.objects.filter(expires_at__lte=now).exclude(token_encrypted="").update(
        token_encrypted="",
    )
    purge_readers(now=now)
    return revoked, cleared


def purge_readers(*, now=None):
    now = now or timezone.now()
    QrOperation.objects.filter(created_at__lt=now - timedelta(days=1)).delete()
    QrReader.objects.filter(last_used_at__lt=now - timedelta(days=1)).delete()


@transaction.atomic
def revoke_all(*, reason):
    """復元した社員証をすべて失効させ、確認待ちの候補も無効にする（25章）。"""

    now = timezone.now()
    count = 0
    for card in IDCard.objects.select_for_update().filter(revoked_at__isnull=True):
        employee = current_employee(card.employee_id)
        before = STATE_LABELS[VALID if now < card.expires_at else EXPIRED]
        revoke(card, actor=None, reason=reason, now=now)
        _audit(
            actor=None, employee=employee, action=AuditLog.Action.ID_CARD_REVOKE, card=card,
            before=before, after=STATE_LABELS[REVOKED], reason=reason,
        )
        count += 1
    QrOperation.objects.filter(
        status__in=[QrOperation.Status.OPEN, QrOperation.Status.CANDIDATE],
    ).update(status=QrOperation.Status.REJECTED)
    return count
