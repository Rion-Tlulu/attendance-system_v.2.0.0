"""打刻端末の任意登録（11・22章 F14-04）。

- 端末登録がなくても、通常入口（C01→C04）から QR 打刻できる。
- 運用担当が共用／社員専用として管理する PC だけを A09 で登録する。
  対象ブラウザーは、期限付き・一回限りの設定コードで登録に結びつける。
- ブラウザーには「端末ID:秘密値」の Cookie だけを渡し、DB には秘密値のハッシュを保存する。
  端末IDがあるのに秘密値が合わない（再割当・交換前のブラウザー）場合は「無効な登録」として扱う。
"""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from auditlog.models import AuditLog

from .ledger import QrLedgerError, sync_revocations
from .models import ClockDevice, QrScanOperation

DEVICE_COOKIE = "clock_device"
SETUP_CODE_LIFETIME = timedelta(minutes=15)
# 見分けにくい文字（0/O、1/I/l）を使わない。
SETUP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class DeviceError(Exception):
    pass


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass
class BrowserRegistration:
    """このブラウザーの登録状態。device が None なら未登録。"""

    device: ClockDevice | None
    valid: bool

    @property
    def registered(self):
        return self.device is not None

    @property
    def is_shared(self):
        return self.valid and self.device is not None and self.device.kind == ClockDevice.Kind.SHARED

    @property
    def invalid_shared(self):
        """無効化・再割当された共用端末のブラウザー（通常認証も止める。11章）。"""
        return (not self.valid) and self.device is not None and self.device.kind == ClockDevice.Kind.SHARED


def registration_for(request):
    value = request.COOKIES.get(DEVICE_COOKIE, "")
    device_id, _, secret = value.partition(":")
    if not device_id.isdigit() or not secret:
        return BrowserRegistration(None, False)
    device = ClockDevice.objects.filter(pk=int(device_id)).select_related("assigned_employee").first()
    if device is None:
        return BrowserRegistration(None, False)
    valid = (
        device.status == ClockDevice.Status.ACTIVE
        and bool(device.credential_hash)
        and constant_time_compare(device.credential_hash, _hash(secret))
    )
    return BrowserRegistration(device, valid)


def set_device_cookie(response, device, secret):
    response.set_cookie(
        DEVICE_COOKIE, f"{device.pk}:{secret}",
        max_age=60 * 60 * 24 * 365 * 5, httponly=True, samesite="Strict",
        secure=not settings.DEBUG,
    )


def touch(device):
    ClockDevice.objects.filter(pk=device.pk).update(last_seen_at=timezone.now())


def is_operations_staff(user):
    """登録・無効化は許可リスト（OPERATIONS_STAFF_NUMBERS）上の運用担当だけ。"""
    allowed = set(getattr(settings, "OPERATIONS_STAFF_NUMBERS", []))
    return bool(
        user.is_authenticated and user.is_active and user.is_business_admin
        and user.employee_number in allowed
    )


def _new_setup_code():
    return "".join(secrets.choice(SETUP_ALPHABET) for _ in range(10))


def _audit(action, *, actor, device, before=None, reason="", details=None):
    AuditLog.objects.create(
        actor=actor,
        target_employee=device.assigned_employee,
        action=action,
        target_model="ClockDevice",
        target_id=str(device.pk),
        before_data=before or {},
        after_data={
            "name": device.name, "kind": device.kind, "status": device.status,
            "assigned_employee_id": device.assigned_employee_id,
            "auth_generation": device.auth_generation,
        },
        reason=reason,
        details=details or {},
    )


def register_device(*, actor, name, kind, assigned_employee=None, reason=""):
    """登録（設定待ち）と設定コードの発行。設定コードの平文は戻り値でだけ返す。"""
    if kind == ClockDevice.Kind.DEDICATED and assigned_employee is None:
        raise DeviceError("社員専用 PC には割当社員を選んでください。")
    if kind == ClockDevice.Kind.SHARED:
        assigned_employee = None
    code = _new_setup_code()
    with transaction.atomic():
        device = ClockDevice.objects.create(
            name=name.strip()[:50], kind=kind, assigned_employee=assigned_employee,
            setup_code_hash=_hash(code),
            setup_code_expires_at=timezone.now() + SETUP_CODE_LIFETIME,
            registered_by=actor,
        )
        _audit(AuditLog.Action.DEVICE_REGISTER, actor=actor, device=device, reason=reason)
    return device, code


def reassign_device(device, *, actor, assigned_employee, reason):
    """交換・再割当：旧登録・未処理の QR 要求・旧ブラウザーの登録を失効させ、新しい設定コードを発行する。"""
    code = _new_setup_code()
    with transaction.atomic():
        device = ClockDevice.objects.select_for_update().get(pk=device.pk)
        before = {"status": device.status, "assigned_employee_id": device.assigned_employee_id}
        if device.kind == ClockDevice.Kind.DEDICATED:
            if assigned_employee is None:
                raise DeviceError("社員専用 PC には割当社員を選んでください。")
            device.assigned_employee = assigned_employee
        device.status = ClockDevice.Status.PENDING
        device.credential_hash = ""
        device.auth_generation += 1
        device.setup_code_hash = _hash(code)
        device.setup_code_expires_at = timezone.now() + SETUP_CODE_LIFETIME
        device.save()
        _expire_device_operations(device)
        _audit(
            AuditLog.Action.DEVICE_REGISTER, actor=actor, device=device, before=before,
            reason=reason, details={"reassigned": True},
        )
    return device, code


def activate_with_code(code):
    """設定コードで、このブラウザーを登録に結びつける。戻り値は (端末, Cookie に入れる秘密値)。"""
    code = (code or "").strip().upper().replace("-", "")
    if not code:
        raise DeviceError("設定コードを入力してください。")
    with transaction.atomic():
        device = ClockDevice.objects.select_for_update().filter(
            setup_code_hash=_hash(code), status=ClockDevice.Status.PENDING,
        ).first()
        if device is None or device.setup_code_expires_at is None or device.setup_code_expires_at <= timezone.now():
            raise DeviceError("設定コードが正しくないか、有効期限が切れています。運用担当に再発行を依頼してください。")
        secret = secrets.token_urlsafe(32)
        device.credential_hash = _hash(secret)
        device.setup_code_hash = ""
        device.setup_code_expires_at = None
        device.status = ClockDevice.Status.ACTIVE
        device.activated_at = timezone.now()
        device.last_seen_at = device.activated_at
        device.save()
        _audit(AuditLog.Action.DEVICE_ACTIVATE, actor=None, device=device)
    return device, secret


def _expire_device_operations(device):
    QrScanOperation.objects.filter(device=device, status=QrScanOperation.Status.ISSUED).update(
        status=QrScanOperation.Status.EXPIRED, processed_at=timezone.now(),
    )


def disable_device(device, *, actor, reason):
    """無効化。DB の停止と、DB 外の保全記録の両方を確認して成功とする。

    戻り値は保全に成功したか。失敗しても停止は維持し、画面から再試行する
    （保全記録は ID 単位で書くため、再試行しても重複しない）。
    """
    if not reason.strip():
        raise DeviceError("無効化の理由を入力してください。")
    with transaction.atomic():
        device = ClockDevice.objects.select_for_update().get(pk=device.pk)
        if device.status != ClockDevice.Status.DISABLED:
            before = {"status": device.status}
            device.status = ClockDevice.Status.DISABLED
            device.disabled_at = timezone.now()
            device.disabled_reason = reason[:500]
            device.auth_generation += 1
            device.setup_code_hash = ""
            device.setup_code_expires_at = None
            device.save()
            _expire_device_operations(device)
            _audit(AuditLog.Action.DEVICE_DISABLE, actor=actor, device=device, before=before, reason=reason)
    return retry_preservation()


def retry_preservation():
    try:
        sync_revocations()
    except QrLedgerError:
        return False
    return True


def bump_generation_on_login(request):
    """通常ログインの成功時に、登録済み端末の認証世代を更新して旧 QR 要求を失効させる（11章）。"""
    registration = registration_for(request)
    if registration.device is None:
        return
    with transaction.atomic():
        ClockDevice.objects.filter(pk=registration.device.pk).update(
            auth_generation=F("auth_generation") + 1,
        )
        _expire_device_operations(registration.device)
