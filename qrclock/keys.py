"""社員証QRコードの識別子を暗号化する鍵。

鍵は DB と Git の外（既定は .local/qr-card-keys.json）に置く。鍵がないときは QR 機能だけを止める。
"""

import json
import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.views.decorators.debug import sensitive_variables


class QrKeyError(Exception):
    """鍵がない、または復号できない。"""


def _path():
    return Path(settings.QR_CARD_KEY_PATH)


@sensitive_variables()
def _load():
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        active, stored = data["active"], data["keys"]
        ciphers = {key_id: Fernet(value) for key_id, value in stored.items()}
        ciphers[active]  # noqa: B018  現在の鍵があることを確かめる
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise QrKeyError("社員証QRコードの暗号鍵を読み取れません。") from exc
    return active, ciphers


def is_available():
    try:
        _load()
    except QrKeyError:
        return False
    return True


@sensitive_variables()
def create_key_file():
    """鍵ファイルを新しく作る。既にある場合は変更しない（上書きすると社員証を再表示できなくなる）。"""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    key_id = secrets.token_hex(4)
    document = json.dumps({"active": key_id, "keys": {key_id: Fernet.generate_key().decode()}})
    try:
        # 排他的に作成し、同時に実行されても既存の鍵を上書きしない。
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(document)
    return True


@sensitive_variables()
def encrypt(token):
    key_id, ciphers = _load()
    return key_id, ciphers[key_id].encrypt(token.encode()).decode()


@sensitive_variables()
def decrypt(key_id, encrypted):
    _, ciphers = _load()
    try:
        return ciphers[key_id].decrypt(encrypted.encode()).decode()
    except (KeyError, InvalidToken) as exc:
        raise QrKeyError("社員証QRコードを復号できません。") from exc
