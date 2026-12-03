"""端末の無効化・社員証の失効を DB の外に残す記録と、復元後の照合（要件定義書 11章）。

DB を古いバックアップに戻すと、バックアップ後の無効化・失効が消えてしまう。
失効した ID だけを署名付きファイルに追記しておき、復元後に DB と照合する。
"""

import json
import os
import time
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core import signing
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from config.db_errors import log_save_failure
from management.numbering_ledger import _file_lock

from . import keys
from .models import ClockTerminal, EmployeeQrCard, QrOperation, QrSystemState

SALT = "attendance-qr-revocations-v1"
SESSION_TERMINAL_KEY = "clock_terminal"


class PreservationError(Exception):
    """失効記録を読み取れない、または DB と照合できない。"""


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _signatures(value):
    for key in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS):
        yield signing.Signer(key=key, salt=SALT).signature(value)


def _retry(action):
    """Windows では、読み取りと置き換えが重なると一時的に拒否されるため、少し待って繰り返す。"""
    for _ in range(9):
        try:
            return action()
        except PermissionError:
            time.sleep(0.05)
    return action()


def _read(path):
    """{"terminals": [...], "cards": [...]} を返す。ファイルがなければ空。"""
    try:
        text = _retry(lambda: path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"terminals": [], "cards": []}
    except OSError as exc:
        raise PreservationError("失効記録を読み取れません。") from exc
    try:
        document = json.loads(text)
        payload, signature = document["payload"], document["signature"]
        valid = any(constant_time_compare(item, signature) for item in _signatures(_canonical(payload)))
        if not valid:
            raise PreservationError("失効記録の署名が一致しません。")
        return {"terminals": list(payload["terminals"]), "cards": list(payload["cards"])}
    except (ValueError, KeyError, TypeError) as exc:
        raise PreservationError("失効記録を読み取れません。") from exc


def _write_locked(path, payload):
    document = {"payload": payload, "signature": next(_signatures(_canonical(payload)))}
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(_canonical(document), encoding="utf-8")
        _retry(lambda: os.replace(temporary, path))
    finally:
        temporary.unlink(missing_ok=True)


def _path():
    return Path(settings.QR_REVOCATION_LEDGER_PATH)


def read():
    """記録は置き換えで書き込むため、打刻のたびに待たせないようロックせずに読む。"""
    return _read(_path())


def preserve_revocations():
    """まだ記録していない失効を、DB の外の記録へ追記する。成功したら True。

    失効を DB に確定した後で呼ぶ。失敗しても失効は取り消さない（停止を維持する）。
    同じ ID は1回しか書かないため、何度再試行しても記録は重複しない。
    """
    targets = (("terminals", ClockTerminal, ClockTerminal.Status.DISABLED),
               ("cards", EmployeeQrCard, EmployeeQrCard.Status.REVOKED))
    path = _path()
    try:
        with _file_lock(path):
            payload = _read(path)
            waiting = {}
            for name, model, status in targets:
                waiting[name] = list(model.objects.filter(
                    status=status, preserved_at__isnull=True,
                ).values_list("pk", flat=True))
                payload[name] = sorted({*payload[name], *(str(pk) for pk in waiting[name])})
            if any(waiting.values()):
                _write_locked(path, payload)
        for name, model, _status in targets:
            if waiting[name]:
                model.objects.filter(pk__in=waiting[name]).update(preserved_at=timezone.now())
    except (OSError, PreservationError):
        log_save_failure("qr_revocation_preserve")
        return False
    return True


def is_on_hold():
    """復元後の照合待ちか（DB の停止状態だけを見る軽い確認）。"""
    return QrSystemState.objects.filter(pk=1, on_hold=True).exists()


def is_ready():
    """QR打刻と共用端末を使ってよいか。停止中、または失効記録と DB が食い違う場合は False。"""
    if is_on_hold():
        return False
    try:
        payload = read()
    except PreservationError:
        return False
    return not _unapplied(payload) and not _missing(payload)


def _unapplied(payload):
    """失効記録にあるのに DB では有効なもの（古い DB に戻した場合）。"""
    return (
        ClockTerminal.objects.filter(pk__in=payload["terminals"])
        .exclude(status=ClockTerminal.Status.DISABLED).exists()
        or EmployeeQrCard.objects.filter(
            pk__in=payload["cards"], status=EmployeeQrCard.Status.ACTIVE,
        ).exists()
    )


def _missing(payload):
    """DB では記録済みなのに失効記録にないもの（失効記録を失った場合）。"""
    for name, model in (("terminals", ClockTerminal), ("cards", EmployeeQrCard)):
        saved = {str(pk) for pk in model.objects.filter(
            preserved_at__isnull=False,
        ).values_list("pk", flat=True)}
        if saved - set(payload[name]):
            return True
    return False


def reconcile(*, operator, reason, reset=False):
    """復元後の照合。失効記録を DB に反映し、古い要求・設定コードを無効にして再開する。

    失効記録が失われている場合は、どの端末・社員証が失効済みか確かめられない。
    reset=True のときだけ、すべての端末と社員証を失効させて記録を作り直す。
    """
    from .services import revoke_card

    if not keys.is_available():
        raise PreservationError("社員証QRコードの暗号鍵がありません。鍵を戻してから照合してください。")
    path = _path()
    now = timezone.now()
    try:
        payload = read()
        lost = _missing(payload)
    except PreservationError:
        if not reset:
            raise
        payload, lost = None, True
    if lost and not reset:
        raise PreservationError(
            "失効記録が欠けているため、有効な端末・社員証を確認できません。"
            "記録を戻すか、--reset ですべて失効させてください。"
        )

    if lost and path.exists():
        # 欠けた・壊れた記録も調査用に残し、新しい記録を作り直す。
        with _file_lock(path):
            os.replace(path, path.with_name(f"{path.name}.broken-{now:%Y%m%d%H%M%S}"))

    with transaction.atomic():
        terminals = ClockTerminal.objects.exclude(status=ClockTerminal.Status.DISABLED)
        cards = EmployeeQrCard.objects.filter(status=EmployeeQrCard.Status.ACTIVE)
        if not lost:
            terminals = terminals.filter(pk__in=payload["terminals"])
            cards = cards.filter(pk__in=payload["cards"])
        disabled = terminals.update(
            status=ClockTerminal.Status.DISABLED, disabled_at=now, disabled_by=operator,
            disable_reason=f"復元後の照合：{reason}"[:500],
        )
        revoked = 0
        for card in list(cards):
            revoke_card(card, actor=operator, reason=f"復元後の照合：{reason}"[:500])
            revoked += 1
        # 未使用の設定コード・操作ID・共用端末のセッションを、すべて使えなくする。
        ClockTerminal.objects.update(
            generation=F("generation") + 1, setup_code_hash="", setup_expires_at=None,
        )
        QrOperation.objects.filter(processed_at__isnull=True).update(
            expires_at=now - timedelta(seconds=1),
        )
        stale = [
            session.session_key for session in Session.objects.filter(expire_date__gt=now).iterator()
            if SESSION_TERMINAL_KEY in session.get_decoded()
        ]
        Session.objects.filter(session_key__in=stale).delete()
        if lost:
            ClockTerminal.objects.update(preserved_at=None)
            EmployeeQrCard.objects.update(preserved_at=None)

    if not preserve_revocations():
        raise PreservationError("失効記録に書き込めません。停止を維持しています。保存先を確認して再実行してください。")
    QrSystemState.objects.update_or_create(pk=1, defaults={"on_hold": False, "changed_at": now})
    return {"disabled": disabled, "revoked": revoked}
