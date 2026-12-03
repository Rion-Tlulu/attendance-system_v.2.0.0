"""社員証QRコードの発行・失効と、QR打刻（要件定義書 v2.0.0 の22章）。"""

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from attendance.models import ClockEvent, WorkSession
from attendance.services import ClockActionError, record_clock_action
from attendance.validation import employment_dates
from auditlog.models import AuditLog

from . import keys, preservation
from .models import ClockTerminal, EmployeeQrCard, QrOperation

# QR の内容は「版.ランダムな識別子」だけ。社員番号・氏名などは含めない。
QR_PREFIX = "KQ1."
QR_PATTERN = re.compile(r"KQ1\.[A-Za-z0-9_-]{43}")
OPERATION_LIFETIME = timedelta(minutes=5)
REPEAT_GUARD = timedelta(seconds=60)
FAILURE_LIMIT = 5
FAILURE_COOLOFF = timedelta(minutes=15)
OPERATION_RETENTION = timedelta(days=90)

# 社員の有無・停止・割当の違いなどを推測できないよう、資格の不備はすべて同じ文で案内する。
REJECTED_MESSAGE = (
    "この社員証では打刻できません。社員証を確認するか、通常ログインで打刻してください。"
)
EXPIRED_MESSAGE = "読み取りの有効期限が切れました。もう一度、QRコード打刻を開いてください。"
UNAVAILABLE_MESSAGE = "この端末ではQRコード打刻を利用できません。通常ログインで打刻するか、運用担当へ連絡してください。"
LOCKED_MESSAGE = "読み取りに続けて失敗したため、この端末のQRコード打刻を一時停止しています。通常ログインで打刻してください。"


# 打刻結果（C05）のあいさつ。
GREETINGS = {
    ClockEvent.Kind.CLOCK_IN: "おはようございます。本日もよろしくお願いいたします。",
    ClockEvent.Kind.CLOCK_OUT: "お疲れさまでした。次回もよろしくお願いいたします。",
}


class QrCardError(Exception):
    """社員証の発行・失効の業務ルールに違反した場合のエラー。"""


def sha256(value):
    return hashlib.sha256(value.encode()).hexdigest()


# ----------------------------------------
# 社員証
# ----------------------------------------


def can_hold_card(employee, today=None):
    """社員証を発行・使用できる社員か（利用中で、退社日を過ぎていない）。"""
    today = today or timezone.localdate()
    _, leave_date = employment_dates(employee)
    return bool(
        employee.is_active
        and not (employee.is_staff or employee.is_superuser)
        and (leave_date is None or today <= leave_date)
    )


def clock_block_reason(employee, *, has_card=True):
    """QRコード打刻を使えない理由（使える場合は空）。社員一覧の表示と実際の打刻で共用する。"""
    if not can_hold_card(employee):
        return "停止・退社"
    if not has_card:
        return "社員証なし"
    if employee.must_change_password:
        return "パスワード未変更"
    return ""


def active_card(employee):
    return EmployeeQrCard.objects.filter(
        employee=employee, status=EmployeeQrCard.Status.ACTIVE,
    ).first()


def audit_card(card, action, *, actor, reason="", before="", after="", details=None):
    """社員証の操作を残す。識別子・画像・鍵は記録しない。"""
    AuditLog.objects.create(
        actor=actor, target_employee_id=card.employee_id, action=action,
        target_model="EmployeeQrCard", target_id=str(card.pk),
        before_data={"card_status": before} if before else {},
        after_data={"card_status": after} if after else {},
        reason=reason, details=details or {},
    )


@sensitive_variables("token")
@transaction.atomic
def issue_card(*, employee_id, actor, reason, replace_card_id=None, details=None):
    """社員証を発行する。replace_card_id を渡すと、その社員証を失効させて作り直す。

    同じ要求が二重に届いても、有効な社員証は1人1枚のまま。戻り値は (社員証, 新しく発行したか)。
    """
    employee = get_user_model().objects.select_for_update().get(pk=employee_id)
    if not can_hold_card(employee):
        raise QrCardError("利用中で在籍している社員だけに発行できます。")
    reason = reason.strip()
    if not reason or len(reason) > 500:
        raise QrCardError("理由を500文字以内で入力してください。")

    current = active_card(employee)
    if replace_card_id is None:
        if current is not None:
            return current, False
    else:
        if current is None or str(current.pk) != str(replace_card_id):
            raise QrCardError("社員証の状態が更新されています。画面を開き直して確認してください。")
        revoke_card(current, actor=actor, reason=f"再発行：{reason}"[:500])

    token = secrets.token_urlsafe(32)
    try:
        key_id, encrypted = keys.encrypt(token)
    except keys.QrKeyError as exc:
        raise QrCardError("社員証QRコードの暗号鍵が準備できていません。運用担当へ連絡してください。") from exc
    card = EmployeeQrCard.objects.create(
        employee=employee, token_hash=sha256(token), token_encrypted=encrypted, key_id=key_id,
        issued_by=actor, issue_reason=reason,
    )
    audit_card(
        card, AuditLog.Action.QR_CARD_ISSUE, actor=actor, reason=reason,
        before="none" if current is None else "revoked", after="issued", details=details,
    )
    return card, True


@transaction.atomic
def revoke_card(card, *, actor, reason):
    """社員証を失効させる。呼び出し側は確定後に preservation.preserve_revocations() を呼ぶ。"""
    card = EmployeeQrCard.objects.select_for_update().get(pk=card.pk)
    if card.status == EmployeeQrCard.Status.REVOKED:
        return card
    card.status = EmployeeQrCard.Status.REVOKED
    card.token_encrypted = ""
    card.revoked_at = timezone.now()
    card.revoked_by = actor
    card.revoke_reason = reason[:500]
    card.save(update_fields=[
        "status", "token_encrypted", "revoked_at", "revoked_by", "revoke_reason",
    ])
    audit_card(
        card, AuditLog.Action.QR_CARD_REVOKE, actor=actor, reason=card.revoke_reason,
        before="issued", after="revoked",
    )
    transaction.on_commit(preservation.preserve_revocations)
    return card


@sensitive_variables()
def card_png(card, *, scale=10):
    """社員証のQRコード画像（PNG）。"""
    import io

    import segno

    token = keys.decrypt(card.key_id, card.token_encrypted)
    buffer = io.BytesIO()
    segno.make(QR_PREFIX + token, error="m", micro=False).save(
        buffer, kind="png", scale=scale, border=4,
    )
    return buffer.getvalue()


# ----------------------------------------
# QR打刻
# ----------------------------------------


@dataclass
class PunchResult:
    ok: bool
    message: str = ""
    kind_label: str = ""
    employee: object = None
    greeting: str = ""
    recorded_at: object = None


def start_operation(terminal):
    """C04 を開いたときに、一回限りの操作IDを発行する。"""
    now = timezone.now()
    with transaction.atomic():
        QrOperation.objects.filter(
            processed_at__isnull=True, expires_at__lt=now - timedelta(days=1),
        ).delete()
        QrOperation.objects.filter(issued_at__lt=now - OPERATION_RETENTION).delete()
        terminal.last_seen_at = now
        terminal.save(update_fields=["last_seen_at"])
        return QrOperation.objects.create(
            terminal=terminal, generation=terminal.generation,
            issued_at=now, expires_at=now + OPERATION_LIFETIME,
        )


def is_locked(terminal, now=None):
    return terminal.locked_until is not None and terminal.locked_until > (now or timezone.now())


@sensitive_variables("code", "token")
def punch(*, terminal_id, operation_id, code):
    """QR を読み取った社員の出勤・退勤を自動で判定し、1件だけ記録する。"""
    if not preservation.is_ready():
        return PunchResult(False, UNAVAILABLE_MESSAGE)

    valid_format = isinstance(code, str) and bool(QR_PATTERN.fullmatch(code))
    submitted_hash = sha256(code[len(QR_PREFIX):]) if valid_format else ""

    # 端末・社員証・社員・勤務の照合と打刻の保存を、1つのトランザクションで行う。
    # SQLite は IMMEDIATE で始めるため、無効化や他の打刻とは必ず順番に処理される。
    with transaction.atomic():
        now = timezone.now()
        terminal = ClockTerminal.objects.select_for_update().get(pk=terminal_id)
        operation = QrOperation.objects.select_for_update().filter(
            pk=operation_id, terminal=terminal,
        ).first()
        if terminal.status != ClockTerminal.Status.ACTIVE or operation is None:
            return PunchResult(False, UNAVAILABLE_MESSAGE)
        if operation.processed_at is not None:
            return _resend_result(operation, submitted_hash)
        if operation.generation != terminal.generation or operation.expires_at <= now:
            return PunchResult(False, EXPIRED_MESSAGE)
        if is_locked(terminal, now):
            return PunchResult(False, LOCKED_MESSAGE)

        terminal.last_seen_at = now
        card = _usable_card(terminal, submitted_hash) if valid_format else None
        if card is None:
            terminal.failure_count += 1
            if terminal.failure_count >= FAILURE_LIMIT:
                terminal.failure_count = 0
                terminal.locked_until = now + FAILURE_COOLOFF
        else:
            terminal.failure_count = 0
            terminal.locked_until = None
        terminal.save(update_fields=["last_seen_at", "failure_count", "locked_until"])

        event, message = None, REJECTED_MESSAGE
        if card is not None:
            event, message = _record(card.employee, terminal, operation, now)

        operation.processed_at = now
        operation.submitted_hash = submitted_hash
        operation.result = (
            QrOperation.Result.RECORDED if event else QrOperation.Result.REJECTED
        )
        operation.clock_event = event
        operation.message = message
        operation.save(update_fields=[
            "processed_at", "submitted_hash", "result", "clock_event", "message",
        ])
        if event is None:
            AuditLog.objects.create(
                actor=card.employee if card else None,
                target_employee=card.employee if card else None,
                action=AuditLog.Action.QR_CLOCK_REJECT,
                target_model="ClockTerminal", target_id=str(terminal.pk),
                before_data={}, after_data={"clock_method": "qr", "recorded": False},
                reason=message,
                details={"terminal": terminal.name, "operation_id": str(operation.pk)},
            )
        return _result(operation)


def _result(operation):
    event = operation.clock_event
    if event is None:
        return PunchResult(False, operation.message)
    employee = event.work_session.employee
    return PunchResult(
        True, kind_label=event.get_kind_display(), recorded_at=event.recorded_at, employee=employee,
        greeting=f"{employee.display_name or employee.employee_number}さん。{GREETINGS[event.kind]}",
    )


def _resend_result(operation, submitted_hash):
    """同じ端末・同じ社員証・同じ操作IDの再送だけに、最初の結果を返す。"""
    if not submitted_hash or operation.submitted_hash != submitted_hash:
        return PunchResult(False, EXPIRED_MESSAGE)
    return _result(operation)


def _usable_card(terminal, token_hash):
    """この端末で今使える社員証を返す。理由は区別しない。"""
    card = EmployeeQrCard.objects.select_related("employee__employment_info").filter(
        token_hash=token_hash, status=EmployeeQrCard.Status.ACTIVE,
    ).first()
    if card is None:
        return None
    employee = card.employee
    if clock_block_reason(employee):
        return None
    if terminal.kind == ClockTerminal.Kind.DEDICATED and terminal.assigned_employee_id != employee.pk:
        return None
    return card


def _record(employee, terminal, operation, now):
    """現在の勤務状態から出勤・退勤を判定して記録する。戻り値は (原打刻または None, 案内)。"""
    if ClockEvent.objects.filter(
        work_session__employee=employee,
        kind__in=(ClockEvent.Kind.CLOCK_IN, ClockEvent.Kind.CLOCK_OUT),
        recorded_at__gt=now - REPEAT_GUARD,
    ).exists():
        # 続けて読み取られても、出勤を退勤に読み替えない。
        return None, "直前に打刻が記録されています。続けて打刻する場合は、通常ログインで確認してください。"

    today = timezone.localdate(now)
    session = WorkSession.objects.filter(
        employee=employee, status__in=(WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK),
    ).first()
    if session is not None and session.status == WorkSession.Status.ON_BREAK:
        return None, "休憩中のため打刻していません。通常ログインで「休憩終了」を記録してください。"
    if session is not None:
        kind = ClockEvent.Kind.CLOCK_OUT
    elif WorkSession.objects.filter(
        employee=employee, work_date=today, status=WorkSession.Status.COMPLETED,
    ).exists():
        return None, "本日の勤務は記録済みです。"
    else:
        kind = ClockEvent.Kind.CLOCK_IN

    try:
        result = record_clock_action(
            employee_id=employee.pk, kind=kind, operation_id=operation.pk,
            source=ClockEvent.Source.QR, terminal=terminal,
        )
    except ClockActionError:
        # 確定済み・審査中・不整合など。理由は本人が通常ログインして確認する。
        return None, "現在の勤怠の状態では打刻できません。通常ログインで勤怠を確認してください。"
    return result.event, ""


# ----------------------------------------
# 運用担当
# ----------------------------------------


def is_operator(user):
    """端末管理などの変更を許可した運用担当か（サーバー設定の許可リスト）。"""
    return bool(
        user.is_authenticated and user.is_active and user.is_business_admin
        and user.employee_number in settings.OPERATIONS_EMPLOYEE_NUMBERS
    )
