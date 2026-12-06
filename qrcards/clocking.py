"""QR 打刻の読取操作・認可・二重記録防止（22章 F14-01・F14-02、T20・T23）。

- C04 を開くたびに、最長 5 分・一回限りの操作 ID を発行し、発行元ブラウザーの一時状態
  （Cookie の乱数のハッシュ）と、登録済み端末なら端末の認証世代に結びつける。
- QR では社員ログインセッションを作らず、休憩・閲覧・申請・管理操作も許可しない。
- 失敗回数はブラウザー・送信元・登録端末ごとに数え、既定は連続 5 回で 15 分止める。
  社員の存在や不一致の詳細は案内しない。
"""

import hashlib
import logging
import secrets
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone

from attendance.models import ClockEvent
from attendance.services import ClockActionError, QrClockRejected, record_qr_clock_action
from auditlog.models import AuditLog

from . import crypto
from .devices import BrowserRegistration, touch
from .models import ClockDevice, QrAttemptCounter, QrCard, QrScanOperation
from .services import revoke_for_status_change, retired_by, service_suspended

logger = logging.getLogger("attendance.qrcards")

BROWSER_COOKIE = "qr_browser"
OPERATION_LIFETIME = timedelta(minutes=5)

GENERIC_REJECTION = "この QR 社員証では打刻できません。社員証を確認するか、通常ログインで打刻してください。"
LOCKED_MESSAGE = (
    "読み取りの失敗が続いたため、しばらく QR 打刻を利用できません。通常ログインで打刻してください。"
)
KIND_LABELS = {ClockEvent.Kind.CLOCK_IN: "出勤", ClockEvent.Kind.CLOCK_OUT: "退勤"}


def greeting(kind, local_time):
    """C05 に表示するあいさつ（出勤は時間帯で変える。退勤はねぎらい）。"""
    if kind == ClockEvent.Kind.CLOCK_OUT:
        return "お疲れさまでした。気をつけてお帰りください。"
    hour = local_time.hour
    if 4 <= hour < 11:
        opening = "おはようございます。"
    elif 11 <= hour < 17:
        opening = "こんにちは。"
    else:
        opening = "こんばんは。"
    return f"{opening}本日もよろしくお願いいたします。"


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def browser_token(request):
    value = request.COOKIES.get(BROWSER_COOKIE, "")
    return value if 20 <= len(value) <= 100 else ""


def new_browser_token():
    return secrets.token_urlsafe(32)


def set_browser_cookie(response, token):
    # 発行元ブラウザーの一時状態。ログイン情報ではない。
    response.set_cookie(
        BROWSER_COOKIE, token, max_age=60 * 60 * 12, httponly=True, samesite="Strict",
        secure=not settings.DEBUG,
    )


def expire_browser_operations(token):
    """このブラウザーの未処理の QR 要求を失効させる（通常ログイン時など。T20）。"""
    if not token:
        return 0
    return QrScanOperation.objects.filter(
        browser_hash=_hash(token), status=QrScanOperation.Status.ISSUED,
    ).update(status=QrScanOperation.Status.EXPIRED, processed_at=timezone.now())


def issue_operation(token, registration: BrowserRegistration, *, shared_entry=False):
    device = registration.device if registration.valid else None
    return QrScanOperation.objects.create(
        browser_hash=_hash(token),
        device=device,
        device_generation=device.auth_generation if device else None,
        shared_entry=shared_entry,
        expires_at=timezone.now() + OPERATION_LIFETIME,
    )


# ---------------------------------------------------------------------------
# 失敗回数の制限
# ---------------------------------------------------------------------------


def _client_ip(request):
    return request.META.get("REMOTE_ADDR", "") or "unknown"


def _scope_keys(request, token, registration):
    keys = [f"browser:{_hash(token)[:40]}", f"ip:{_client_ip(request)[:60]}"]
    if registration.device is not None:
        keys.append(f"device:{registration.device.pk}")
    return keys


def _limit():
    return getattr(settings, "QR_FAILURE_LIMIT", 5)


def _lockout():
    return timedelta(minutes=getattr(settings, "QR_LOCKOUT_MINUTES", 15))


def is_locked(keys):
    now = timezone.now()
    return QrAttemptCounter.objects.filter(scope_key__in=keys, locked_until__gt=now).exists()


def register_failure(keys):
    now = timezone.now()
    with transaction.atomic():
        for key in keys:
            counter, _ = QrAttemptCounter.objects.select_for_update().get_or_create(scope_key=key)
            if counter.locked_until and counter.locked_until <= now:
                counter.failures = 0
                counter.locked_until = None
            counter.failures += 1
            if counter.failures >= _limit():
                counter.locked_until = now + _lockout()
            counter.save()


def reset_failures(keys):
    # 送信元（IP）は共用の可能性があるため、成功しても他のブラウザーの失敗は消さない。
    QrAttemptCounter.objects.filter(scope_key__in=[k for k in keys if not k.startswith("ip:")]).delete()


# ---------------------------------------------------------------------------
# 読取結果の処理
# ---------------------------------------------------------------------------


@dataclass
class ScanOutcome:
    ok: bool
    message: str
    kind: str = ""
    kind_label: str = ""
    time_label: str = ""
    # 打刻しなかった場合に、再読取用の新しい操作 ID（結果が不明なときは発行しない）。
    retry_operation_id: str = ""
    replay: bool = False
    # C05 で氏名とあいさつを表示するための社員 ID（氏名そのものは受け渡さず、表示時に引く）。
    employee_id: int | None = None
    extra: dict = field(default_factory=dict)


def _audit_scan(*, employee, outcome, operation, registration, reason_code):
    AuditLog.objects.create(
        actor=employee,
        target_employee=employee,
        action=AuditLog.Action.QR_CLOCK,
        target_model="QrScanOperation",
        target_id=str(operation.pk) if operation else "",
        before_data={},
        after_data={"ok": outcome.ok, "kind": outcome.kind},
        reason=outcome.message if not outcome.ok else "",
        details={
            "result": reason_code,
            "operation_id": str(operation.operation_id) if operation else "",
            "device_registered": bool(registration.device and registration.valid),
            "device_id": registration.device.pk if registration.device else None,
        },
    )


def _reject(message, *, token, registration, shared_entry, count_failure, keys,
            operation=None, employee=None, reason_code="rejected"):
    if count_failure:
        register_failure(keys)
    if operation is not None and operation.status == QrScanOperation.Status.ISSUED:
        operation.status = QrScanOperation.Status.REJECTED
        operation.processed_at = timezone.now()
        operation.result = {"ok": False, "message": message}
        operation.save(update_fields=["status", "processed_at", "result"])
    retry = issue_operation(token, registration, shared_entry=shared_entry)
    outcome = ScanOutcome(ok=False, message=message, retry_operation_id=str(retry.operation_id))
    _audit_scan(employee=employee, outcome=outcome, operation=operation,
                registration=registration, reason_code=reason_code)
    return outcome


def process_scan(request, *, token, registration, operation_id, qr_value):
    """C04 からの送信を処理し、ScanOutcome を返す。"""
    keys = _scope_keys(request, token, registration)
    operation = QrScanOperation.objects.filter(operation_id=operation_id).first() if operation_id else None
    shared_entry = bool(operation and operation.shared_entry)
    common = dict(token=token, registration=registration, shared_entry=shared_entry, keys=keys)

    if is_locked(keys):
        return _reject(LOCKED_MESSAGE, count_failure=False, reason_code="locked", **common)

    if operation is None or operation.browser_hash != _hash(token):
        return _reject("読取画面の有効期限が切れました。もう一度読み取ってください。",
                       count_failure=True, reason_code="unknown_operation", **common)

    value_hash = crypto.lookup_hash(qr_value) if crypto.is_well_formed(qr_value) else ""

    # 同じブラウザー・同じカード・同じ操作 ID の再送だけ、元の結果を返す。
    if operation.status == QrScanOperation.Status.SUCCEEDED:
        if value_hash and value_hash == operation.card_lookup_hash:
            result = operation.result
            return ScanOutcome(
                ok=True, message=result.get("message", ""), kind=result.get("kind", ""),
                kind_label=result.get("kind_label", ""), time_label=result.get("time", ""), replay=True,
                employee_id=result.get("employee_id"),
            )
        return _reject("この読取操作は使用済みです。もう一度読み取ってください。",
                       count_failure=True, reason_code="used_operation", **common)
    if operation.status != QrScanOperation.Status.ISSUED or operation.expires_at <= timezone.now():
        return _reject("読取画面の有効期限が切れました。もう一度読み取ってください。",
                       count_failure=False, operation=operation, reason_code="expired", **common)

    # 登録済みブラウザーの状態（発行時から無効化・再割当・ログインで世代が変わっていないか）
    if registration.device is not None and not registration.valid:
        return _reject("この端末の登録は無効です。通常ログインで打刻するか、運用担当に確認してください。",
                       count_failure=False, operation=operation, reason_code="device_invalid", **common)
    if operation.device_id is not None:
        current = ClockDevice.objects.filter(pk=operation.device_id).first()
        if (
            current is None or current.status != ClockDevice.Status.ACTIVE
            or current.auth_generation != operation.device_generation
            or registration.device is None or registration.device.pk != current.pk
        ):
            return _reject("読取画面の有効期限が切れました。もう一度読み取ってください。",
                           count_failure=False, operation=operation, reason_code="device_generation", **common)
    if operation.shared_entry and not registration.is_shared:
        return _reject("この入口は登録済みの共用 PC だけで使えます。通常のログイン画面から操作してください。",
                       count_failure=False, operation=operation, reason_code="shared_entry", **common)

    suspended = service_suspended()
    if suspended:
        return _reject(suspended, count_failure=False, operation=operation,
                       reason_code="suspended", **common)

    if not value_hash:
        return _reject(GENERIC_REJECTION, count_failure=True, operation=operation,
                       reason_code="malformed", **common)

    card = QrCard.objects.select_related("employee").filter(lookup_hash=value_hash).first()
    if card is None or card.status != QrCard.Status.ACTIVE:
        return _reject(GENERIC_REJECTION, count_failure=True, operation=operation,
                       employee=card.employee if card else None, reason_code="card_invalid", **common)
    employee = card.employee
    if not employee.is_active or employee.is_staff or employee.is_superuser:
        return _reject(GENERIC_REJECTION, count_failure=True, operation=operation,
                       employee=employee, reason_code="employee_inactive", **common)
    if retired_by(employee):
        with transaction.atomic():
            revoke_for_status_change(employee, reason="退社日の翌日を過ぎたため失効")
        return _reject(GENERIC_REJECTION, count_failure=True, operation=operation,
                       employee=employee, reason_code="retired", **common)
    if employee.must_change_password:
        return _reject("初回のパスワード変更が済んでいないため、QR 打刻はまだ使えません。通常ログインしてください。",
                       count_failure=False, operation=operation, employee=employee,
                       reason_code="initial_password", **common)
    if (
        registration.device is not None and registration.device.kind == ClockDevice.Kind.DEDICATED
        and registration.device.assigned_employee_id != employee.pk
    ):
        return _reject(GENERIC_REJECTION, count_failure=True, operation=operation,
                       employee=employee, reason_code="dedicated_mismatch", **common)

    device_id = registration.device.pk if registration.valid else None
    try:
        with transaction.atomic():
            locked_op = QrScanOperation.objects.select_for_update().get(pk=operation.pk)
            if locked_op.status != QrScanOperation.Status.ISSUED:
                raise ClockActionError("この読取操作は使用済みです。もう一度読み取ってください。")
            # 打刻直前にカード・社員の状態を再確認する。
            card = QrCard.objects.select_related("employee").get(pk=card.pk)
            if card.status != QrCard.Status.ACTIVE or not card.employee.is_active:
                raise ClockActionError(GENERIC_REJECTION)
            result = record_qr_clock_action(
                employee_id=employee.pk, operation_id=locked_op.operation_id, device_id=device_id,
            )
            local = timezone.localtime(result.event.recorded_at)
            kind_label = KIND_LABELS.get(result.event.kind, result.event.get_kind_display())
            message = f"{kind_label}を記録しました"
            locked_op.status = QrScanOperation.Status.SUCCEEDED
            locked_op.processed_at = timezone.now()
            locked_op.card_lookup_hash = value_hash
            locked_op.result = {
                "ok": True, "kind": result.event.kind, "kind_label": kind_label,
                "time": local.strftime("%H:%M"), "message": message, "employee_id": employee.pk,
            }
            locked_op.save(update_fields=["status", "processed_at", "card_lookup_hash", "result"])
            outcome = ScanOutcome(
                ok=True, message=message, kind=result.event.kind, kind_label=kind_label,
                time_label=local.strftime("%H:%M"), employee_id=employee.pk,
            )
            _audit_scan(employee=employee, outcome=outcome, operation=locked_op,
                        registration=registration, reason_code="recorded")
    except QrClockRejected as exc:
        return _reject(str(exc), count_failure=False, operation=operation, employee=employee,
                       reason_code="state", **common)
    except ClockActionError as exc:
        message = str(exc)
        if "通常ログイン" not in message:
            message += "通常ログインで確認・修正してください。"
        return _reject(message, count_failure=False, operation=operation, employee=employee,
                       reason_code="business_rule", **common)
    except (IntegrityError, OperationalError):
        # 結果が確定しない。再読取させず、通常ログインで最後の記録を確認してもらう（06章）。
        logger.exception("QR 打刻の保存結果を確認できませんでした: operation=%s", operation.pk)
        return ScanOutcome(
            ok=False,
            message="保存結果を確認できませんでした。再読取せず、通常ログインして打刻ホームの「最後の記録」を確認してください。",
            extra={"unknown": True},
        )

    reset_failures(keys)
    if registration.valid:
        touch(registration.device)
    return outcome

