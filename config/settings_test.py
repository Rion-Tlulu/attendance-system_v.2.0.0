"""テスト専用設定。

manage.py test では DJANGO_SETTINGS_MODULE が未指定の場合に自動で使用する。
本番と同じ DATABASES（OPTIONS を含む）を引き継ぎ、テスト用 DB だけをファイルにする。

- インメモリのテスト DB は共有キャッシュでテーブル単位にロックされ、
  busy timeout も効かないため、本番の SQLite と同じロック挙動を検証できない。
- DB と番号保全台帳は実行ごとの一時フォルダに置く。
  別プロセスのテストや、開発用の DB・台帳と衝突しないようにする。
"""

import copy
import tempfile
from pathlib import Path

from .settings import *  # noqa: F401,F403
from .settings import DATABASES as _BASE_DATABASES

DATABASES = copy.deepcopy(_BASE_DATABASES)
_TEST_DIRECTORY = tempfile.TemporaryDirectory(prefix="attendance-v157-test-")
_TEST_ROOT = Path(_TEST_DIRECTORY.name)
DATABASES["default"]["NAME"] = _TEST_ROOT / "unused.sqlite3"
DATABASES["default"]["TEST"] = {"NAME": str(_TEST_ROOT / "test_attendance.sqlite3")}
NUMBERING_LEDGER_PATH = _TEST_ROOT / "numbering-ledger.json"
# 手元の .env の値に左右されないよう、外部連携は無効にしてからテストする。
AI_DATA_MODE = "off"
AI_ANALYSIS_ENABLED = False
GEMINI_API_KEY = ""
OPERATIONS_EMPLOYEE_NUMBERS = frozenset()
QR_REQUIRE_TERMINAL_REGISTRATION = False
AI_ALLOWED_EMPLOYEE_NUMBERS = frozenset()
QR_CARD_KEY_PATH = _TEST_ROOT / "qr-card-keys.json"
QR_REVOCATION_LEDGER_PATH = _TEST_ROOT / "qr-revocations.json"

# テストでは検証の速さを優先する（本番の PBKDF2 は重く、ユーザー作成のたびに時間がかかる）。
# パスワードのハッシュ化そのものを検証するテストは、使用中のハッシャー名ではなく
# 「平文で保存されていない」ことを確認しているため影響しない。
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
