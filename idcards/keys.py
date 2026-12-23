"""社員証専用の鍵と、QR に入れる識別値（要件定義書 25章）。

鍵は DB と別のファイル（settings.IDCARD_KEY_PATH）に置く。DB だけが漏れても、
QR の値は復元できない。復元時はこの鍵を作り直し、古い社員証を使えなくする。

QR に入れるのは「目的と形式を表す接頭辞」と「256ビットの乱数」だけで、
氏名・社員番号・パスワード・URL は含めない。
"""

import hashlib
import hmac
import os
import re
import secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.views.decorators.debug import sensitive_variables

TOKEN_PREFIX = "ATTID1."
TOKEN_PATTERN = re.compile(r"ATTID1\.[A-Za-z0-9_-]{43}")


class KeyUnavailable(Exception):
    """専用鍵がない・壊れているため、社員証を扱えない。"""


def key_path():
    return Path(settings.IDCARD_KEY_PATH)


def _write_new(path, key):
    """存在しない場合だけ、鍵ファイルを本人だけが読める権限で作る。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(key)
        stream.flush()
        os.fsync(stream.fileno())


@sensitive_variables()
def load_key(*, create=False):
    """鍵を読む。create=True の場合だけ、ファイルがなければ作る。

    使える社員証があるのに鍵がない状態で黙って作り直すと、すべての社員証が
    理由なく使えなくなるため、呼び出し側が create を判断する。
    """
    path = key_path()
    try:
        key = path.read_bytes().strip()
    except FileNotFoundError:
        if not create:
            raise KeyUnavailable("社員証の専用鍵がありません。") from None
        try:
            _write_new(path, Fernet.generate_key())
        except FileExistsError:
            pass
        key = path.read_bytes().strip()
    try:
        Fernet(key)
    except ValueError:
        raise KeyUnavailable("社員証の専用鍵が壊れています。") from None
    return key


@sensitive_variables()
def rotate_key():
    """鍵を作り直す（復元時）。それまでの社員証の画像は使えなくなる。"""
    path = key_path()
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    _write_new(temporary, Fernet.generate_key())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@sensitive_variables()
def new_token():
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def is_well_formed(token):
    return TOKEN_PATTERN.fullmatch(token or "") is not None


@sensitive_variables()
def token_digest(token, key):
    return hmac.new(key, b"id-card-token:" + token.encode(), hashlib.sha256).hexdigest()


@sensitive_variables()
def encrypt_token(token, key):
    return Fernet(key).encrypt(token.encode()).decode()


@sensitive_variables()
def decrypt_token(value, key):
    """復号できない場合は None（鍵の交換後など）。"""
    try:
        return Fernet(key).decrypt(value.encode()).decode()
    except (InvalidToken, ValueError):
        return None


# ------------------------------------------------------------------
# QR 受付の停止（復元作業中）。DB を戻しても解除されないよう、DB の外に置く。
# ------------------------------------------------------------------

def closed_flag_path():
    return key_path().with_name("qr-reception-closed")


def reception_is_open():
    return not closed_flag_path().exists()


def close_reception():
    path = closed_flag_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("QR reception is closed.\n", encoding="utf-8")


def open_reception():
    closed_flag_path().unlink(missing_ok=True)
