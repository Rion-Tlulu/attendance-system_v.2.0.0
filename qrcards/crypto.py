"""QR 識別子の生成・照合ハッシュ・暗号化（22章）。

- QR に入れる値は「KQR1-」＋推測困難なランダム文字列だけ。社員番号や氏名は含めない。
- DB には照合用の SHA-256 と、再表示用に暗号化した値だけを保存する。
- 暗号鍵は環境変数 QR_CARD_ENCRYPTION_KEY（Fernet 鍵。カンマ区切りで旧鍵も可）で渡し、
  DB・Git には置かない。鍵がない場合は発行・表示・QR 打刻を止め、通常打刻は続ける。
"""

import hashlib
import re
import secrets

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.views.decorators.debug import sensitive_variables

PREFIX = "KQR1-"
# USB キーボード型リーダーなどの入力も同じ形式・最大長で検証する（F14-01）。
TOKEN_PATTERN = re.compile(r"KQR1-[A-Za-z0-9_-]{32,64}")
MAX_LENGTH = 69


class QrKeyUnavailable(Exception):
    """暗号鍵が設定されていない、または読めない。"""


def _keys():
    return [key for key in getattr(settings, "QR_CARD_ENCRYPTION_KEYS", []) if key]


def key_available():
    try:
        _cipher()
    except QrKeyUnavailable:
        return False
    return True


def key_id(key):
    return hashlib.sha256(key.encode()).hexdigest()[:12]


@sensitive_variables()
def _cipher():
    keys = _keys()
    if not keys:
        raise QrKeyUnavailable("QR 社員証の暗号鍵が設定されていません。")
    try:
        return MultiFernet([Fernet(key.encode()) for key in keys])
    except (ValueError, TypeError) as exc:
        raise QrKeyUnavailable("QR 社員証の暗号鍵の形式が正しくありません。") from exc


def current_key_id():
    keys = _keys()
    if not keys:
        raise QrKeyUnavailable("QR 社員証の暗号鍵が設定されていません。")
    return key_id(keys[0])


def new_token():
    return PREFIX + secrets.token_urlsafe(32)


def lookup_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def is_well_formed(value):
    return isinstance(value, str) and len(value) <= MAX_LENGTH and bool(TOKEN_PATTERN.fullmatch(value))


@sensitive_variables()
def encrypt(token):
    return _cipher().encrypt(token.encode()).decode()


@sensitive_variables()
def decrypt(token_encrypted):
    try:
        return _cipher().decrypt(token_encrypted.encode()).decode()
    except InvalidToken as exc:
        raise QrKeyUnavailable("QR 社員証を復号できません（鍵が違う可能性があります）。") from exc
