"""打刻端末の登録と、端末に応じたログイン画面の扱い（要件定義書 11章）。"""

import secrets
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from accounts import saved_login
from auditlog.models import AuditLog

from . import preservation
from .models import ClockTerminal
from .preservation import SESSION_TERMINAL_KEY
from .services import sha256

COOKIE_NAME = "clock_terminal"
COOKIE_AGE = 60 * 60 * 24 * 400  # ブラウザーが認める上限。使うたびに延長する。
SETUP_LIFETIME = timedelta(minutes=30)
# 読み間違えやすい文字（0・O・1・I・L）を除いた設定コード。
SETUP_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
SETUP_LENGTH = 16

BLOCKED_MESSAGE = (
    "この共用端末は現在利用できません。別の有効な端末を使用するか、運用担当へ連絡してください。"
)


class TerminalError(Exception):
    """端末の登録・無効化の業務ルールに違反した場合のエラー。"""


@dataclass
class LoginPolicy:
    """このブラウザーでログイン画面をどう表示するか。"""

    terminal: ClockTerminal | None = None
    shared: bool = False
    blocked: bool = False
    # 無効になった専用PC。以前の保存情報と登録を消し、通常のブラウザーとして扱う。
    detached: bool = False


def get_terminal(request):
    """このブラウザーに登録された端末（無効なものも含む）。"""
    credential = request.COOKIES.get(COOKIE_NAME)
    if not credential:
        return None
    return ClockTerminal.objects.filter(credential_hash=sha256(credential)).first()


def login_policy(request):
    terminal = get_terminal(request)
    if terminal is None:
        return LoginPolicy()
    active = terminal.status == ClockTerminal.Status.ACTIVE
    if terminal.is_shared:
        return LoginPolicy(
            terminal, shared=True, blocked=not active or not preservation.is_ready(),
        )
    return LoginPolicy(
        terminal, detached=not active and terminal.kind == ClockTerminal.Kind.DEDICATED,
    )


def apply_login_policy(request, response, policy):
    """共用端末・無効になった端末では、以前に保存したログイン情報を消す。"""
    if policy.shared or policy.detached:
        saved_login.forget(request, response)
    if policy.detached:
        response.delete_cookie(COOKIE_NAME, samesite="Lax")


def register_login(request, terminal):
    """通常ログインに成功したときに認証世代を進め、以前の QR 打刻要求を失効させる。"""
    if terminal is None or terminal.status != ClockTerminal.Status.ACTIVE:
        return
    ClockTerminal.objects.filter(pk=terminal.pk).update(
        generation=F("generation") + 1, last_seen_at=timezone.now(),
    )
    if terminal.is_shared:
        terminal.refresh_from_db(fields=["generation"])
        request.session[SESSION_TERMINAL_KEY] = [str(terminal.pk), terminal.generation]


def _normalize_code(value):
    return "".join(value.upper().split()).replace("-", "")


def _new_setup_code():
    return "".join(secrets.choice(SETUP_ALPHABET) for _ in range(SETUP_LENGTH))


def _audit(terminal, *, actor, reason, before, after, details=None):
    AuditLog.objects.create(
        actor=actor, target_employee=terminal.assigned_employee,
        action=AuditLog.Action.QR_TERMINAL, target_model="ClockTerminal",
        target_id=str(terminal.pk), before_data=before, after_data=after, reason=reason,
        details=details or {},
    )


@sensitive_variables("code")
@transaction.atomic
def create_terminal(*, actor, terminal_id, name, kind, assigned_employee, reason):
    """端末を登録し、対象PCで1回だけ使う設定コードを返す。再送では作り直さない。"""
    existing = ClockTerminal.objects.filter(pk=terminal_id).first()
    if existing is not None:
        return existing, None
    code = _new_setup_code()
    terminal = ClockTerminal.objects.create(
        pk=terminal_id, name=name, kind=kind, assigned_employee=assigned_employee,
        created_by=actor, setup_code_hash=sha256(code),
        setup_expires_at=timezone.now() + SETUP_LIFETIME,
    )
    _audit(terminal, actor=actor, reason=reason, before={}, after={
        "name": name, "terminal_kind": kind, "terminal_status": terminal.status,
    })
    return terminal, code


@sensitive_variables()
@transaction.atomic
def register_open_terminal():
    """運用担当の登録を求めずに、このブラウザーを打刻端末にする。戻り値は (端末, 資格情報)。"""
    now = timezone.now()
    # QR画面を開いただけで、打刻に使われなかったものは残さない。
    ClockTerminal.objects.filter(
        kind=ClockTerminal.Kind.OPEN, status=ClockTerminal.Status.ACTIVE,
        last_seen_at__lt=now - timedelta(days=1), operations__isnull=True, clock_events__isnull=True,
    ).delete()
    credential = secrets.token_urlsafe(32)
    terminal = ClockTerminal(
        kind=ClockTerminal.Kind.OPEN, status=ClockTerminal.Status.ACTIVE,
        credential_hash=sha256(credential), activated_at=now, last_seen_at=now,
    )
    terminal.name = f"自動登録PC-{terminal.pk.hex[:4].upper()}"
    terminal.save()
    return terminal, credential


@sensitive_variables("code")
@transaction.atomic
def renew_setup_code(*, actor, terminal_id, reason):
    """設定待ちの端末に、新しい設定コードを発行する（以前のコードは使えなくなる）。"""
    terminal = ClockTerminal.objects.select_for_update().get(pk=terminal_id)
    if terminal.status != ClockTerminal.Status.PENDING:
        raise TerminalError("設定待ちの端末だけに設定コードを発行できます。")
    code = _new_setup_code()
    terminal.setup_code_hash = sha256(code)
    terminal.setup_expires_at = timezone.now() + SETUP_LIFETIME
    terminal.save(update_fields=["setup_code_hash", "setup_expires_at"])
    _audit(terminal, actor=actor, reason=reason,
           before={"terminal_status": terminal.status}, after={"setup_code_renewed": True})
    return terminal, code


def disable_terminal(*, actor, terminal_id, reason):
    """端末を無効にし、DB の外にも記録する。戻り値は (端末, 保全できたか)。

    記録に失敗しても無効のままにする。同じ端末に再実行すると、記録だけをやり直す。
    """
    with transaction.atomic():
        terminal = ClockTerminal.objects.select_for_update().get(pk=terminal_id)
        if terminal.status != ClockTerminal.Status.DISABLED:
            before = terminal.status
            terminal.status = ClockTerminal.Status.DISABLED
            terminal.disabled_at = timezone.now()
            terminal.disabled_by = actor
            terminal.disable_reason = reason
            terminal.generation += 1
            terminal.setup_code_hash = ""
            terminal.setup_expires_at = None
            terminal.save(update_fields=[
                "status", "disabled_at", "disabled_by", "disable_reason", "generation",
                "setup_code_hash", "setup_expires_at",
            ])
            _audit(terminal, actor=actor, reason=reason,
                   before={"terminal_status": before}, after={"terminal_status": terminal.status})
    return terminal, preservation.preserve_revocations()


@sensitive_variables()
def activate(request, code):
    """対象PCで設定コードを使い、このブラウザーを端末として登録する。

    戻り値は (端末, Cookie に保存する資格情報)。コードが正しくない場合は (None, "")。
    """
    credential = secrets.token_urlsafe(32)
    now = timezone.now()
    with transaction.atomic():
        terminal = ClockTerminal.objects.select_for_update().filter(
            setup_code_hash=sha256(_normalize_code(code)),
            status=ClockTerminal.Status.PENDING, setup_expires_at__gt=now,
        ).first()
        if terminal is None:
            return None, ""
        terminal.status = ClockTerminal.Status.ACTIVE
        terminal.credential_hash = sha256(credential)
        terminal.setup_code_hash = ""
        terminal.setup_expires_at = None
        terminal.activated_at = terminal.last_seen_at = now
        terminal.save(update_fields=[
            "status", "credential_hash", "setup_code_hash", "setup_expires_at",
            "activated_at", "last_seen_at",
        ])
        _audit(terminal, actor=None, reason="設定コードによる登録",
               before={"terminal_status": ClockTerminal.Status.PENDING},
               after={"terminal_status": terminal.status})
    return terminal, credential


@sensitive_variables("credential")
def set_cookie(response, credential):
    response.set_cookie(
        COOKIE_NAME, credential, max_age=COOKIE_AGE, secure=settings.SESSION_COOKIE_SECURE,
        # 外部のリンクから開いた場合も共用端末と判定できるよう、Strict にはしない。
        httponly=True, samesite="Lax",
    )


def format_setup_code(code):
    return "-".join(code[index:index + 4] for index in range(0, len(code), 4))
