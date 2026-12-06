"""QR 社員証の失効・打刻端末の無効化を DB の外に保全する（11・22章）。

DB をバックアップから復元すると、バックアップ後に失効したカードや無効化した端末が
有効な状態に戻ってしまう。そこで失効・無効化を、DB とは別のファイル（復元対象外）にも残し、
復元後は qr_cards verify でこの記録を DB に反映してから QR 打刻を再開する。

- 保存は「全件を読み直して未記録分を追加する」方式。同じ操作を再試行しても重複しない。
- 保存に失敗しても DB の失効・無効化は維持する（安全側）。画面は再試行を案内する。
"""

import json
import os
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from management.numbering_ledger import _file_lock


class QrLedgerError(Exception):
    pass


def ledger_path():
    return Path(settings.QR_LEDGER_PATH)


def _empty():
    return {"version": 1, "cards": {}, "devices": {}}


def _read(path):
    if not path.exists():
        return _empty()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise QrLedgerError("QR 失効台帳を読み込めません。") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise QrLedgerError("QR 失効台帳の形式が正しくありません。")
    data.setdefault("cards", {})
    data.setdefault("devices", {})
    return data


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, sort_keys=True, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def read_ledger(path=None):
    path = path or ledger_path()
    with _file_lock(path):
        return _read(path)


def sync_revocations():
    """DB で失効・無効化済みなのに台帳にないものを台帳へ追加する。追加件数を返す。

    QR 識別子・画像・暗号鍵は書かない（ID・日時・理由の区分だけ）。
    """
    from .models import ClockDevice, QrCard

    path = ledger_path()
    try:
        with _file_lock(path):
            data = _read(path)
            added = 0
            for card in QrCard.objects.filter(status=QrCard.Status.REVOKED).only(
                "pk", "employee_id", "lookup_hash", "revoked_at",
            ):
                key = str(card.pk)
                if key not in data["cards"]:
                    data["cards"][key] = {
                        "employee_id": card.employee_id,
                        "lookup_hash": card.lookup_hash,
                        "revoked_at": (card.revoked_at or timezone.now()).isoformat(),
                    }
                    added += 1
            for device in ClockDevice.objects.filter(status=ClockDevice.Status.DISABLED).only(
                "pk", "auth_generation", "disabled_at", "registered_at",
            ):
                key = str(device.pk)
                saved = data["devices"].get(key)
                if saved is None or saved.get("auth_generation", 0) < device.auth_generation:
                    data["devices"][key] = {
                        "auth_generation": device.auth_generation,
                        "disabled_at": (device.disabled_at or timezone.now()).isoformat(),
                        "registered_at": device.registered_at.isoformat(),
                    }
                    added += 1
            if added:
                _write(path, data)
            return added
    except OSError as exc:
        raise QrLedgerError("QR 失効台帳を保存できません。") from exc


def is_synced():
    """DB の失効・無効化がすべて台帳に保全されているか。"""
    from .models import ClockDevice, QrCard

    data = read_ledger()
    revoked = set(
        str(pk) for pk in QrCard.objects.filter(status=QrCard.Status.REVOKED).values_list("pk", flat=True)
    )
    disabled = set(
        str(pk) for pk in ClockDevice.objects.filter(status=ClockDevice.Status.DISABLED)
        .values_list("pk", flat=True)
    )
    return revoked <= set(data["cards"]) and disabled <= set(data["devices"])


def mismatches():
    """台帳では失効・無効化済みなのに、DB では有効なもの（バックアップからの復元を示す）。

    戻り値は {"cards": [ID...], "devices": [ID...]}。台帳を読めない場合は QrLedgerError。
    """
    from .models import ClockDevice, QrCard

    data = read_ledger()
    card_ids = [int(key) for key in data["cards"] if key.isdigit()]
    device_ids = [int(key) for key in data["devices"] if key.isdigit()]
    # ID と照合用ハッシュの両方が一致する有効カードだけを「復元で戻ったカード」とみなす。
    cards = [
        pk for pk, lookup_hash in QrCard.objects.filter(
            pk__in=card_ids, status=QrCard.Status.ACTIVE,
        ).values_list("pk", "lookup_hash")
        if data["cards"][str(pk)].get("lookup_hash") == lookup_hash
    ]
    devices = []
    for device in ClockDevice.objects.filter(pk__in=device_ids).only(
        "pk", "status", "auth_generation", "registered_at",
    ):
        saved = data["devices"][str(device.pk)]
        if saved.get("registered_at") and saved["registered_at"] != device.registered_at.isoformat():
            continue  # 同じ ID の別の端末
        if device.status != ClockDevice.Status.DISABLED or device.auth_generation < saved.get("auth_generation", 0):
            devices.append(device.pk)
    return {"cards": cards, "devices": devices}


def apply_to_database():
    """台帳の失効・無効化を DB に反映し、復元前に発行した QR 操作 ID を無効にする。件数を返す。"""
    from django.db import transaction
    from django.db.models import F

    from .models import ClockDevice, QrCard, QrScanOperation

    found = mismatches()
    now = timezone.now()
    with transaction.atomic():
        cards = QrCard.objects.filter(pk__in=found["cards"], status=QrCard.Status.ACTIVE).update(
            status=QrCard.Status.REVOKED, revoked_at=now,
            revoke_reason="復元後の照合で失効（失効台帳に記録あり）",
        )
        data = read_ledger()
        devices = 0
        for device in ClockDevice.objects.select_for_update().filter(pk__in=found["devices"]):
            saved = data["devices"].get(str(device.pk), {})
            device.status = ClockDevice.Status.DISABLED
            device.disabled_at = device.disabled_at or now
            device.disabled_reason = device.disabled_reason or "復元後の照合で無効化（失効台帳に記録あり）"
            device.auth_generation = max(device.auth_generation, saved.get("auth_generation", 0)) + 1
            device.credential_hash = ""
            device.setup_code_hash = ""
            device.setup_code_expires_at = None
            device.save()
            devices += 1
        operations = QrScanOperation.objects.filter(status=QrScanOperation.Status.ISSUED).update(
            status=QrScanOperation.Status.EXPIRED, processed_at=now,
        )
        # 復元前の端末世代を使った要求も通さない。
        ClockDevice.objects.update(auth_generation=F("auth_generation") + 1)
    sync_revocations()
    return {"cards": cards, "devices": devices, "operations": operations}
